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
the ledger cannot be written then, the row stays at that highest figure: never free.

**Limits.** The check and the first row are one step within a process (a lock); several
processes sharing a store can each let one call through at the same moment. Pictures,
tools and history are not part of ``fuel/1``.

Dependency-free: plain ASGI, for any server that runs asyncio.
"""

from __future__ import annotations

import asyncio
import inspect
import itertools
import json
import logging
import math
import re
import threading
import time
from contextlib import aclosing
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import (
    Any,
    AsyncIterator,
    Awaitable,
    Callable,
    Iterable,
    Mapping,
    Optional,
    Protocol,
    Sequence,
    Union,
)

from .ledger import UsageLedger, safe_principal
from .policy import GatePolicy, GateRequest, balance_gate, require_all, unlimited

_logger = logging.getLogger(__name__)

#: The wire version spoken here.
FUEL_WIRE = "fuel/1"
#: The longest ``complete`` body read, in bytes.
MAX_BODY = 256 * 1024
#: The longest answer asked of a model, in tokens, when the host names no other.
DFLT_MAX_OUTPUT_TOKENS = 1024
#: How long a model may stay silent before the call is given up, in seconds.
DFLT_SILENCE_S = 120.0
#: Rough characters per token, for a call that ended before its usage was known.
CHARS_PER_TOKEN = 4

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

    >>> FuelRefused("no_credit").status, FuelRefused("what?").code
    (402, 'failed')
    """

    def __init__(self, code: str, *, status: Optional[int] = None):
        self.code = code if code in REFUSALS else "failed"
        dflt_status, self.sentence = REFUSALS[self.code]
        self.status = status or dflt_status
        super().__init__(self.code)


@dataclass(frozen=True)
class Caller:
    """Who is asking: the signed-in *principal*, on a page of *origin*."""

    principal: str
    origin: Optional[str] = None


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
    one counts. *finish_reason* is ``stop``, ``length`` or ``content-filter``."""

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
    max_body: int = MAX_BODY,
):
    """The ASGI app that speaks ``fuel/1`` for *handler*: ``GET /hello``, ``POST /complete``.

    *origins* are the pages that may call (``https://apps.example.com``). ``complete``
    needs one of them in its ``Origin`` and a JSON body, so no other page can spend a
    signed-in person's credit; there is no way to allow every page. *principal_of* tells
    who is calling from the ASGI scope (default: enlace_auth's signed-in account); nobody
    is a 401. Whatever goes wrong inside is answered with a code of the wire, and only
    the kind of the error is logged.
    """
    allowed = _checked_origins(origins)

    async def caller_of(scope, origin) -> Caller:
        try:
            principal = principal_of(scope)
            if inspect.isawaitable(principal):
                principal = await principal
        except Exception as e:  # noqa: BLE001 - who it is cannot be told: nobody spends
            _log_error("telling who is calling", e)
            raise FuelRefused("busy") from None
        try:
            return Caller(safe_principal(principal or ""), origin)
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
            ask = parse_ask(await _read_body(receive, max_body))
        except ValueError:
            raise FuelRefused("failed", status=400) from None
        await _stream(handler.complete(caller, ask), receive, send, cors)

    async def app(scope, receive, send) -> None:
        if scope["type"] == "lifespan":
            return await _no_lifespan(receive, send)
        if scope["type"] != "http":
            return await send({"type": "websocket.close", "code": 1000})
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
    refused before it answered is a status; closing the request closes *pieces*."""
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

    async def until_closed() -> None:
        while (await receive())["type"] != "http.disconnect":
            pass

    closed = asyncio.ensure_future(until_closed())
    try:
        async with aclosing(pieces):
            finish = None
            while finish is None:
                try:
                    piece = await _next_or_closed(pieces, closed)
                except FuelRefused as e:
                    if not started:
                        raise
                    words = {"errorText": e.sentence, "code": e.code}
                    await events({"type": "error", **words}, "[DONE]")
                    break
                if isinstance(piece, Finish):
                    finish = piece
                elif piece:
                    await events({"type": "text-delta", "id": "t", "delta": piece})
            if finish is not None:
                end: dict = {"type": "finish", "finishReason": finish.reason}
                if finish.metadata:
                    end["messageMetadata"] = dict(finish.metadata)
                await events({"type": "text-end", "id": "t"}, end, "[DONE]")
    finally:
        closed.cancel()
    await send({"type": "http.response.body", "body": b""})


async def _next_or_closed(pieces: AsyncIterator, closed: asyncio.Future):
    """The next of *pieces*, or :class:`_Gone` as soon as the request is closed."""
    if closed.done():  # a model that never waits is always done as soon
        raise _Gone
    coming = asyncio.ensure_future(pieces.__anext__())
    try:
        await asyncio.wait({coming, closed}, return_when=asyncio.FIRST_COMPLETED)
        if not coming.done():
            raise _Gone
        return coming.result()
    except StopAsyncIteration:
        raise FuelRefused("failed") from None  # an answer without its end is no answer
    except (FuelRefused, _Gone):
        raise
    except Exception as e:  # noqa: BLE001 - its words may be a provider's
        _log_error("the call", e)
        raise FuelRefused("failed") from None
    finally:
        if not coming.done():
            coming.cancel()
            await asyncio.wait({coming})


# --- Metering


def prepaid_balance(
    ledger: UsageLedger, granted: Callable[[str], float]
) -> Callable[[str], float]:
    """What is left of the USD *granted* to a principal once the ledger's rows are paid.

    The ledger is the only record of what was spent, calls under way included.

    >>> ledger = UsageLedger({})
    >>> row = {"principal": "ann", "month": "2026-01", "id": "1"}
    >>> _ = ledger.record({**row, "ts": "2026-01-02T00:00:00+00:00", "cost_usd": 2.0})
    >>> prepaid_balance(ledger, {"ann": 5.0}.__getitem__)("ann")
    3.0
    """
    ever = datetime(1970, 1, 1, tzinfo=timezone.utc)
    return lambda principal: granted(principal) - ledger.spend_since(principal, ever)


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


async def _to_its_end(work: Callable[[], Any]) -> Any:
    """Run *work* in a thread and wait for it, even while being cancelled: a row half
    written by a call that is given up would be counted for ever."""
    task = asyncio.ensure_future(asyncio.to_thread(work))
    cancelled = None
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as e:
            cancelled = e
        except Exception:  # noqa: BLE001 - told by result(), below
            break
    if cancelled is not None:
        if not task.cancelled():
            task.exception()  # seen
        raise cancelled
    return task.result()


class MeteredModel:
    """A :class:`FuelHandler` that sells *call_model*'s answers against the ledger.

    Args:
        ledger: where every call is written, before it runs and once it ended.
        call_model: runs a model on an :class:`Ask` whose ``model`` and
            ``max_output_tokens`` are set by this class: an async generator of text, and
            of :class:`Usage` whenever the provider tells it. It refuses with
            :class:`FuelRefused`; any other error is ``failed``, its words kept here.
        price: ``(model, Usage) -> USD``. It must not fall when either count grows.
        models: the models a page may name; the first is used for any other name.
        policy: a :data:`~enlace_metering.policy.GatePolicy` over the most the call can
            cost (default: none but the balance).
        balance: ``principal -> USD`` left (:func:`prepaid_balance`), shown by the hello
            and required to cover the most the call can cost.
        credits_per_usd: sell in credits, so many to the dollar; ``None``: in dollars.
        label: how a page names this fuel.
        max_output_tokens: the longest answer; a page may ask for less.
        silence_s: how long the model may say nothing before the call is given up.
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
        now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ):
        if isinstance(models, str) or not models:
            raise ValueError("models must list at least one model")
        if credits_per_usd is not None and not credits_per_usd > 0:
            raise ValueError("credits_per_usd must be above 0")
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
        self._one_at_a_time = threading.Lock()
        self._seq = itertools.count()

    async def hello(self, caller: Caller) -> Mapping[str, Any]:
        fuel = {"label": self.label, "unit": self.unit}
        if self.balance is None:
            return fuel
        left = await asyncio.to_thread(self.balance, caller.principal)
        if left <= 0:
            raise FuelRefused("no_credit")
        return {**fuel, "balance": self._sold(left)}

    async def complete(self, caller: Caller, ask: Ask):
        ask = replace(
            ask,
            model=ask.model if ask.model in self.models else self.models[0],
            max_output_tokens=min(
                ask.max_output_tokens or self.max_output_tokens, self.max_output_tokens
            ),
        )
        row: dict = {}
        used: Optional[Usage] = None
        said, ran, ended = 0, False, False
        try:
            await _to_its_end(lambda: self._admit(row, caller, ask))
            ran = True
            async with aclosing(self.call_model(ask)) as pieces:
                while True:
                    try:
                        piece = await asyncio.wait_for(
                            pieces.__anext__(), self.silence_s
                        )
                    except StopAsyncIteration:
                        break
                    if isinstance(piece, Usage):
                        used = piece
                    else:
                        said += len(piece)
                        yield piece
            ended = True
        except asyncio.TimeoutError:
            row["error"] = "TimeoutError"
            raise FuelRefused("busy") from None
        except Exception as e:
            row["error"] = e.code if isinstance(e, FuelRefused) else type(e).__name__
            raise
        finally:
            if "id" in row:  # it was written: say what became of it
                cost = self._settled(ask, row, used, said, ran=ran, ended=ended)
                await _to_its_end(lambda: self._settle(row, cost))
        metadata: dict = {"model": ask.model, "cost": self._sold(row["cost_usd"])}
        reason = "stop"
        if used is not None:
            reason = used.finish_reason
            tokens = {"inputTokens": used.input_tokens}
            metadata["usage"] = {**tokens, "outputTokens": used.output_tokens}
        yield Finish(reason if reason in _FINISH_REASONS else "error", metadata)

    def _sold(self, usd: float) -> float:
        """*usd* in the unit it is sold in."""
        return round(usd * self._per_usd, 6)

    def _row(self, caller: Caller, ask: Ask) -> dict:
        """The call's row in the ledger, at the most it can cost."""
        now = self.now()
        most = Usage(
            most_tokens(ask.prompt) + most_tokens(ask.system or "") + 64,  # its framing
            ask.max_output_tokens,
        )
        return {
            "id": f"{time.time_ns()}-{next(self._seq)}-fuel",
            "principal": caller.principal,
            "month": now.astimezone(timezone.utc).strftime("%Y-%m"),
            "ts": now.isoformat(),
            "tool": "fuel.complete",
            "model": ask.model,
            "origin": caller.origin,
            "proposed_cost_usd": self._priced(ask.model, most),
        }

    def _priced(self, model: str, usage: Usage) -> float:
        cost = _amount(self.price(model, usage), what="price")
        if cost < 0:
            raise ValueError("price gave a negative amount")
        return cost

    def _admit(self, row: dict, caller: Caller, ask: Ask) -> None:
        """Fill *row*, ask the policy and write it, or refuse: one step, so that calls
        side by side see each other. What cannot be told (a price, a balance, the
        ledger) refuses the call."""
        try:
            new = self._row(caller, ask)
            most = new["proposed_cost_usd"]
            request = GateRequest(
                principal=caller.principal,
                ledger=self.ledger,
                now=self.now(),
                proposed_cost_usd=most,
                tool=new["tool"],
            )
            with self._one_at_a_time:
                decision = self.policy(request)
                if not decision.allow:
                    money = decision.remaining_usd is not None
                    raise FuelRefused("no_credit" if money else "rate_limit")
                new.update(status="started", cost_usd=most)
                self.ledger.record(new)
        except FuelRefused:
            raise
        except Exception as e:  # noqa: BLE001 - nothing runs that is not written down
            _log_error("admitting a call", e)
            raise FuelRefused("busy") from None
        row.update(new)

    def _settled(self, ask, row, used, said, *, ran, ended) -> dict:
        """What the row says at the end. A call that ended without its usage being told
        counts what is known of it, and says that it may be more."""
        if not ran:
            return {"status": "error", "error": "cancelled", "cost_usd": 0.0}
        fields: dict = {"status": "done" if ended else "error"}
        if not ended and "error" not in row:
            fields["error"] = "cancelled"
        if used is None or not ended:
            fields["cost_is_lower_bound"] = True
            asked = len(ask.prompt) + len(ask.system or "")
            guess = Usage(asked // CHARS_PER_TOKEN + 1, said // CHARS_PER_TOKEN + 1)
            if used is not None:
                most_out = max(used.output_tokens, guess.output_tokens)
                used = replace(used, output_tokens=most_out)
            elif said or ended:
                used = guess
        try:
            cost = 0.0 if used is None else self._priced(ask.model, used)
        except Exception as e:  # noqa: BLE001 - keep the most it can cost
            _log_error("pricing", e)
            return {**fields, "cost_is_lower_bound": True}
        if used is not None:
            fields["input_tokens"] = used.input_tokens
            fields["output_tokens"] = used.output_tokens
        return {**fields, "cost_usd": cost}

    def _settle(self, row: dict, fields: dict) -> None:
        row.update(fields)
        try:
            self.ledger.record(row)
        except Exception as e:  # noqa: BLE001 - the first row stands, at the most
            _log_error(f"settling {row['id']}", e)


def mk_fuel_proxy(
    *,
    origins: Iterable[str],
    principal_of: PrincipalOf = signed_in_user,
    max_body: int = MAX_BODY,
    **metered,
):
    """The ``fuel/1`` endpoint that sells a model's answers: :func:`fuel_app` over a
    :class:`MeteredModel` (*metered*: its arguments)."""
    handler = MeteredModel(**metered)
    return fuel_app(
        handler, origins=origins, principal_of=principal_of, max_body=max_body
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
    "MeteredModel",
    "Price",
    "PrincipalOf",
    "Usage",
    "fuel_app",
    "mk_fuel_proxy",
    "most_tokens",
    "parse_ask",
    "prepaid_balance",
    "signed_in_user",
]
