"""What a route for web pages needs, whatever it says to them.

:func:`page_app` is an ASGI app without a framework: it knows the pages that may call by
their ``Origin``, asks who is signed in and in which groups, answers a browser's preflight,
and turns whatever goes wrong into an answer that quotes nobody. :func:`_stream` sends an
answer as server-sent events and stops it when the page has gone. What the events and the
errors look like is the route's own (:class:`AnswerWire`).
"""

from __future__ import annotations

import asyncio
import inspect
import json
import re
from dataclasses import dataclass, field
from typing import (
    Any,
    AsyncIterator,
    Awaitable,
    Callable,
    Iterable,
    Mapping,
    Optional,
    Protocol,
    Union,
)

from .ledger import safe_principal
from .selling import (
    _ENDS,
    Caller,
    Finish,
    FuelRefused,
    _closed_after,
    _given_up,
    _log_error,
    _no_longer_than,
)

#: The longest ``complete`` body read, in bytes.
MAX_BODY = 256 * 1024
#: How long a page may take to send its request, in seconds.
DFLT_BODY_S = 30.0
#: How long a page may take to receive one part of an answer, in seconds. One that reads
#: nothing for so long is gone.
PAGE_S = 120.0
#: The answer is handed over once so many of its pieces wait to be sent.
_PIECES_AHEAD = 32

#: Who the request is from, given its ASGI scope: ``None`` when nobody is signed in.
PrincipalOf = Callable[
    [Mapping[str, Any]], Union[Optional[str], Awaitable[Optional[str]]]
]
#: The groups that the request's account is in, given its ASGI scope.
GroupsOf = Callable[
    [Mapping[str, Any]],
    Union[Optional[Iterable[str]], Awaitable[Optional[Iterable[str]]]],
]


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


class AnswerWire(Protocol):
    """How an answer is written, as server-sent events (:func:`event`)."""

    def begin(self) -> bytes:
        """What comes before the first piece."""

    def piece(self, piece: Any) -> bytes:
        """One piece; nothing is sent for an empty one. It raises for what is no piece."""

    def end(self, finish: Finish) -> bytes:
        """The end of an answer that came to its end."""

    def error(self, refused: FuelRefused) -> bytes:
        """The end of one that did not."""


@dataclass
class Request:
    """One request of a page. *path* is the one under the app's own place."""

    scope: Mapping[str, Any]
    receive: Callable[[], Awaitable[Mapping[str, Any]]]
    send: Callable[[Mapping[str, Any]], Awaitable[None]]
    path: str
    headers: Mapping[str, str]
    origin: Optional[str]
    cors: list = field(default_factory=list)


Handler = Callable[[Request], Awaitable[None]]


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


def read_json(text: Union[str, bytes]) -> Any:
    """Its value; a :class:`ValueError` for what is no JSON, ``NaN`` too.

    >>> read_json(b'{"a": 1}')
    {'a': 1}
    """

    def refuse(name: str):
        raise ValueError(f"{name} is no JSON")

    try:
        return json.loads(text, parse_constant=refuse)
    except RecursionError:
        raise ValueError("it is nested too deep") from None


def event(data: Union[str, Mapping[str, Any]]) -> bytes:
    text = data if isinstance(data, str) else json.dumps(data, separators=(",", ":"))
    return f"data: {text}\n\n".encode()


class _Gone(Exception):
    """The page closed the request."""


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


async def _stream(pieces: AsyncIterator, request: Request, wire: AnswerWire) -> None:
    """Send *pieces* as the *wire*'s events. The first is awaited before the 200, so a call
    refused before it answered is a status; closing the request closes *pieces*.

    *pieces* run in one task from the first to the last, apart from the sending: a
    provider's own time limits and task groups hold over the whole answer, and a page that
    reads slowly, or not at all, keeps no provider waiting.
    """

    async def send(message) -> None:
        try:
            async with _no_longer_than(PAGE_S):
                await request.send(message)
        except asyncio.TimeoutError:
            raise _Gone from None

    waiting: asyncio.Queue = asyncio.Queue()
    started = False

    async def events(body: bytes) -> None:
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
            await send({**start, "headers": [*kinds, *request.cors]})
            body = wire.begin() + body
        await send({"type": "http.response.body", "body": body, "more_body": True})

    async def run() -> None:
        end: Any = FuelRefused("failed")  # an answer without its end is no answer
        try:
            async with _closed_after(pieces):
                async for piece in pieces:
                    if isinstance(piece, Finish):
                        end = piece
                        break
                    waiting.put_nowait(wire.piece(piece))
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
        while (await request.receive())["type"] != "http.disconnect":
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
                await events(wire.error(piece))
                break
            if isinstance(piece, Finish):
                await events(wire.end(piece))
                break
            if piece:
                await events(piece)
        await send({"type": "http.response.body", "body": b""})
    finally:
        watching.cancel()
        if not running.done():  # this request is given up
            _given_up.add(running)
            running.cancel()
        await asyncio.wait({running, watching})


class Desk:
    """Who may ask, and what they ask: the checks before anything is answered.

    *origins*, *principal_of*, *groups_of*, *max_body* and *body_s* are those of
    :func:`~enlace_metering.fuel.fuel_app`.
    """

    def __init__(
        self,
        *,
        origins: Iterable[str],
        principal_of: PrincipalOf = signed_in_user,
        groups_of: GroupsOf = signed_in_groups,
        max_body: int = MAX_BODY,
        body_s: float = DFLT_BODY_S,
    ):
        self.origins = _checked_origins(origins)
        self.principal_of, self.groups_of = principal_of, groups_of
        self.max_body, self.body_s = max_body, body_s

    async def caller(self, request: Request) -> Caller:
        """Who is signed in; nobody is a 401."""
        scope = request.scope
        try:
            principal = self.principal_of(scope)
            if inspect.isawaitable(principal):
                principal = await principal
            groups = self.groups_of(scope) if principal else ()
            if inspect.isawaitable(groups):
                groups = await groups
            if isinstance(groups, str):  # else each letter would be a group
                raise TypeError("groups_of gives a set of names, not one text")
            groups = frozenset(groups or ())
        except Exception as e:  # noqa: BLE001 - who it is cannot be told: nobody spends
            _log_error("telling who is calling", e)
            raise FuelRefused("busy") from None
        try:
            return Caller(safe_principal(principal or ""), request.origin, groups)
        except (ValueError, AttributeError):
            raise FuelRefused("no_source", status=401) from None

    async def asked(
        self, request: Request, parse: Callable[[bytes], Any]
    ) -> tuple[Caller, Any]:
        """Who asks to spend, and what: from a page that may, with a JSON body that
        *parse* can read (a :class:`ValueError` says it cannot)."""
        if request.origin not in self.origins:
            raise FuelRefused("no_source")
        kind = request.headers.get("content-type", "").split(";")[0].strip().lower()
        if kind != "application/json":
            raise FuelRefused("failed", status=415)
        caller = await self.caller(request)
        try:
            async with _no_longer_than(self.body_s):
                body = await _read_body(request.receive, self.max_body)
            return caller, parse(body)
        except asyncio.TimeoutError:
            raise FuelRefused("failed", status=408) from None
        except ValueError:
            raise FuelRefused("failed", status=400) from None


def page_app(
    *,
    origins: frozenset,
    routes: Callable[[str], Mapping[str, Handler]],
    error_body: Callable[[FuelRefused], dict],
    allow_headers: str = "content-type",
):
    """The ASGI app that answers pages of *origins*. *routes* gives the handlers of a path
    by their methods, none for a path that is not there; *error_body* is what a refusal
    says in JSON."""

    async def refuse(request: Request, refused: FuelRefused) -> None:
        body = error_body(refused)
        await _send_json(request.send, refused.status, body, request.cors)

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
        if origin in origins:
            cors.append((b"access-control-allow-origin", origin.encode()))
        path = _path_in_app(scope)
        request = Request(scope, receive, send, path, headers, origin, cors)
        handlers = routes(path)
        try:
            if scope["method"] == "OPTIONS" and handlers:
                if origin not in origins:
                    raise FuelRefused("no_source")
                cors += [
                    (b"access-control-allow-methods", b"GET, POST"),
                    (b"access-control-allow-headers", allow_headers.encode()),
                    (b"access-control-max-age", b"600"),
                ]
                await _send_json(send, 204, None, cors)
            elif scope["method"] in handlers:
                await handlers[scope["method"]](request)
            else:
                raise FuelRefused("no_source", status=404)
        except _Gone:
            pass
        except FuelRefused as e:
            await refuse(request, e)
        except Exception as e:  # noqa: BLE001 - its words may be a provider's
            _log_error("answering", e)
            if not begun:  # else nothing more can be said: the page sees no end
                await refuse(request, FuelRefused("busy"))

    return app
