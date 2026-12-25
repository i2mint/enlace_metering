"""Google's ``streamGenerateContent``, as far as a page may use it on somebody else's key.

:class:`GeminiWire` is a :class:`~enlace_metering.chat.ChatWire`: it reads what a page
asks, reads what the provider answers, and says what was used. It knows nothing of keys,
money or connections.

**What a page may send is an allow list, at every level** (:data:`REQUEST`). Whatever is
not on it refuses the call, since it may have another price than a token of text: pictures
and files (also inside a tool's answer), search and code tools, a cache, a service tier,
other modalities. The body that goes on is written anew from what was read, so the page's
own spelling of anything never reaches the provider.

What comes back is written anew too, from the fields of :data:`ANSWER`; the rest of an
event is dropped.
"""

from __future__ import annotations

import json
import re
from typing import Any, AsyncIterator, Callable, Mapping, Optional, Sequence
from urllib.parse import parse_qs

from .chat import ChatAsk, Incoming, Outgoing, Piece, sse_data
from .selling import FuelRefused, Said, Usage, _no_longer_than
from .web import event, read_json

#: How long more is waited for once the end and its usage were told, in seconds: the
#: connection may stay open.
LINGER_S = 1.0
#: The route has its own limits, on silence and on the whole answer.
FOR_EVER = 24 * 3600.0

_PATH = re.compile(r"/models/([^/:]+):streamGenerateContent")

#: ``(value, where it stands, strict) -> value``. Strict, what is not allowed refuses the
#: request and says where it stands; else it is left out.
Shape = Callable[[Any, str, bool], Any]


class _LeftOut(Exception):
    """A value of an answer that is not passed on."""


def _refused(sentence: str) -> FuelRefused:
    """A 400 that says what is wrong with the page's own request."""
    return FuelRefused("failed", status=400, sentence=sentence)


def _wrong(where: str, strict: bool) -> Exception:
    return _refused(f"{where} is not allowed here.") if strict else _LeftOut()


def _of_kind(kind: Callable[[Any], bool]) -> Shape:
    def shape(value, where, strict):
        if not kind(value):
            raise _wrong(where, strict)
        return value

    return shape


def _is_number(value) -> bool:
    real = isinstance(value, (int, float)) and not isinstance(value, bool)
    return real and abs(value) < 1e12  # nor is NaN


_text = _of_kind(lambda v: isinstance(v, str))
_word = _of_kind(lambda v: isinstance(v, str) and re.fullmatch(r"[A-Z0-9_]{1,64}", v))
_level = _of_kind(lambda v: isinstance(v, str) and re.fullmatch(r"[A-Za-z_]{1,32}", v))
_yes_no = _of_kind(lambda v: isinstance(v, bool))
_number = _of_kind(_is_number)
_whole = _of_kind(lambda v: type(v) is int)
#: Free JSON: the arguments and answers of the page's own tools, and their schemas.
_json = _of_kind(lambda v: True)


def _one_of(*allowed: str) -> Shape:
    return _of_kind(lambda v: isinstance(v, str) and v in allowed)


def _list_of(each: Shape) -> Shape:
    def shape(value, where, strict):
        if not isinstance(value, list):
            raise _wrong(where, strict)
        kept = []
        for n, item in enumerate(value):
            try:
                kept.append(each(item, f"{where}[{n}]", strict))
            except _LeftOut:
                pass
        return kept

    return shape


def _object(**fields: Shape) -> Shape:
    def shape(value, where, strict):
        if not isinstance(value, dict):
            raise _wrong(where, strict)
        kept = {}
        for name, item in value.items():
            if item is None:  # as good as not there
                continue
            if name not in fields:
                if strict:
                    raise _wrong(f"{where}.{str(name)[:40]}", strict)
                continue
            try:
                kept[name] = fields[name](item, f"{where}.{name}", strict)
            except _LeftOut:
                pass
        return kept

    return shape


_CALL = _object(id=_text, name=_text, args=_json)
#: What a page may send.
REQUEST = _object(
    contents=_list_of(
        _object(
            role=_one_of("user", "model", "function"),
            parts=_list_of(
                _object(
                    text=_text,
                    thought=_yes_no,
                    thoughtSignature=_text,
                    functionCall=_CALL,
                    functionResponse=_object(id=_text, name=_text, response=_json),
                )
            ),
        )
    ),
    systemInstruction=_object(role=_text, parts=_list_of(_object(text=_text))),
    tools=_list_of(
        _object(
            functionDeclarations=_list_of(
                _object(
                    name=_text,
                    description=_text,
                    parameters=_json,
                    parametersJsonSchema=_json,
                )
            )
        )
    ),
    toolConfig=_object(
        functionCallingConfig=_object(
            mode=_one_of("AUTO", "ANY", "NONE", "VALIDATED"),
            allowedFunctionNames=_list_of(_text),
        )
    ),
    generationConfig=_object(
        maxOutputTokens=_whole,
        temperature=_number,
        topK=_number,
        topP=_number,
        frequencyPenalty=_number,
        presencePenalty=_number,
        seed=_whole,
        stopSequences=_list_of(_text),
        responseMimeType=_one_of("text/plain", "application/json"),
        responseSchema=_json,
        thinkingConfig=_object(
            thinkingBudget=_whole, thinkingLevel=_level, includeThoughts=_yes_no
        ),
    ),
    safetySettings=_list_of(_object(category=_word, threshold=_word)),
)
#: What of an event is passed on.
ANSWER = _object(
    candidates=_list_of(
        _object(
            index=_whole,
            finishReason=_word,
            content=_object(
                role=_one_of("model", "user"),
                parts=_list_of(
                    _object(
                        text=_text,
                        thought=_yes_no,
                        thoughtSignature=_text,
                        functionCall=_CALL,
                    )
                ),
            ),
        )
    ),
    promptFeedback=_object(blockReason=_word),
    usageMetadata=_object(
        promptTokenCount=_whole,
        cachedContentTokenCount=_whole,
        candidatesTokenCount=_whole,
        thoughtsTokenCount=_whole,
        toolUsePromptTokenCount=_whole,
        totalTokenCount=_whole,
    ),
    modelVersion=_text,
    responseId=_text,
)


class GeminiWire:
    """``POST /models/{model}:streamGenerateContent?alt=sse``, and nothing else of it.

    A page keeps the SDK it has, with this route as its base URL, and any text as its key.
    *base_url* is where the provider is.
    """

    #: The headers that Google's own clients add, for a page of another site.
    allow_headers = "content-type, x-goog-api-key, x-goog-api-client, user-agent"
    #: As Google bills: https://ai.google.dev/gemini-api/docs/billing (December 2026).
    free_until_first = True

    def __init__(
        self,
        *,
        base_url: str = "https://generativelanguage.googleapis.com/v1beta",
    ):
        self.base_url = base_url.rstrip("/")

    def serves(self, path: str) -> bool:
        return _PATH.fullmatch(path) is not None

    def asked(
        self,
        path: str,
        query: bytes,
        body: bytes,
        *,
        models: Sequence[str],
        max_output_tokens: int,
    ) -> ChatAsk:
        """What the page asks, with a body of our own writing."""
        model = _PATH.fullmatch(path)[1]
        if parse_qs(query.decode("latin-1")).get("alt") != ["sse"]:
            raise _refused("Only alt=sse is answered here.")
        if model not in models:
            raise FuelRefused("model")
        try:
            data = read_json(body)
        except ValueError:
            raise _refused("The body must be JSON.") from None
        data = REQUEST(data, "body", True)
        if not data.get("contents"):
            raise _refused("body.contents must say something.")
        config = dict(data.get("generationConfig") or {})
        wanted = config.get("maxOutputTokens", max_output_tokens)
        if wanted < 1:
            raise _refused("maxOutputTokens must be above 0.")
        config["maxOutputTokens"] = min(wanted, max_output_tokens)
        config["candidateCount"] = 1
        data["generationConfig"] = config
        try:
            text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
            text.encode()
        except (ValueError, RecursionError):  # half a character, or nested too deep
            raise _refused("The body cannot be read.") from None
        return ChatAsk(model, text, config["maxOutputTokens"])

    def request(self, ask: ChatAsk, key: str) -> Outgoing:
        url = f"{self.base_url}/models/{ask.model}:streamGenerateContent?alt=sse"
        headers = {"content-type": "application/json", "x-goog-api-key": key}
        return Outgoing(url, headers, ask.body.encode())

    async def read(self, answer: Incoming) -> AsyncIterator[Piece]:
        """The events of the answer, and what they tell of the usage.

        Google says the usage of the whole answer so far in most events, and has no last
        mark: an answer has ended when an event says why, or that the prompt is blocked.
        What was told once is not taken back by an event that leaves it out.
        """
        if not answer.kind.lower().startswith("text/event-stream"):
            raise ConnectionError("the provider did not answer with a stream")
        ended, begun, told, over = False, False, {}, False
        events = sse_data(answer.chunks)
        while True:
            try:
                async with _no_longer_than(LINGER_S if over else FOR_EVER):
                    data = await anext(events, None)
            except Exception:  # noqa: BLE001 - all was said: how it closes says nothing
                if over:
                    return
                raise
            if data is None:
                break
            said = read_json(data)
            if not isinstance(said, dict) or said.get("error"):
                raise ConnectionError("the provider's stream broke")
            kept = ANSWER(said, "event", False)
            candidates = kept.pop("candidates", [])[:1]  # one was asked for, and counts
            if candidates:
                kept["candidates"] = candidates
            frame = event(kept) if kept else b""
            now = kept.get("usageMetadata") or {}
            if any(count < 0 for count in now.values()):
                raise ValueError("a usage counts tokens in whole numbers")
            blocked = (kept.get("promptFeedback") or {}).get("blockReason")
            if (
                blocked and not candidates and not begun
            ):  # told what it read, not billed
                yield Piece(frame, Said(usage=Usage()))
                return
            told = {
                name: max(n, told.get(name, 0)) for name, n in {**told, **now}.items()
            }
            first = candidates[0] if candidates else {}
            parts = (first.get("content") or {}).get("parts") or []
            text = "".join(map(_written, parts)) if candidates else None
            covers = "candidatesTokenCount" in now
            yield Piece(frame, Said(text, _usage(told), covers=covers))
            begun = begun or bool(candidates or told)
            ended = ended or bool(first.get("finishReason") or blocked)
            over = over or (ended and bool(now))
        if not ended:
            raise ConnectionError("the provider's stream broke off")

    def refusal(self, status: int) -> FuelRefused:
        """What the page is told of the provider's no.

        Google bills no call that it answers with an error, nor one whose prompt it
        blocks (https://ai.google.dev/gemini-api/docs/billing, seen in December 2026).
        For other unusual ends it may bill less than the usage it tells, never more."""
        if status == 429:
            return FuelRefused("rate_limit", no_work=True)
        if status == 404:
            return FuelRefused("model", no_work=True)
        if status in (400, 413):
            return FuelRefused("failed", status=400, no_work=True)
        return FuelRefused("busy", no_work=True)  # also when it does not take the key

    def error(self, refused: FuelRefused) -> dict:
        """In the shape that Google's clients read."""
        said = {"message": refused.sentence, "status": refused.code.upper()}
        return {"error": {"code": refused.status, **said}}

    def broken(self, refused: FuelRefused) -> bytes:
        return event(self.error(refused))


def _usage(told: Mapping[str, int]) -> Optional[Usage]:
    """What was told so far; ``None`` before it says what it read."""
    if "promptTokenCount" not in told:
        return None
    read = told["promptTokenCount"] + told.get("toolUsePromptTokenCount", 0)
    wrote = told.get("candidatesTokenCount", 0) + told.get("thoughtsTokenCount", 0)
    cached = min(told.get("cachedContentTokenCount", 0), read)
    return Usage(read, wrote, cached_tokens=cached)


def _written(part: Mapping[str, Any]) -> str:
    """The text that a part took the model to write."""
    call = part.get("functionCall")
    called = json.dumps(call, ensure_ascii=False) if call else ""
    return part.get("text", "") + called


__all__ = ["ANSWER", "REQUEST", "GeminiWire"]
