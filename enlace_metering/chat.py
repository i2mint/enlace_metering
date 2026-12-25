"""A provider's own streaming chat, passed through to a page on the host's key.

``fuel/1`` (:mod:`~enlace_metering.fuel`) carries one prompt and a text. A chat that calls
tools needs its history, its tools and the provider's own events, so this route speaks the
provider's wire: a page keeps the SDK it has and changes its base URL::

    ledger = UsageLedger(store, overall=total_cap(50))
    app = chat_app(
        wire=GeminiWire(),
        key=lambda: os.environ["AI_KEY"],      # read at each call, never sent to a page
        ledger=ledger,
        policy=per_group({"staff": credit_cap(20, lower_bound_at_proposed=True)}),
        price=my_price,                        # (model, Usage) -> USD
        models=["m-1"],                        # and no other
        origins=["https://apps.example.com"],
    )
    platform.mount("/api/ai/google", app)

It is no open proxy. A :class:`ChatWire` says which one address is answered, refuses every
field of a request it does not know, writes the body anew, and passes on only the fields
of an answer that it knows. No header of the page reaches the provider and none of the
provider's reaches the page. An error is told in the wire's own shape, in our words.

A call is let in, counted and settled as in ``fuel/1`` (:mod:`~enlace_metering.selling`).
An answer that stops before the provider says that it has ended is one that broke off.
"""

from __future__ import annotations

import json
import re
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import (
    Any,
    AsyncContextManager,
    AsyncIterable,
    AsyncIterator,
    Callable,
    Iterable,
    Mapping,
    Optional,
    Protocol,
    Sequence,
)

from .ledger import UsageLedger
from .policy import GatePolicy
from .selling import (
    DFLT_AT_ONCE,
    DFLT_SILENCE_S,
    FRAMING_TOKENS,
    Finish,
    FuelRefused,
    Price,
    Said,
    Sale,
    Till,
    _log_error,
    _to_its_end,
    most_tokens,
)
from .web import (
    DFLT_BODY_S,
    MAX_BODY,
    Desk,
    GroupsOf,
    PrincipalOf,
    Request,
    _stream,
    event,
    page_app,
    signed_in_groups,
    signed_in_user,
)

#: What a call is in the ledger.
CHAT_TOOL = "chat.complete"
#: The longest answer, in tokens, when the host names no other. What a model thinks before
#: it speaks is part of it.
DFLT_MAX_OUTPUT_TOKENS = 4096
#: The longest event of a provider's stream that is read, in bytes.
MAX_EVENT = 4 * 1024 * 1024
#: How long a provider may take to be reached, in seconds.
CONNECT_S = 10.0


@dataclass(frozen=True)
class ChatAsk:
    """What a page asks: a listed *model*, and a *body* that the wire wrote itself."""

    model: str
    body: str
    max_output_tokens: int


@dataclass(frozen=True)
class Outgoing:
    """One request to the provider. Its headers hold the key: they are not shown."""

    url: str
    headers: Mapping[str, str] = field(repr=False)
    body: bytes = field(repr=False)


@dataclass(frozen=True)
class Incoming:
    """The provider's answer: its *status*, its content type, and its bytes as they come."""

    status: int
    kind: str
    chunks: AsyncIterable[bytes]


#: Sends a request and gives the answer while the ``async with`` lasts. It follows no
#: redirect, which would carry the key elsewhere, and does not try again by itself.
Transport = Callable[[Outgoing], AsyncContextManager[Incoming]]


@dataclass(frozen=True)
class Piece:
    """One event of the answer: the *data* passed on, what it *said* for the bill, and
    whether the provider says that the answer has *ended*."""

    data: Mapping[str, Any]
    said: Said
    ended: bool = False


class ChatWire(Protocol):
    """One provider's streaming chat. It knows no key, no money and no connection."""

    #: The headers that a page's SDK adds, for a page of another site.
    allow_headers: str

    def serves(self, path: str) -> bool:
        """Whether *path* is the one that is answered."""

    def asked(
        self,
        path: str,
        query: bytes,
        body: bytes,
        *,
        models: Sequence[str],
        max_output_tokens: int,
    ) -> ChatAsk:
        """What the page asks. Refuse whatever is not known to be safe to pay for."""

    def request(self, ask: ChatAsk, key: str) -> Outgoing:
        """The request to the provider, with the host's *key*."""

    def read(self, data: Any) -> Piece:
        """One event of the answer; it raises for one that says the answer broke."""

    def refusal(self, status: int) -> FuelRefused:
        """What the page is told when the provider answers with *status*, not 200."""

    def error(self, refused: FuelRefused) -> dict:
        """A refusal, in the shape that the page's SDK reads."""


@asynccontextmanager
async def httpx_transport(request: Outgoing) -> AsyncIterator[Incoming]:
    """The default :data:`Transport`. It reads no proxy or password from the host's
    environment, and has no limit of its own on silence: the route has one."""
    import httpx

    async with httpx.AsyncClient(
        follow_redirects=False,
        trust_env=False,
        timeout=httpx.Timeout(None, connect=CONNECT_S),
    ) as client:
        async with client.stream(
            "POST", request.url, headers=dict(request.headers), content=request.body
        ) as answer:
            kind = answer.headers.get("content-type", "")
            yield Incoming(answer.status_code, kind, answer.aiter_bytes())


def _needs_httpx() -> None:
    try:
        import httpx  # noqa: F401
    except ImportError:
        raise ImportError(
            "chat_app reaches the provider with httpx: pip install "
            "'enlace_metering[chat]', or give a transport of your own"
        ) from None


def _no_constant(name: str):
    raise ValueError(f"{name} is no JSON")


async def _events(chunks: AsyncIterable[bytes]) -> AsyncIterator[Any]:
    """The JSON of each server-sent event. What comes after the last blank line is no
    whole event, and is left."""
    rest = b""
    async for chunk in chunks:
        *whole, rest = re.split(rb"\r\n\r\n|\n\n|\r\r", rest + chunk)
        if len(rest) > MAX_EVENT:
            raise ValueError("an event is too long")
        for block in whole:
            lines = re.split(rb"\r\n|\n|\r", block)
            data = [line[5:] for line in lines if line.startswith(b"data:")]
            if data:
                yield json.loads(b"\n".join(data), parse_constant=_no_constant)


class _ChatEvents:
    """An answer as the provider's wire writes it: its events, and no last mark."""

    def __init__(self, wire: ChatWire):
        self.wire = wire

    def begin(self) -> bytes:
        return b""

    def piece(self, piece: Piece) -> bytes:
        return event(piece.data)

    def end(self, finish: Finish) -> bytes:
        return b""

    def error(self, refused: FuelRefused) -> bytes:
        return event(self.wire.error(refused))


def chat_app(
    *,
    wire: ChatWire,
    key: Callable[[], str],
    ledger: UsageLedger,
    policy: GatePolicy,
    price: Price,
    models: Sequence[str],
    origins: Iterable[str],
    transport: Optional[Transport] = None,
    balance: Optional[Callable[[str], float]] = None,
    max_output_tokens: int = DFLT_MAX_OUTPUT_TOKENS,
    count_tokens: Callable[[str], int] = most_tokens,
    silence_s: float = DFLT_SILENCE_S,
    at_once: int = DFLT_AT_ONCE,
    principal_of: PrincipalOf = signed_in_user,
    groups_of: GroupsOf = signed_in_groups,
    max_body: int = MAX_BODY,
    body_s: float = DFLT_BODY_S,
    now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
):
    """The ASGI app that answers a chat on *wire*, for the pages of *origins*.

    Args:
        wire: the provider's wire (:class:`~enlace_metering.gemini.GeminiWire`).
        key: gives the host's key, at each call. Without one the call is ``busy``.
        models: the models that a page may name. Any other is refused, since the page
            would show an answer of another model than it asked for.
        transport: reaches the provider (default: :func:`httpx_transport`, which needs
            ``enlace_metering[chat]``).
        count_tokens: the most tokens of a text; it is given the whole body.

    The others are those of :class:`~enlace_metering.fuel.MeteredModel` and
    :func:`~enlace_metering.fuel.fuel_app`. A *policy* is asked for here:
    :func:`~enlace_metering.policy.unlimited` to only record.
    """
    if isinstance(models, str) or not models:
        raise ValueError("models must list at least one model")
    if max_output_tokens < 1:
        raise ValueError("max_output_tokens must be 1 or more")
    if policy is None:
        raise ValueError("a chat needs a policy: unlimited() to only record")
    if transport is None:
        _needs_httpx()
        transport = httpx_transport
    models = tuple(models)
    till = Till(
        ledger=ledger,
        price=price,
        policy=policy,
        balance=balance,
        silence_s=silence_s,
        at_once=at_once,
        count_tokens=count_tokens,
        now=now,
    )
    desk = Desk(
        origins=origins,
        principal_of=principal_of,
        groups_of=groups_of,
        max_body=max_body,
        body_s=body_s,
    )

    async def the_key() -> str:
        try:
            found = (await _to_its_end(key)).strip()
            found.encode("ascii")
        except Exception as e:  # noqa: BLE001 - its words may hold the key
            _log_error("reading the key", e)
            raise FuelRefused("busy") from None
        if not found:
            _log_error("reading the key", LookupError())
            raise FuelRefused("busy")
        return found

    async def pieces(ask: ChatAsk, secret: str) -> AsyncIterator[Piece]:
        ended, before = False, ""
        async with transport(wire.request(ask, secret)) as answer:
            if answer.status != 200:
                raise wire.refusal(answer.status)
            if not answer.kind.lower().startswith("text/event-stream"):
                raise ConnectionError("the provider did not answer with a stream")
            async for data in _events(answer.chunks):
                piece = wire.read(data)
                heard = before + piece.said.text
                if secret in heard or secret in json.dumps(piece.data):
                    raise ConnectionError("the provider's answer cannot be passed on")
                before = heard[-len(secret) :]
                ended = ended or piece.ended
                yield piece
        if not ended:
            raise ConnectionError("the provider's stream broke off")

    async def answer(request: Request) -> None:
        def parse(body: bytes) -> ChatAsk:
            query = request.scope.get("query_string", b"")
            limits = dict(models=models, max_output_tokens=max_output_tokens)
            return wire.asked(request.path, query, body, **limits)

        caller, ask = await desk.asked(request, parse)
        secret = await the_key()
        sale = Sale(
            tool=CHAT_TOOL,
            model=ask.model,
            max_output_tokens=ask.max_output_tokens,
            read=lambda: count_tokens(ask.body) + FRAMING_TOKENS,
            pieces=lambda: pieces(ask, secret),
            said=lambda piece: piece.said,
            passed=lambda piece: bool(piece.data),
        )
        await _stream(till.sell(caller, sale), request, _ChatEvents(wire))

    return page_app(
        origins=desk.origins,
        routes=lambda path: {"POST": answer} if wire.serves(path) else {},
        error_body=wire.error,
        allow_headers=wire.allow_headers,
    )


__all__ = [
    "CHAT_TOOL",
    "ChatAsk",
    "ChatWire",
    "Incoming",
    "Outgoing",
    "Piece",
    "Transport",
    "chat_app",
    "httpx_transport",
]
