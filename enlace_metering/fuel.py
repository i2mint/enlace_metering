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

import json
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import (
    Any,
    AsyncIterator,
    Callable,
    Collection,
    Iterable,
    Mapping,
    Optional,
    Protocol,
    Sequence,
    Union,
)

from .ledger import ABANDONED, UsageLedger, _entry_ts, writing
from .policy import GatePolicy
from .selling import (  # noqa: F401 - some are only offered here, as they always were
    _THREADS,
    DFLT_AT_ONCE,
    DFLT_SILENCE_S,
    FRAMING_TOKENS,
    MOST_CHARS_PER_TOKEN,
    REFUSALS,
    Caller,
    Finish,
    FuelRefused,
    Price,
    Said,
    Sale,
    Till,
    Usage,
    _log_error,
    _no_longer_than,
    most_tokens,
)
from .web import (
    DFLT_BODY_S,
    MAX_BODY,
    Desk,
    GroupsOf,
    PrincipalOf,
    Request,
    _send_json,
    _stream,
    event,
    page_app,
    signed_in_groups,
    signed_in_user,
)

#: The wire version spoken here.
FUEL_WIRE = "fuel/1"
#: The longest answer asked of a model, in tokens, when the host names no other.
DFLT_MAX_OUTPUT_TOKENS = 1024
#: What a call is in the ledger.
FUEL_TOOL = "fuel.complete"


@dataclass(frozen=True)
class Ask:
    """One ``complete`` request, its fields checked. *model* is only a wish."""

    prompt: str
    system: Optional[str] = None
    model: Optional[str] = None
    max_output_tokens: Optional[int] = None


class FuelHandler(Protocol):
    """What :func:`fuel_app` needs behind it. Both refuse with :class:`FuelRefused`."""

    async def hello(self, caller: Caller) -> Mapping[str, Any]:
        """The ``fuel`` object without its ``wire``: ``label``, ``unit``, ``balance``…"""
        ...

    def complete(self, caller: Caller, ask: Ask) -> AsyncIterator[Union[str, Finish]]:
        """The pieces of the answer, then a :class:`Finish`. Closed early on a cancel."""
        ...


#: Runs a model: pieces of text, and :class:`Usage` whenever it is known.
CallModel = Callable[[Ask], AsyncIterator[Union[str, Usage]]]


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


class _FuelWire:
    """An answer as ``fuel/1`` writes it."""

    def begin(self) -> bytes:
        return event({"type": "start"}) + event({"type": "text-start", "id": "t"})

    def piece(self, piece: Any) -> bytes:
        if not isinstance(piece, str):
            raise TypeError("a piece of an answer is a text")
        said = {"type": "text-delta", "id": "t", "delta": piece}
        return event(said) if piece else b""

    def end(self, finish: Finish) -> bytes:
        end: dict = {"type": "finish", "finishReason": finish.reason}
        if finish.metadata:
            end["messageMetadata"] = dict(finish.metadata)
        return event({"type": "text-end", "id": "t"}) + event(end) + event("[DONE]")

    def error(self, refused: FuelRefused) -> bytes:
        words = {"errorText": refused.sentence, "code": refused.code}
        return event({"type": "error", **words}) + event("[DONE]")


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
    it cannot, the call is refused. A body longer than *max_body* bytes, or not there
    after *body_s* seconds, is refused. Whatever goes wrong inside is answered with a code of the wire, and only the
    kind of the error is logged.
    """
    desk = Desk(
        origins=origins,
        principal_of=principal_of,
        groups_of=groups_of,
        max_body=max_body,
        body_s=body_s,
    )

    async def hello(request: Request) -> None:
        # A page's GET to its own site carries no Origin; another site's cannot read it.
        if request.origin is not None and request.origin not in desk.origins:
            raise FuelRefused("no_source")
        fuel = await handler.hello(await desk.caller(request))
        body = {"fuel": {"wire": FUEL_WIRE, **fuel}}
        await _send_json(request.send, 200, body, request.cors)

    async def complete(request: Request) -> None:
        caller, ask = await desk.asked(request, parse_ask)
        await _stream(handler.complete(caller, ask), request, _FuelWire())

    routes = {"/hello": {"GET": hello}, "/complete": {"POST": complete}}
    return page_app(
        origins=desk.origins,
        routes=lambda path: routes.get(path, {}),
        error_body=lambda refused: {"error": refused.sentence, "code": refused.code},
    )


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


def settle_abandoned(
    ledger: UsageLedger,
    *,
    older_than: timedelta,
    tools: Collection[str] = ("fuel.complete", "chat.complete"),
    now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
) -> int:
    """Settle at nothing the calls that a process left at their highest price when it was
    killed, and say how many.

    Nobody knows what they used, and the person did not end them. (A cap over everybody,
    :func:`~enlace_metering.policy.total_cap`, goes on counting them.) *older_than*: longer
    than any call can last, or one that still runs is settled too. *tools*: whose calls,
    by the ``tool`` of their rows, by default the fuel endpoint's and the
    chat's (:func:`~enlace_metering.chat.chat_app`); name your MCP tools too when :func:`prepaid_balance`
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
        self.till = Till(
            ledger=ledger,
            price=price,
            policy=policy,
            balance=balance,
            silence_s=silence_s,
            at_once=at_once,
            count_tokens=count_tokens,
            now=now,
        )
        self.call_model, self.count_tokens = call_model, count_tokens
        self.models, self.label = tuple(models), label
        self.max_output_tokens = max_output_tokens
        self.unit = "usd" if credits_per_usd is None else "credits"
        self._per_usd = credits_per_usd or 1

    async def hello(self, caller: Caller) -> Mapping[str, Any]:
        await self.till.check_open(caller)
        fuel = {"label": self.label, "unit": self.unit}
        if self.till.balance is None:
            return fuel
        left = await self.till.left(caller)
        if left <= 0:
            raise FuelRefused("no_credit")
        return {**fuel, "balance": self._sold(left)}

    def complete(self, caller: Caller, ask: Ask) -> AsyncIterator[Union[str, Finish]]:
        most = min(
            ask.max_output_tokens or self.max_output_tokens, self.max_output_tokens
        )
        model = ask.model if ask.model in self.models else self.models[0]
        ask = replace(ask, model=model, max_output_tokens=most)
        sale = Sale(
            tool=FUEL_TOOL,
            model=model,
            max_output_tokens=most,
            read=lambda: self._read_by(ask),
            pieces=lambda: self.call_model(ask),
            said=_said,
            passed=lambda piece: not isinstance(piece, Usage),
            end=self._finish,
        )
        return self.till.sell(caller, sale)

    def _finish(self, finish: Finish) -> Finish:
        """The same end, its cost in the unit that it is sold in."""
        metadata = {**finish.metadata, "cost": self._sold(finish.metadata["cost"])}
        return replace(finish, metadata=metadata)

    def _sold(self, usd: float) -> float:
        """*usd* in the unit it is sold in."""
        return round(usd * self._per_usd, 6)

    def _read_by(self, ask: Ask) -> int:
        """The most tokens that the model reads."""
        read = self.count_tokens(ask.prompt) + self.count_tokens(ask.system or "")
        return read + FRAMING_TOKENS


def _said(piece: Union[str, Usage]) -> Said:
    if isinstance(piece, Usage):
        return Said(usage=piece)
    if isinstance(piece, str):
        return Said(piece)
    raise TypeError("a model yields texts and Usage")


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
