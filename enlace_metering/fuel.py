"""Model calls sold as credits: the public wire ``fuel/1`` over the ledger and the gate.

A web page can take AI "fuel" from an endpoint that holds the credential itself, so the
page sends no key. The wire is ``fuel/1`` (its contract: ``docs/endpoint.md`` of
https://github.com/addaix/byok): ``GET hello`` says a label, a unit and a balance;
``POST complete`` takes a prompt and streams the answer. This module is the server side,
in two parts that know nothing of each other's business:

- :func:`fuel_app`, the wire: an ASGI app with the two routes. It checks the page's
  ``Origin`` and the body, asks *principal_of* who is calling, and turns what a
  :class:`FuelHandler` yields into the stream. It counts nothing.
- :class:`MeteredModel`, a handler: it prices a call, asks the policy, writes the call in
  the :class:`~enlace_metering.ledger.UsageLedger` before it runs, streams the model's
  answer and settles the row with what was really used.

:func:`mk_fuel_proxy` puts the second behind the first::

    ledger = UsageLedger(store)
    app = mk_fuel_proxy(
        ledger=ledger,
        call_model=my_provider,                # async generator: text, then Usage
        price=my_price,                        # (model, Usage) -> USD
        models=["m-1"],
        origins=["https://apps.example.com"],
        balance=prepaid_balance(ledger, granted=credit_bought),
        credits_per_usd=100,
    )
    platform.mount("/api/fuel", app)

**What a call costs while nobody knows yet.** The row written before the call carries the
most the call can cost (every byte of the prompt as a token, and the whole output cap), so
calls that run side by side cannot together pass a cap or a balance that each would pass
alone. The row is then rewritten with the real cost. If the process dies in between, or
the ledger cannot be written then, the row stays at that highest figure: never free, until
:func:`settle_abandoned` is run.

**What a page that closes early pays.** What the model told of its usage, and the most
that what it said since can have been (*count_tokens*), or closing before the last word
would be a way to pay less. A provider that tells what it read before it answers, as some
do, makes that exact for the prompt. What a model did and nobody told, thinking before its
first word say, is not seen and not paid.

**Limits.** The check and the first row are one step for each person within a process (a
lock), and for everybody together when the ledger has an ``overall`` policy; several
processes sharing a store can each let one call through at the same moment. The store must replace a row in one step: a row half written, and left so, refuses that
person's later calls. Pictures, tools and history are not part of ``fuel/1``.

Dependency-free: plain ASGI, for any server that runs asyncio.
"""

from __future__ import annotations

import asyncio
import contextvars
import inspect
import json
import logging
import math
import re
import threading
import time
import uuid
import weakref
from collections import Counter
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import (
    Any,
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Hashable,
    Iterable,
    Mapping,
    Optional,
    Protocol,
    Sequence,
    Union,
)

from .admission import NotAdmitted, admit, settle
from .ledger import ABANDONED, UsageLedger, _entry_ts, safe_principal, writing
from .policy import (
    Decision,
    GatePolicy,
    GateRequest,
    balance_gate,
    require_all,
    unlimited,
)

_logger = logging.getLogger(__name__)

#: The wire version spoken here.
FUEL_WIRE = "fuel/1"
#: The longest ``complete`` body read, in bytes.
MAX_BODY = 256 * 1024
#: The longest answer asked of a model, in tokens, when the host names no other.
DFLT_MAX_OUTPUT_TOKENS = 1024
#: How long a model may stay silent before the call is given up, in seconds.
DFLT_SILENCE_S = 120.0
#: How long a page may take to send its request, in seconds.
DFLT_BODY_S = 30.0
#: How many calls of one person run side by side.
DFLT_AT_ONCE = 4
#: Tokens that a provider may add around the texts it is given.
FRAMING_TOKENS = 64
#: An answer with more characters than this for each token it was allowed is not keeping
#: to ``max_output_tokens``: it is cut there.
MOST_CHARS_PER_TOKEN = 64
#: The answer is handed over once so many of its pieces wait to be sent.
_PIECES_AHEAD = 32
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
    *sentence*, if given, is what the page is told.

    >>> FuelRefused("no_credit").status, FuelRefused("what?").code
    (402, 'failed')
    """

    def __init__(
        self,
        code: str,
        *,
        status: Optional[int] = None,
        sentence: Optional[str] = None,
    ):
        self.code = code if code in REFUSALS else "failed"
        dflt_status, dflt_sentence = REFUSALS[self.code]
        self.sentence = sentence or dflt_sentence
        self.status = status or dflt_status
        super().__init__(self.code)


@dataclass(frozen=True)
class Caller:
    """Who is asking: the signed-in *principal*, on a page of *origin*, in *groups*."""

    principal: str
    origin: Optional[str] = None
    groups: Collection[str] = frozenset()


@dataclass(frozen=True)
class Ask:
    """One ``complete`` request, its fields checked. *model* is only a wish."""

    prompt: str
    system: Optional[str] = None
    model: Optional[str] = None
    max_output_tokens: Optional[int] = None


@dataclass(frozen=True)
class Usage:
    """What a call used so far, in tokens. A model may say it several times: the last
    one counts, and a text that comes after it is counted on top. *finish_reason* is ``stop``, ``length`` or ``content-filter``.

    One that thinks before it speaks should say it as it goes: nothing else tells what a
    call that is given up had used by then."""

    input_tokens: int = 0
    output_tokens: int = 0
    finish_reason: str = "stop"


@dataclass(frozen=True)
class Finish:
    """The end of an answer: what the wire's ``finish`` event says."""

    reason: str = "stop"
    metadata: Optional[Mapping[str, Any]] = None


class FuelHandler(Protocol):
    """What :func:`fuel_app` needs behind it. Both refuse with :class:`FuelRefused`."""

    async def hello(self, caller: Caller) -> Mapping[str, Any]:
        """The ``fuel`` object without its ``wire``: ``label``, ``unit``, ``balance``…"""
        ...

    def complete(self, caller: Caller, ask: Ask) -> AsyncIterator[Union[str, Finish]]:
        """The pieces of the answer, then a :class:`Finish`. Closed early on a cancel."""
        ...


#: Who the request is from, given its ASGI scope: ``None`` when nobody is signed in.
PrincipalOf = Callable[
    [Mapping[str, Any]], Union[Optional[str], Awaitable[Optional[str]]]
]
#: The groups that the request's account is in, given its ASGI scope.
GroupsOf = Callable[
    [Mapping[str, Any]],
    Union[Optional[Iterable[str]], Awaitable[Optional[Iterable[str]]]],
]
#: Runs a model: pieces of text, and :class:`Usage` whenever it is known.
CallModel = Callable[[Ask], AsyncIterator[Union[str, Usage]]]
#: What a call costs, in USD, given the model and what was used.
Price = Callable[[str, Usage], float]


def signed_in_user(scope: Mapping[str, Any]) -> Optional[str]:
    """The account enlace_auth's gate found for this request (``request.state.user_id``).

    The visitors of an app behind a shared password are one account, ``shared``, which
    has no credit of its own: nobody.

    >>> signed_in_user({"state": {"user_id": "ann@example.com"}})
    'ann@example.com'
    >>> signed_in_user({"state": {"user_id": "shared"}}), signed_in_user({})
    (None, None)
    """
    user = (scope.get("state") or {}).get("user_id")
    return None if not user or user == "shared" else str(user)


def signed_in_groups(scope: Mapping[str, Any]) -> Iterable[str]:
    """The groups that enlace_auth's gate put beside the account
    (``request.state.user_groups``), for :func:`~enlace_metering.policy.per_group`.

    >>> signed_in_groups({"state": {"user_groups": {"staff"}}}), signed_in_groups({})
    ({'staff'}, ())
    """
    return (scope.get("state") or {}).get("user_groups") or ()


# --- The wire


def parse_ask(body: bytes) -> Ask:
    """The ``complete`` body as an :class:`Ask`; a :class:`ValueError` says what is wrong.

    >>> parse_ask(b'{"wire": "fuel/1", "prompt": "Hi", "maxOutputTokens": 9}')
    Ask(prompt='Hi', system=None, model=None, max_output_tokens=9)
    >>> parse_ask(b'{"prompt": "Hi"}')
    Traceback (most recent call last):
      ...
    ValueError: the body must say "wire": "fuel/1"
    """
    try:
        data = json.loads(body)
    except (ValueError, RecursionError):
        raise ValueError("the body must be JSON") from None
    if not isinstance(data, dict) or data.get("wire") != FUEL_WIRE:
        raise ValueError(f'the body must say "wire": "{FUEL_WIRE}"')
    prompt, cap = data.get("prompt"), data.get("maxOutputTokens")
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("prompt must be a text that is not empty")
    for name in ("system", "model"):
        if not isinstance(data.get(name), (str, type(None))):
            raise ValueError(f"{name} must be a text")
    if cap is not None and (type(cap) is not int or cap <= 0):
        raise ValueError("maxOutputTokens must be a whole number above 0")
    return Ask(prompt, data.get("system") or None, data.get("model") or None, cap)


def _checked_origins(origins: Iterable[str]) -> frozenset:
    """*origins* as browsers send them; anything that is not one is refused at once."""
    if isinstance(origins, str):
        raise TypeError("origins must be a list of origins, not one text")
    checked = frozenset(origins)
    if not checked:
        raise ValueError("origins must name the pages that may call, at least one")
    for origin in checked:
        if not re.fullmatch(r"https?://[a-z0-9.\-\[\]:]+", origin):
            raise ValueError(
                f"{origin!r} is no origin: write https://host[:port], lower case, "
                "without a path or a final slash"
            )
    return checked


def _event(data: Union[str, Mapping[str, Any]]) -> bytes:
    text = data if isinstance(data, str) else json.dumps(data, separators=(",", ":"))
    return f"data: {text}\n\n".encode()


class _Gone(Exception):
    """The page closed the request."""


def fuel_app(
    handler: FuelHandler,
    *,
    origins: Iterable[str],
    principal_of: PrincipalOf = signed_in_user,
    groups_of: GroupsOf = signed_in_groups,
    max_body: int = MAX_BODY,
    body_s: float = DFLT_BODY_S,
):
    """The ASGI app that speaks ``fuel/1`` for *handler*: ``GET /hello``, ``POST /complete``.

    *origins* are the pages that may call (``https://apps.example.com``). ``complete``
    needs one of them in its ``Origin`` and a JSON body, so no other page can spend a
    signed-in person's credit; there is no way to allow every page. *principal_of* tells
    who is calling from the ASGI scope (default: enlace_auth's signed-in account); nobody
    is a 401. *groups_of* tells the same way which groups they are in, at every call; when
    it cannot, the call is refused. A body longer than *max_body* bytes, or not there after *body_s* seconds, is
    refused. Whatever goes wrong inside is answered with a code of the wire, and only the
    kind of the error is logged.
    """
    allowed = _checked_origins(origins)

    async def caller_of(scope, origin) -> Caller:
        try:
            principal = principal_of(scope)
            if inspect.isawaitable(principal):
                principal = await principal
            groups = groups_of(scope) if principal else ()
            if inspect.isawaitable(groups):
                groups = await groups
            if isinstance(groups, str):  # else each letter would be a group
                raise TypeError("groups_of gives a set of names, not one text")
            groups = frozenset(groups or ())
        except Exception as e:  # noqa: BLE001 - who it is cannot be told: nobody spends
            _log_error("telling who is calling", e)
            raise FuelRefused("busy") from None
        try:
            return Caller(safe_principal(principal or ""), origin, groups)
        except (ValueError, AttributeError):
            raise FuelRefused("no_source", status=401) from None

    async def hello(scope, headers, origin) -> tuple[int, dict]:
        # A page's GET to its own site carries no Origin; another site's cannot read it.
        if origin is not None and origin not in allowed:
            raise FuelRefused("no_source")
        fuel = await handler.hello(await caller_of(scope, origin))
        return 200, {"fuel": {"wire": FUEL_WIRE, **fuel}}

    async def complete(scope, headers, origin, receive, send, cors) -> None:
        if origin not in allowed:
            raise FuelRefused("no_source")
        kind = headers.get("content-type", "").split(";")[0].strip().lower()
        if kind != "application/json":
            raise FuelRefused("failed", status=415)
        caller = await caller_of(scope, origin)
        try:
            async with _no_longer_than(body_s):
                body = await _read_body(receive, max_body)
            ask = parse_ask(body)
        except asyncio.TimeoutError:
            raise FuelRefused("failed", status=408) from None
        except ValueError:
            raise FuelRefused("failed", status=400) from None
        await _stream(handler.complete(caller, ask), receive, send, cors)

    async def app(scope, receive, send_it) -> None:
        if scope["type"] == "lifespan":
            return await _no_lifespan(receive, send_it)
        if scope["type"] != "http":
            return await send_it({"type": "websocket.close", "code": 1000})
        begun = False

        async def send(message) -> None:
            nonlocal begun
            begun = True
            await send_it(message)

        headers, origin = _headers_of(scope)
        cors = [(b"vary", b"Origin")]
        if origin in allowed:
            cors.append((b"access-control-allow-origin", origin.encode()))
        route = (scope["method"], _path_in_app(scope))
        try:
            if route[0] == "OPTIONS" and route[1] in ("/hello", "/complete"):
                if origin not in allowed:
                    raise FuelRefused("no_source")
                cors += [
                    (b"access-control-allow-methods", b"GET, POST"),
                    (b"access-control-allow-headers", b"content-type"),
                    (b"access-control-max-age", b"600"),
                ]
                await _send_json(send, 204, None, cors)
            elif route == ("GET", "/hello"):
                await _send_json(send, *await hello(scope, headers, origin), cors)
            elif route == ("POST", "/complete"):
                await complete(scope, headers, origin, receive, send, cors)
            else:
                raise FuelRefused("no_source", status=404)
        except _Gone:
            pass
        except FuelRefused as e:
            await _send_json(
                send, e.status, {"error": e.sentence, "code": e.code}, cors
            )
        except Exception as e:  # noqa: BLE001 - its words may be a provider's
            _log_error("answering", e)
            if begun:
                return  # nothing more can be said: the page sees no end to its answer
            refused = FuelRefused("busy")
            body = {"error": refused.sentence, "code": refused.code}
            await _send_json(send, refused.status, body, cors)

    return app


def _log_error(doing: str, error: BaseException) -> None:
    """Its kind only: the text may quote a prompt or a key."""
    _logger.warning("enlace_metering.fuel: %s failed: %s", doing, type(error).__name__)


def _headers_of(scope) -> tuple[dict, Optional[str]]:
    """The request's headers, and its one ``Origin`` (two of them are none allowed)."""
    pairs = [
        (k.decode("latin-1").lower(), v.decode("latin-1")) for k, v in scope["headers"]
    ]
    origins = [v for k, v in pairs if k == "origin"]
    return dict(pairs), (", ".join(origins) if origins else None)


def _path_in_app(scope) -> str:
    """The path under the place this app is mounted at, however the host tells it."""
    path, root = scope["path"], scope.get("root_path") or ""
    return path[len(root) :] if root and path.startswith(root + "/") else path


async def _no_lifespan(receive, send) -> None:
    while True:
        kind = (await receive())["type"]
        await send({"type": f"{kind}.complete"})
        if kind == "lifespan.shutdown":
            return


async def _read_body(receive, max_body: int) -> bytes:
    body = bytearray()
    while True:
        message = await receive()
        if message["type"] == "http.disconnect":
            raise _Gone
        body += message.get("body", b"")
        if len(body) > max_body:
            raise FuelRefused("failed", status=413)
        if not message.get("more_body"):
            return bytes(body)


async def _send_json(send, status: int, body: Optional[dict], headers: list) -> None:
    data = b"" if body is None else json.dumps(body).encode()
    kind = [] if body is None else [(b"content-type", b"application/json")]
    if status != 204:
        kind.append((b"content-length", str(len(data)).encode()))
    plain = [(b"cache-control", b"no-store"), (b"x-content-type-options", b"nosniff")]
    start = {"type": "http.response.start", "status": status}
    await send({**start, "headers": [*kind, *plain, *headers]})
    await send({"type": "http.response.body", "body": data})


async def _stream(pieces: AsyncIterator, receive, send, headers: list) -> None:
    """Send *pieces* as the wire's events. The first is awaited before the 200, so a call
    refused before it answered is a status; closing the request closes *pieces*.

    *pieces* run in one task from the first to the last, apart from the sending: a
    provider's own time limits and task groups hold over the whole answer, and a page that
    reads slowly, or not at all, keeps no provider waiting.
    """
    waiting: asyncio.Queue = asyncio.Queue()
    started = False

    async def events(*items) -> None:
        nonlocal started
        if not started:
            started = True
            kinds = [
                (b"content-type", b"text/event-stream"),
                (b"cache-control", b"no-store"),
                (b"x-content-type-options", b"nosniff"),
                (b"x-accel-buffering", b"no"),
            ]
            start = {"type": "http.response.start", "status": 200}
            await send({**start, "headers": [*kinds, *headers]})
            items = ({"type": "start"}, {"type": "text-start", "id": "t"}, *items)
        body = b"".join(map(_event, items))
        await send({"type": "http.response.body", "body": body, "more_body": True})

    async def run() -> None:
        end: Any = FuelRefused("failed")  # an answer without its end is no answer
        try:
            async with _closed_after(pieces):
                async for piece in pieces:
                    if isinstance(piece, Finish):
                        end = piece
                        break
                    if not isinstance(piece, str):
                        raise TypeError("a piece of an answer is a text")
                    waiting.put_nowait(piece)
                    if waiting.qsize() > _PIECES_AHEAD:
                        await asyncio.sleep(0)  # a model that never waits
        except FuelRefused as e:
            end = e
        except _ENDS:
            raise
        except BaseException as e:  # noqa: BLE001 - its words may be a provider's
            _log_error("the call", e)  # a task group's error is no Exception
            end = FuelRefused("failed")
        finally:
            waiting.put_nowait(end)

    async def until_closed() -> None:
        while (await receive())["type"] != "http.disconnect":
            pass
        waiting.put_nowait(_Gone())

    running = asyncio.ensure_future(run())
    # Seen, or asyncio logs it, words and all: a provider may raise SystemExit("key ...").
    running.add_done_callback(lambda task: task.cancelled() or task.exception())
    watching = asyncio.ensure_future(until_closed())
    try:
        while True:
            piece = await waiting.get()
            if isinstance(piece, _Gone):
                raise piece
            if isinstance(piece, FuelRefused):
                if not started:
                    raise piece
                words = {"errorText": piece.sentence, "code": piece.code}
                await events({"type": "error", **words}, "[DONE]")
                break
            if isinstance(piece, Finish):
                end: dict = {"type": "finish", "finishReason": piece.reason}
                if piece.metadata:
                    end["messageMetadata"] = dict(piece.metadata)
                await events({"type": "text-end", "id": "t"}, end, "[DONE]")
                break
            if piece:
                await events({"type": "text-delta", "id": "t", "delta": piece})
        await send({"type": "http.response.body", "body": b""})
    finally:
        watching.cancel()
        if not running.done():  # this request is given up
            _given_up.add(running)
            running.cancel()
        await asyncio.wait({running, watching})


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


# --- Metering


def prepaid_balance(
    ledger: UsageLedger, granted: Callable[[str], float]
) -> Callable[[str], float]:
    """What is left of the USD *granted* to a principal once the ledger's rows are paid.

    The ledger is the only record of what was spent. Calls under way are included at what
    they were expected to cost: a tool of :class:`MeteringMiddleware` too, when it was given
    an ``estimate_cost`` (without one it counts once it has ended). All of the person's
    rows are read each time: with thousands of them, give the ledger
    ``remember_settled=True``, which reads each settled one once.

    >>> ledger = UsageLedger({})
    >>> row = {"principal": "ann", "month": "2026-01", "id": "1"}
    >>> _ = ledger.record({**row, "ts": "2026-01-02T00:00:00+00:00", "cost_usd": 2.0})
    >>> prepaid_balance(ledger, {"ann": 5.0}.__getitem__)("ann")
    3.0
    >>> _ = ledger.record({**row, "id": "2", "ts": "2026-01-02T00:00:01+00:00",
    ...                    "status": "started", "proposed_cost_usd": 1.0})
    >>> prepaid_balance(ledger, {"ann": 5.0}.__getitem__)("ann")
    2.0
    """
    ever = datetime(1970, 1, 1, tzinfo=timezone.utc)

    def left(principal: str) -> float:
        spent = ledger.spend_since(principal, ever, started_at_proposed=True)
        return granted(principal) - spent

    return left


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


def settle_abandoned(
    ledger: UsageLedger,
    *,
    older_than: timedelta,
    tools: Collection[str] = ("fuel.complete",),
    now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
) -> int:
    """Settle at nothing the calls that a process left at their highest price when it was
    killed, and say how many.

    Nobody knows what they used, and the person did not end them. (A cap over everybody,
    :func:`~enlace_metering.policy.total_cap`, goes on counting them.) *older_than*: longer
    than any call can last, or one that still runs is settled too. *tools*: whose calls,
    by the ``tool`` of their rows; name your MCP tools too when :func:`prepaid_balance`
    or a cap with ``started_at_proposed`` counts them. Run it when the server starts, or
    now and then.

    >>> ledger = UsageLedger({})
    >>> row = {"principal": "ann", "month": "2026-01", "id": "1", "tool": "fuel.complete"}
    >>> _ = ledger.record({**row, "ts": "2026-01-02T00:00:00+00:00", "cost_usd": 2.0,
    ...                    "status": "started"})
    >>> settle_abandoned(ledger, older_than=timedelta(hours=1))
    1
    >>> [(row["status"], row["cost_usd"]) for row in ledger.store.values()]
    [('error', 0.0)]
    """
    before, settled = now() - older_than, 0
    for key in list(ledger.store):
        try:
            row = ledger.store[key]
            began = _entry_ts(row)
            ours = row.get("tool") in tools and row.get("status") == "started"
        except Exception as e:  # noqa: BLE001 - one row that cannot be read
            _log_error("reading a row", e)
            continue
        if not ours or began is None or began >= before:
            continue
        with writing(ledger, row["principal"]):
            row = dict(ledger.store[key])
            if row["status"] == "started":  # it has not ended meanwhile
                ended = {"status": "error", "error": ABANDONED, "cost_usd": 0.0}
                ledger.record({**row, **ended, "cost_is_lower_bound": True})
                settled += 1
    return settled


#: What a call is in the ledger.
_TOOL = "fuel.complete"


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


def _checked_usage(used: Usage) -> Usage:
    """*used*, if its counts can be priced."""
    for count in (used.input_tokens, used.output_tokens):
        if type(count) is not int or count < 0:
            raise ValueError("a usage counts tokens in whole numbers")
    return used


class MeteredModel:
    """A :class:`FuelHandler` that sells *call_model*'s answers against the ledger.

    Args:
        ledger: where every call is written, before it runs and once it ended.
        call_model: runs a model on an :class:`Ask` whose ``model`` and
            ``max_output_tokens`` are set by this class: an async generator of text, and
            of :class:`Usage` whenever the provider tells it. It must keep to that
            ``max_output_tokens``, which the credit was checked for. It refuses with
            :class:`FuelRefused`; any other error is ``failed``, its words kept here. An
            error before any text or ``Usage`` costs the person nothing: if your provider
            bills you for such a call, yield its ``Usage`` before you raise. A cap over
            what may have been spent (:func:`~enlace_metering.policy.total_cap`) counts
            such an error at the most the call can cost, but one that says the provider
            did no work at nothing: raise ``FuelRefused("busy")`` or ``"rate_limit"``
            then. One request for each call: an SDK that tries again by itself is billed
            for each, so turn that off.
        price: ``(model, Usage) -> USD``. It must not fall when either count grows.
        models: the models a page may name; the first is used for any other name.
        policy: a :data:`~enlace_metering.policy.GatePolicy` over the most the call can
            cost (default: none but the balance).
        balance: ``principal -> USD`` left (:func:`prepaid_balance`), shown by the hello
            and required to cover the most the call can cost. It, *policy* and the
            ledger's store are called from several threads.
        credits_per_usd: sell in credits, so many to the dollar; ``None``: in dollars.
        label: how a page names this fuel.
        max_output_tokens: the longest answer; a page may ask for less.
        silence_s: how long the model may say nothing before the call is given up.
        at_once: how many calls of one person run side by side; more are refused.
        count_tokens: the tokens of a text, for the most a call can cost and for what it
            used when nobody tells. The default never counts too few, and up to four
            times too many for English; your model's own tokenizer is closer.
        now: the clock.
    """

    def __init__(
        self,
        *,
        ledger: UsageLedger,
        call_model: CallModel,
        price: Price,
        models: Sequence[str],
        policy: Optional[GatePolicy] = None,
        balance: Optional[Callable[[str], float]] = None,
        credits_per_usd: Optional[float] = None,
        label: str = "Credits",
        max_output_tokens: int = DFLT_MAX_OUTPUT_TOKENS,
        silence_s: float = DFLT_SILENCE_S,
        at_once: int = DFLT_AT_ONCE,
        count_tokens: Callable[[str], int] = most_tokens,
        now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ):
        if isinstance(models, str) or not models:
            raise ValueError("models must list at least one model")
        if credits_per_usd is not None and not credits_per_usd > 0:
            raise ValueError("credits_per_usd must be above 0")
        if at_once < 1:
            raise ValueError("at_once must be 1 or more")
        if policy is None and balance is None:
            raise ValueError(
                "nothing limits what is spent: give a balance or a policy "
                "(unlimited() to only record)"
            )
        self.ledger, self.call_model, self.price = ledger, call_model, price
        self.models, self.label = tuple(models), label
        self.max_output_tokens, self.silence_s, self.now = (
            max_output_tokens,
            silence_s,
            now,
        )
        self.unit = "usd" if credits_per_usd is None else "credits"
        self._per_usd = credits_per_usd or 1
        self.balance = None
        gates = [policy or unlimited()]
        if balance is not None:
            self.balance = lambda who: _amount(balance(who), what="balance")
            gates.insert(0, balance_gate(self.balance))
        self.policy = require_all(*gates)
        self.at_once, self.count_tokens = at_once, count_tokens
        self._running: Counter = Counter()
        self._reading: dict[Hashable, Future] = {}
        self._counting = threading.Lock()

    @contextmanager
    def _turn(self, who: str):
        """One of the few calls that a person may have under way."""
        with self._counting:
            if self._running[who] >= self.at_once:
                raise FuelRefused("rate_limit")
            self._running[who] += 1
        try:
            yield
        finally:
            with self._counting:
                self._running[who] -= 1
                if not self._running[who]:
                    del self._running[who]

    async def _left(self, who: str) -> float:
        """The balance of *who*."""
        return await self._shared(who, lambda: self.balance(who))

    async def _shared(self, asked: Hashable, work: Callable[[], Any]) -> Any:
        """What *work* finds. Whoever asks the same while it is being read waits for that
        one reading: many hellos take one thread, and none is refused."""
        with self._counting:
            reading = self._reading.get(asked)
            if reading is None:
                inside = contextvars.copy_context()
                reading = _THREADS.submit(inside.run, work)
                self._reading[asked] = reading
                reading.add_done_callback(lambda _: self._reading.pop(asked, None))
        return await asyncio.shield(asyncio.wrap_future(reading))

    async def hello(self, caller: Caller) -> Mapping[str, Any]:
        fuel = {"label": self.label, "unit": self.unit}
        if getattr(self.ledger, "overall", None) is not None:
            asked = "open", caller.origin, frozenset(caller.groups)
            refused = await self._shared(asked, lambda: self._closed_to(caller))
            if refused is not None:
                raise refused
        if self.balance is None:
            return fuel
        left = await self._left(safe_principal(caller.principal))
        if left <= 0:
            raise FuelRefused("no_credit")
        return {**fuel, "balance": self._sold(left)}

    def _closed_to(self, caller: Caller) -> Optional[FuelRefused]:
        """What a hello is told while the ledger's ``overall`` lets no call in."""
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

    async def complete(self, caller: Caller, ask: Ask):
        caller = replace(caller, principal=safe_principal(caller.principal))
        ask = replace(
            ask,
            model=ask.model if ask.model in self.models else self.models[0],
            max_output_tokens=min(
                ask.max_output_tokens or self.max_output_tokens, self.max_output_tokens
            ),
        )
        row: dict = {}
        used: Optional[Usage] = None
        untold: list[str] = []  # said since the usage was last told
        room = ask.max_output_tokens * MOST_CHARS_PER_TOKEN
        ran, ended, stopped, too_late = False, False, True, lambda: False
        refused = False
        before = _cancels()
        with self._turn(caller.principal):
            try:
                await _to_its_end(lambda: self._admit(row, caller, ask))
                ran = True
                async with _closed_after(self.call_model(ask)) as pieces:
                    while room >= 0:
                        try:
                            async with _no_longer_than(self.silence_s) as too_late:
                                piece = await pieces.__anext__()
                        except StopAsyncIteration:
                            if too_late():  # it ended because we stopped it
                                raise asyncio.TimeoutError from None
                            break
                        if isinstance(piece, Usage):
                            used, untold = _checked_usage(piece), []
                        elif isinstance(piece, str):
                            untold.append(piece)
                            room -= len(piece)
                        else:
                            raise TypeError("a model yields texts and Usage")
                        if too_late():
                            raise asyncio.TimeoutError
                        if isinstance(piece, str):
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
                refused = known and e.code in _NOT_RUN
                if isinstance(e, asyncio.CancelledError):  # of a task inside it
                    raise FuelRefused("failed") from None
                if isinstance(e, (TimeoutError, asyncio.TimeoutError)):  # its own limit
                    raise FuelRefused("busy") from None
                raise
            finally:
                if "id" in row:  # it was written: say what became of it
                    how = dict(ran=ran, ended=ended, stopped=stopped, refused=refused)
                    how["overran"] = room < 0
                    cost = self._settled(ask, row, used, untold, **how)
                    await _to_its_end(lambda: self._settle(row, cost))
        metadata: dict = {"model": ask.model, "cost": self._sold(row["cost_usd"])}
        reason = "stop"
        if used is not None:
            reason = used.finish_reason
            if not any(untold):  # else it is not all that was used
                tokens = {"inputTokens": used.input_tokens}
                metadata["usage"] = {**tokens, "outputTokens": used.output_tokens}
        if room < 0:
            _logger.warning(
                "enlace_metering.fuel: call_model does not keep to max_output_tokens"
            )
            reason = "length"
        yield Finish(reason if reason in _FINISH_REASONS else "error", metadata)

    def _sold(self, usd: float) -> float:
        """*usd* in the unit it is sold in."""
        return round(usd * self._per_usd, 6)

    def _row(self, caller: Caller, ask: Ask, now: datetime) -> dict:
        """The call's row in the ledger, at the most it can cost."""
        most = Usage(self._read_by(ask), ask.max_output_tokens)
        return {
            "id": f"{time.time_ns()}-{uuid.uuid4().hex}-fuel",
            "principal": caller.principal,
            "month": now.astimezone(timezone.utc).strftime("%Y-%m"),
            "ts": now.isoformat(),
            "tool": _TOOL,
            "model": ask.model,
            "origin": caller.origin,
            "proposed_cost_usd": self._priced(ask.model, most),
        }

    def _read_by(self, ask: Ask) -> int:
        """The most tokens that the model reads."""
        read = self.count_tokens(ask.prompt) + self.count_tokens(ask.system or "")
        return read + FRAMING_TOKENS

    def _priced(self, model: str, usage: Usage) -> float:
        cost = _amount(self.price(model, usage), what="price")
        if cost < 0:
            raise ValueError("price gave a negative amount")
        return cost

    def _admit(self, row: dict, caller: Caller, ask: Ask) -> None:
        """Write the call down and fill *row* with it, or refuse
        (:func:`~enlace_metering.admission.admit`). What cannot be told (a price, a
        balance, the ledger) refuses the call."""
        try:
            now = (
                self.now()
            )  # once: at a month's end, asked and written in the same one
            new = self._row(caller, ask, now)
            row.update(
                admit(
                    self.ledger,
                    self.policy,
                    new,
                    now=now,
                    groups=caller.groups,
                )
            )
        except NotAdmitted as e:
            raise _refusal(e.decision) from None
        except FuelRefused:
            raise
        except Exception as e:  # noqa: BLE001 - nothing runs that is not written down
            _log_error("admitting a call", e)
            raise FuelRefused("busy") from None

    def _settled(
        self, ask, row, used, untold: list, *, ran, ended, stopped, refused, overran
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
        exact = ended and used is not None and not any(untold)
        if not exact:
            fields["cost_is_lower_bound"] = True
            if not ended and not stopped and used is None and not untold:
                if refused:  # and so it said: this is no guess
                    fields["most_cost_usd"] = 0.0
                return {**fields, "cost_usd": 0.0}  # by the provider, before any work
        try:
            if not exact:
                told = used or Usage()
                wrote = told.output_tokens + self.count_tokens("".join(untold))
                most = max(ask.max_output_tokens, told.output_tokens)
                read = told.input_tokens or self._read_by(ask)
                used = Usage(read, min(wrote, most))
                if overran:  # it keeps to no cap: all that it wrote may be billed
                    most = max(most, wrote)
                fields["most_cost_usd"] = self._priced(ask.model, Usage(read, most))
            cost = self._priced(ask.model, used)
        except Exception as e:  # noqa: BLE001 - keep the most it can cost
            _log_error("pricing", e)
            return {**fields, "cost_is_lower_bound": True}
        tokens = {
            "input_tokens": used.input_tokens,
            "output_tokens": used.output_tokens,
        }
        return {**fields, **tokens, "cost_usd": cost}

    def _settle(self, row: dict, fields: dict) -> None:
        started = dict(row)
        row.update(fields)
        try:
            settle(self.ledger, started, fields)
        except Exception as e:  # noqa: BLE001 - the first row stands, at the most
            _log_error(f"settling {row['id']}", e)


def _refusal(decision: Decision) -> FuelRefused:
    """What the page is told of a policy's no."""
    if decision.closed:
        return FuelRefused("busy")
    if decision.call_too_large:  # trying again later would not help
        sentence = "This call is larger than one call may be."
        return FuelRefused("failed", status=413, sentence=sentence)
    return FuelRefused("no_credit" if decision.no_credit else "rate_limit")


def mk_fuel_proxy(
    *,
    origins: Iterable[str],
    principal_of: PrincipalOf = signed_in_user,
    groups_of: GroupsOf = signed_in_groups,
    max_body: int = MAX_BODY,
    body_s: float = DFLT_BODY_S,
    **metered,
):
    """The ``fuel/1`` endpoint that sells a model's answers: :func:`fuel_app` over a
    :class:`MeteredModel` (*metered*: its arguments)."""
    handler = MeteredModel(**metered)
    return fuel_app(
        handler,
        origins=origins,
        principal_of=principal_of,
        groups_of=groups_of,
        max_body=max_body,
        body_s=body_s,
    )


__all__ = [
    "FUEL_WIRE",
    "REFUSALS",
    "Ask",
    "Caller",
    "CallModel",
    "Finish",
    "FuelHandler",
    "FuelRefused",
    "GroupsOf",
    "MeteredModel",
    "Price",
    "PrincipalOf",
    "Usage",
    "fuel_app",
    "mk_fuel_proxy",
    "most_tokens",
    "parse_ask",
    "prepaid_balance",
    "settle_abandoned",
    "signed_in_groups",
    "signed_in_user",
]
