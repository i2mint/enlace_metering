"""One answer of a model, sold against the ledger, by whichever route it is asked.

:class:`Till` lets a call in (:mod:`~enlace_metering.admission`), passes the pieces of the
answer on while it counts them, and settles the call's row with what was used, however the
answer ends. It knows no wire: a route tells it in a :class:`Sale` how to start the answer
and what each piece says (:class:`Said`). :mod:`~enlace_metering.fuel` and
:mod:`~enlace_metering.chat` are two such routes.

Also here is what a route needs to run a provider safely inside a web request: time limits
and cancels that a provider cannot hide, and refusals that carry none of its words.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import math
import threading
import time
import uuid
import weakref
from collections import Counter
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any, AsyncIterator, Callable, Collection, Hashable, Mapping, Optional

from .admission import NotAdmitted, admit, settle
from .ledger import UsageLedger, safe_principal
from .policy import (
    Decision,
    GatePolicy,
    GateRequest,
    balance_gate,
    require_all,
    unlimited,
)

_logger = logging.getLogger(__name__)

#: How long a model may stay silent before the call is given up, in seconds.
DFLT_SILENCE_S = 120.0
#: How many calls of one person run side by side.
DFLT_AT_ONCE = 4
#: Tokens that a provider may add around the texts it is given.
FRAMING_TOKENS = 64
#: An answer with more characters than this for each token it was allowed is not keeping
#: to ``max_output_tokens``: it is cut there.
MOST_CHARS_PER_TOKEN = 64
#: Where the ledger, the policy and the balance are asked, apart from the host's threads.
_THREADS = ThreadPoolExecutor(max_workers=16, thread_name_prefix="enlace-fuel")

#: What ends a program, or a task, and is never taken for a provider's error.
_ENDS = (asyncio.CancelledError, KeyboardInterrupt, SystemExit)
#: The tasks of answers that were given up: a provider may turn a cancel into an error of
#: its own, and one that we caused is not one that costs nothing.
_given_up: "weakref.WeakSet" = weakref.WeakSet()

#: The refusals that say the provider did no work. (To decline, it read the prompt.)
_NOT_RUN = ("rate_limit", "busy", "no_credit", "no_source", "model")
#: What each refusal code is as an HTTP status, before a stream starts, and the one
#: sentence that goes with it. A provider's own words are never sent.
REFUSALS: Mapping[str, tuple[int, str]] = {
    "no_source": (403, "This page may not use this endpoint."),
    "no_credit": (402, "There is not enough credit left for this call."),
    "rate_limit": (429, "The limit for now is reached."),
    "model": (400, "This model cannot be used."),
    "declined": (422, "The model declined to answer."),
    "busy": (503, "The service cannot answer now."),
    "failed": (502, "The call failed."),
}
_FINISH_REASONS = ("stop", "length", "content-filter")


class FuelRefused(Exception):
    """A call that is not answered, with the wire's *code* (one of :data:`REFUSALS`).
    *sentence*, if given, is what the page is told. *no_work*: whether it says that the
    provider did nothing that it bills; by default its code tells.

    >>> FuelRefused("no_credit").status, FuelRefused("what?").code
    (402, 'failed')
    """

    def __init__(
        self,
        code: str,
        *,
        status: Optional[int] = None,
        sentence: Optional[str] = None,
        no_work: Optional[bool] = None,
    ):
        self.code = code if code in REFUSALS else "failed"
        dflt_status, dflt_sentence = REFUSALS[self.code]
        self.sentence = sentence or dflt_sentence
        self.status = status or dflt_status
        self.no_work = self.code in _NOT_RUN if no_work is None else no_work
        super().__init__(self.code)


@dataclass(frozen=True)
class Caller:
    """Who is asking: the signed-in *principal*, on a page of *origin*, in *groups*."""

    principal: str
    origin: Optional[str] = None
    groups: Collection[str] = frozenset()


@dataclass(frozen=True)
class Usage:
    """What a call used so far, in tokens. A model may say it several times: the last
    one counts, and a text that comes after it is counted on top. *finish_reason* is ``stop``, ``length`` or ``content-filter``.

    One that thinks before it speaks should say it as it goes: nothing else tells what a
    call that is given up had used by then."""

    input_tokens: int = 0
    output_tokens: int = 0
    finish_reason: str = "stop"
    #: How many of the input tokens the provider had in a cache, if it bills them less.
    cached_tokens: int = 0


@dataclass(frozen=True)
class Finish:
    """The end of an answer: what the wire's ``finish`` event says."""

    reason: str = "stop"
    metadata: Optional[Mapping[str, Any]] = None


#: What a call costs, in USD, given the model and what was used.
Price = Callable[[str, Usage], float]


@dataclass(frozen=True)
class Said:
    """What one piece of an answer says: the *text* it holds, if it holds any of the
    answer, and the *usage* so far, if it tells. *covers*: the usage counts all that was
    said until now, this text too."""

    text: Optional[str] = None
    usage: Optional[Usage] = None
    covers: bool = True


@dataclass(frozen=True)
class Sale:
    """One answer to be sold: what it can use at the most, and how to run it.

    Args:
        tool: what the call is in the ledger.
        model: the model, as *price* knows it.
        max_output_tokens: the most it may write; the provider must be told the same.
        read: the most tokens that it reads. Called in a thread, before anything runs.
        pieces: starts the answer. Closed when nobody listens any more.
        said: what a piece says; it raises for one that is no piece.
        passed: whether a piece goes on to whoever listens.
        end: makes the last piece out of the :class:`Finish`.
        free_until_first: the provider bills nothing for a call that is stopped before
            its first piece. The person then pays nothing; a cap that counts the most a
            call can have cost still does.
    """

    tool: str
    model: str
    max_output_tokens: int
    read: Callable[[], int]
    pieces: Callable[[], AsyncIterator[Any]]
    said: Callable[[Any], Said]
    passed: Callable[[Any], bool] = lambda piece: True
    end: Callable[[Finish], Any] = lambda finish: finish
    free_until_first: bool = False


@asynccontextmanager
async def _closed_after(pieces: AsyncIterator):
    """*pieces*, closed at the end if they can be: a plain iterator cannot. What goes
    wrong in the closing is logged, and changes nothing of how the answer ended; a cancel
    that comes meanwhile is passed on, whatever the closing makes of it."""
    before = _cancels()
    try:
        yield pieces
    finally:
        close, failure = getattr(pieces, "aclose", None), None
        try:
            if close is not None:
                await close()
        except (KeyboardInterrupt, SystemExit):
            raise
        except BaseException as e:  # noqa: BLE001 - as in a task group's
            failure = e
        if _is_given_up(before, failure):
            raise asyncio.CancelledError from None
        if failure is not None:
            _log_error("closing the call", failure)


def _cancels() -> Optional[int]:
    """How often this task was asked to stop; ``None`` before Python 3.11: nobody knows."""
    count = getattr(asyncio.current_task(), "cancelling", None)
    return None if count is None else count()


def _is_given_up(before: Optional[int], e: Optional[BaseException] = None) -> bool:
    """Whether this task was asked to stop since *before* (:func:`_cancels`), whatever was
    raised instead. A :class:`~asyncio.CancelledError` *e* may be a provider's own, from a
    task inside it: where nobody can tell, it is taken for ours."""
    if asyncio.current_task() in _given_up:
        return True
    if before is None:
        return isinstance(e, asyncio.CancelledError)
    return _cancels() > before


@asynccontextmanager
async def _no_longer_than(seconds: float):
    """``asyncio.timeout``, on Python 3.10 too: a limit that starts no other task. It
    gives a function that tells whether the time was up, whatever was raised then.

    Not ``wait_for``, which before Python 3.12 can lose a cancel that comes just as what
    it waits for is done: a server that stops would then wait for the whole call."""
    if hasattr(asyncio, "timeout"):
        async with asyncio.timeout(seconds) as limit:
            yield limit.expired
        return
    task, late = asyncio.current_task(), False

    def stop() -> None:
        nonlocal late
        late = True
        task.cancel()

    timer = asyncio.get_running_loop().call_later(seconds, stop)
    try:
        yield lambda: late
    except asyncio.CancelledError:
        if late:
            raise asyncio.TimeoutError from None
        raise
    finally:
        timer.cancel()


async def _to_its_end(work: Callable[[], Any]) -> Any:
    """Run *work* in a thread and wait for it, even while being cancelled: a row half
    written by a call that is given up would be counted for ever. No task stands for it,
    since a loop that ends cancels every task."""
    inside = contextvars.copy_context()
    loop = asyncio.get_running_loop()
    done = loop.run_in_executor(_THREADS, lambda: inside.run(work))
    cancelled = None
    while not done.done():
        try:
            await asyncio.shield(done)
        except asyncio.CancelledError as e:
            cancelled = e
        except Exception:  # noqa: BLE001 - told by result(), below
            break
    if cancelled is not None:
        done.exception()  # seen
        raise cancelled
    return done.result()


def most_tokens(text: str) -> int:
    """More tokens than *text* can be: a token is at least one byte.

    >>> most_tokens("héllo")
    6
    """
    return len(text.encode("utf-8", "surrogatepass"))


def _amount(value: Any, *, what: str) -> float:
    """*value* as money; anything else stops the call rather than passing a cap."""
    number = isinstance(value, (int, float)) and not isinstance(value, bool)
    if not number or not math.isfinite(value):
        raise ValueError(f"{what} gave no amount")
    return float(value)


def _checked_usage(used: Usage) -> Usage:
    """*used*, if its counts can be priced."""
    for count in (used.input_tokens, used.output_tokens, used.cached_tokens):
        if type(count) is not int or count < 0:
            raise ValueError("a usage counts tokens in whole numbers")
    if used.cached_tokens > used.input_tokens:
        raise ValueError("the cached tokens are some of the input tokens")
    return used


def _refusal(decision: Decision) -> FuelRefused:
    """What the page is told of a policy's no."""
    if decision.closed:
        return FuelRefused("busy")
    if decision.call_too_large:  # trying again later would not help
        sentence = "This call is larger than one call may be."
        return FuelRefused("failed", status=413, sentence=sentence)
    return FuelRefused("no_credit" if decision.no_credit else "rate_limit")


def _log_error(doing: str, error: BaseException) -> None:
    """Its kind only: the text may quote a prompt or a key."""
    _logger.warning("enlace_metering: %s failed: %s", doing, type(error).__name__)


#: How many calls each person has under way, by store: two routes share the count.
_running: Counter = Counter()
_counting = threading.Lock()


class Till:
    """Sells answers against one ledger, to whom *policy* and *balance* let in.

    :class:`~enlace_metering.fuel.MeteredModel` says what the arguments are.
    """

    def __init__(
        self,
        *,
        ledger: UsageLedger,
        price: Price,
        policy: Optional[GatePolicy] = None,
        balance: Optional[Callable[[str], float]] = None,
        silence_s: float = DFLT_SILENCE_S,
        at_once: int = DFLT_AT_ONCE,
        count_tokens: Callable[[str], int] = most_tokens,
        now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ):
        if at_once < 1:
            raise ValueError("at_once must be 1 or more")
        if policy is None and balance is None:
            raise ValueError(
                "nothing limits what is spent: give a balance or a policy "
                "(unlimited() to only record)"
            )
        self.ledger, self.price, self.now = ledger, price, now
        self.silence_s, self.at_once = silence_s, at_once
        self.count_tokens = count_tokens
        self.balance = None
        gates = [policy or unlimited()]
        if balance is not None:
            self.balance = lambda who: _amount(balance(who), what="balance")
            gates.insert(0, balance_gate(self.balance))
        self.policy = require_all(*gates)
        self._reading: dict[Hashable, Future] = {}
        self._reads = threading.Lock()

    @contextmanager
    def _turn(self, who: str):
        """One of the few calls that a person may have under way."""
        key = id(self.ledger.store), who
        with _counting:
            if _running[key] >= self.at_once:
                raise FuelRefused("rate_limit")
            _running[key] += 1
        try:
            yield
        finally:
            with _counting:
                _running[key] -= 1
                if not _running[key]:
                    del _running[key]

    async def _shared(self, asked: Hashable, work: Callable[[], Any]) -> Any:
        """What *work* finds. Whoever asks the same while it is being read waits for that
        one reading: many hellos of one person take one thread, and none is refused."""
        with self._reads:
            reading = self._reading.get(asked)
            if reading is None:
                inside = contextvars.copy_context()
                reading = _THREADS.submit(inside.run, work)
                self._reading[asked] = reading
                reading.add_done_callback(lambda _: self._reading.pop(asked, None))
        return await asyncio.shield(asyncio.wrap_future(reading))

    async def left(self, caller: Caller) -> float:
        """The balance of *caller*."""
        who = safe_principal(caller.principal)
        return await self._shared(who, lambda: self.balance(who))

    async def check_open(self, caller: Caller) -> None:
        """Refuse while the ledger's ``overall`` policy lets no call of *caller* in."""
        if getattr(self.ledger, "overall", None) is None:
            return
        asked = caller.principal, caller.origin, frozenset(caller.groups)
        refused = await self._shared(asked, lambda: self._closed_to(caller))
        if refused is not None:
            raise refused

    def _closed_to(self, caller: Caller) -> Optional[FuelRefused]:
        try:
            request = GateRequest(
                caller.principal,
                self.ledger,
                self.now(),
                origin=caller.origin,
                groups=caller.groups,
            )
            decision = self.ledger.overall(request)
            return None if decision.allow else _refusal(decision)
        except Exception as e:  # noqa: BLE001 - as for a call
            _log_error("telling whether the service is open", e)
            return FuelRefused("busy")

    async def sell(self, caller: Caller, sale: Sale):
        """The pieces of the answer, then a :class:`Finish`: its metadata say the ``cost``
        in USD and, when it was told to the last word, the ``usage``."""
        caller = replace(caller, principal=safe_principal(caller.principal))
        row: dict = {}
        used: Optional[Usage] = None
        untold: list[str] = []  # said since the usage was last told
        room = sale.max_output_tokens * MOST_CHARS_PER_TOKEN
        ran, ended, stopped, too_late = False, False, True, lambda: False
        refused, read = False, 0
        before = _cancels()
        with self._turn(caller.principal):
            try:
                read = await _to_its_end(lambda: self._admit(row, caller, sale))
                ran = True
                async with _closed_after(sale.pieces()) as pieces:
                    while room >= 0:
                        try:
                            async with _no_longer_than(self.silence_s) as too_late:
                                piece = await pieces.__anext__()
                        except StopAsyncIteration:
                            if too_late():  # it ended because we stopped it
                                raise asyncio.TimeoutError from None
                            break
                        said = sale.said(piece)
                        if said.usage is not None:
                            used = _checked_usage(said.usage)
                        if said.text is not None:
                            untold.append(said.text)
                            room -= len(said.text)
                        if said.usage is not None and said.covers:
                            untold = []
                        if too_late():
                            raise asyncio.TimeoutError
                        if sale.passed(piece):
                            yield piece
                ended = True
            except (GeneratorExit, KeyboardInterrupt, SystemExit):
                raise
            except BaseException as e:  # noqa: BLE001 - as in a task group's
                if _is_given_up(before, e):
                    row["error"] = "cancelled"
                    raise asyncio.CancelledError from None
                if too_late():
                    row["error"] = "TimeoutError"
                    raise FuelRefused("busy") from None
                stopped = False  # it is the provider's own doing
                known = isinstance(e, FuelRefused)
                row["error"] = e.code if known else type(e).__name__
                refused = known and e.no_work
                if isinstance(e, asyncio.CancelledError):  # of a task inside it
                    raise FuelRefused("failed") from None
                if isinstance(e, (TimeoutError, asyncio.TimeoutError)):  # its own limit
                    raise FuelRefused("busy") from None
                raise
            finally:
                if "id" in row:  # it was written: say what became of it
                    how = dict(ran=ran, ended=ended, stopped=stopped, refused=refused)
                    how["overran"] = room < 0
                    cost = self._settled(sale, read, row, used, untold, **how)
                    await _to_its_end(lambda: self._settle(row, cost))
        metadata: dict = {"model": sale.model, "cost": row["cost_usd"]}
        reason = "stop"
        if used is not None:
            reason = used.finish_reason
            if not any(untold):  # else it is not all that was used
                tokens = {"inputTokens": used.input_tokens}
                metadata["usage"] = {**tokens, "outputTokens": used.output_tokens}
        if room < 0:
            _logger.warning(
                "enlace_metering: the model does not keep to max_output_tokens"
            )
            reason = "length"
        reason = reason if reason in _FINISH_REASONS else "error"
        yield sale.end(Finish(reason, metadata))

    def _row(self, caller: Caller, sale: Sale, read: int, now: datetime) -> dict:
        """The call's row in the ledger, at the most it can cost."""
        most = Usage(read, sale.max_output_tokens)
        return {
            "id": f"{time.time_ns()}-{uuid.uuid4().hex}-{sale.tool.split('.')[0]}",
            "principal": caller.principal,
            "month": now.astimezone(timezone.utc).strftime("%Y-%m"),
            "ts": now.isoformat(),
            "tool": sale.tool,
            "model": sale.model,
            "origin": caller.origin,
            "proposed_cost_usd": self._priced(sale.model, most),
        }

    def _priced(self, model: str, usage: Usage) -> float:
        cost = _amount(self.price(model, usage), what="price")
        if cost < 0:
            raise ValueError("price gave a negative amount")
        return cost

    def _admit(self, row: dict, caller: Caller, sale: Sale) -> int:
        """Write the call down and fill *row* with it, or refuse
        (:func:`~enlace_metering.admission.admit`); the most tokens it reads. What cannot
        be told (a price, a balance, the ledger) refuses the call."""
        try:
            now = self.now()  # once, or a month's end may come between the two uses
            read = sale.read()
            new = self._row(caller, sale, read, now)
            row.update(
                admit(self.ledger, self.policy, new, now=now, groups=caller.groups)
            )
            return read
        except NotAdmitted as e:
            raise _refusal(e.decision) from None
        except FuelRefused:
            raise
        except Exception as e:  # noqa: BLE001 - nothing runs that is not written down
            _log_error("admitting a call", e)
            raise FuelRefused("busy") from None

    def _settled(
        self,
        sale,
        read,
        row,
        used,
        untold: list,
        *,
        ran,
        ended,
        stopped,
        refused,
        overran,
    ) -> dict:
        """What the row says at the end. A call whose usage was not told to the last word
        counts the most it can have used, and says that this is no exact figure. One that
        did not end was *stopped* from here, or else failed by itself, or was *refused*.

        ``most_cost_usd`` is what it can have cost at most, seen or not: a cap that asks
        for it (``lower_bound_at_proposed``) counts that, not what the person pays."""
        if not ran:
            return {"status": "error", "error": "cancelled", "cost_usd": 0.0}
        fields: dict = {"status": "done" if ended else "error"}
        if not ended and "error" not in row:
            fields["error"] = "cancelled"
        exact = ended and used is not None and not any(untold) and not overran
        if not exact:
            fields["cost_is_lower_bound"] = True
            nothing_said = not ended and used is None and not untold
            if nothing_said and (sale.free_until_first or not stopped):
                if refused:  # and so it said: this is no guess
                    fields["most_cost_usd"] = 0.0
                return {**fields, "cost_usd": 0.0}  # it did no work, as far as is known
        try:
            if not exact:
                told = used or Usage()
                wrote = told.output_tokens + self.count_tokens("".join(untold))
                most = max(sale.max_output_tokens, told.output_tokens)
                read = told.input_tokens or read
                used = Usage(read, min(wrote, most))
                if overran:  # it keeps to no cap: all that it wrote may be billed
                    most = max(most, wrote)
                fields["most_cost_usd"] = self._priced(sale.model, Usage(read, most))
            cost = self._priced(sale.model, used)
        except Exception as e:  # noqa: BLE001 - keep the most it can cost
            _log_error("pricing", e)
            return {**fields, "cost_is_lower_bound": True}
        tokens = {
            "input_tokens": used.input_tokens,
            "output_tokens": used.output_tokens,
        }
        if used.cached_tokens:
            tokens["cached_tokens"] = used.cached_tokens
        return {**fields, **tokens, "cost_usd": cost}

    def _settle(self, row: dict, fields: dict) -> None:
        started = dict(row)
        row.update(fields)
        try:
            settle(self.ledger, started, fields)
        except Exception as e:  # noqa: BLE001 - the first row stands, at the most
            _log_error(f"settling {row['id']}", e)
