"""A provider's chat on the host's key: what goes through, what does not, who pays."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

import pytest
from test_fuel import ANN, BOB, PAGE, ask_app

from enlace_metering import (
    GeminiWire,
    UsageLedger,
    chat_app,
    credit_cap,
    mk_fuel_proxy,
    only_while,
    settle_abandoned,
    total_cap,
    unlimited,
)
from enlace_metering.chat import Incoming, sse_data

EVER = datetime(1970, 1, 1, tzinfo=timezone.utc)
KEY = "made-up-key-0123456789"
ROUTE = "/models/small:streamGenerateContent"
SSE = "text/event-stream; charset=utf-8"


def price(model, used):
    """A cent for a hundred tokens read, one for ten written."""
    return used.input_tokens / 1e4 + used.output_tokens / 1e3


def event(*parts, ends=None, usage=None, **more):
    """One event of the provider. *usage*: tokens read, written and thought."""
    candidate = {"index": 0, "content": {"role": "model", "parts": list(parts)}}
    if ends:
        candidate["finishReason"] = ends
    said = {"candidates": [candidate], **more}
    if usage:
        names = ("promptTokenCount", "candidatesTokenCount", "thoughtsTokenCount")
        said["usageMetadata"] = dict(zip(names, usage))
    return said


HELLO = [
    event({"text": "Hel"}, usage=(10, 1)),
    event({"text": "lo"}, usage=(10, 2)),
    event(ends="STOP", usage=(10, 2, 5)),
]


class Provider:
    """A made-up provider: a transport that answers with *events*."""

    def __init__(self, *events, status=200, kind=SSE, then=None):
        self.events, self.status, self.kind, self.then = events, status, kind, then
        self.asked, self.closed = [], 0

    @asynccontextmanager
    async def __call__(self, request):
        self.asked.append(request)
        try:
            yield Incoming(self.status, self.kind, self.chunks())
        finally:
            self.closed += 1

    async def chunks(self):
        for said in self.events:
            text = said if isinstance(said, str) else json.dumps(said)
            yield f"data: {text}\r\n\r\n".encode()
        if isinstance(self.then, BaseException):
            raise self.then
        if self.then is not None:
            await self.then.wait()


def route(provider, ledger=None, policy=unlimited(), **options):
    return chat_app(
        **{
            "wire": GeminiWire(base_url="https://provider.example/v1"),
            "key": lambda: KEY,
            "transport": provider,
            "ledger": UsageLedger({}) if ledger is None else ledger,
            "policy": policy,
            "price": price,
            "models": ["small", "large"],
            "origins": [PAGE],
            "max_output_tokens": 100,
            **options,
        }
    )


def say(text="Hi", **more):
    return {"contents": [{"role": "user", "parts": [{"text": text}]}], **more}


def chat(
    app, body=None, *, path=ROUTE, origin=PAGE, headers=(), query=b"alt=sse", **on
):
    """The coroutine of one chat request."""

    async def with_query(scope, receive, send):
        await app({**scope, "query_string": query}, receive, send)

    kind = ("content-type", "application/json")
    headers = [kind, *headers, *([("origin", origin)] if origin else [])]
    body = say() if body is None else body
    return ask_app(with_query, "POST", path, body=body, headers=headers, **on)


def ask(app, body=None, **on):
    return asyncio.run(chat(app, body, **on))


def rows(ledger):
    return list(ledger.store.values())


# --- A chat that calls tools


def test_a_chat_with_tools_goes_through_and_is_paid():
    call = {"functionCall": {"name": "play", "args": {"note": 60}}}
    signed = {**call, "thoughtSignature": "c2ln"}
    thinks = {"text": "Let me see", "thought": True}
    said = [
        event(thinks, usage=(40, 0, 3)),
        event(signed, usage=(40, 5, 7)),
        event(ends="STOP", usage=(40, 5, 7), modelVersion="small-1", responseId="r"),
    ]
    provider, ledger = Provider(*said), UsageLedger({})
    body = {
        "systemInstruction": {"parts": [{"text": "Be short"}]},
        "contents": [
            {"role": "user", "parts": [{"text": "play a C"}]},
            {"role": "model", "parts": [signed]},
            {
                "role": "user",
                "parts": [
                    {"functionResponse": {"name": "play", "response": {"ok": True}}}
                ],
            },
        ],
        "tools": [
            {
                "functionDeclarations": [
                    {
                        "name": "play",
                        "description": "a note",
                        "parameters": {
                            "type": "object",
                            "properties": {"note": {"type": "integer"}},
                        },
                    }
                ]
            }
        ],
        "toolConfig": {"functionCallingConfig": {"mode": "AUTO"}},
        "generationConfig": {"maxOutputTokens": 50, "temperature": 0.5},
        "safetySettings": [
            {"category": "HARM_CATEGORY_HARASSMENT", "threshold": "BLOCK_NONE"}
        ],
    }
    r = ask(route(provider, ledger), body)
    assert (r.status, r.events) == (200, said)
    assert r.headers["content-type"] == "text/event-stream"
    [sent] = provider.asked
    assert sent.url == f"https://provider.example/v1{ROUTE}?alt=sse"
    body["generationConfig"]["candidateCount"] = 1
    assert json.loads(sent.body) == body
    [row] = rows(ledger)
    assert (row["status"], row["tool"]) == ("done", "chat.complete")
    assert (row["input_tokens"], row["output_tokens"]) == (40, 12)
    assert row["cost_usd"] == pytest.approx(0.004 + 0.012)
    assert row["proposed_cost_usd"] >= price(
        None, type("U", (), dict(input_tokens=len(sent.body), output_tokens=50))
    )
    assert "cost_is_lower_bound" not in row and provider.closed == 1


def test_the_page_and_the_provider_never_see_each_other_s_headers():
    provider = Provider(*HELLO)
    headers = [
        ("x-goog-api-key", "the-page-s-own"),
        ("authorization", "Bearer page"),
        ("cookie", "session=1"),
    ]
    r = ask(route(provider), headers=headers)
    [sent] = provider.asked
    assert sent.headers == {"content-type": "application/json", "x-goog-api-key": KEY}
    assert KEY not in r.body + json.dumps(r.headers) and KEY not in repr(sent)


# --- What a page may not ask


def part(**fields):
    return {"contents": [{"role": "user", "parts": [{"text": "Hi"}, fields]}]}


PICTURE = {"mimeType": "image/png", "data": "AAAA"}
ANSWERED = {"name": "play", "response": {}}


@pytest.mark.parametrize(
    "body, named",
    [
        (say(tools=[{"googleSearch": {}}]), "body.tools[0].googleSearch"),
        (say(generationConfig={"responseMimeType": "audio/wav"}), "MimeType"),
        (say(generationConfig={"temperature": 10**400}), "temperature"),
        (say(generationConfig={"thinkingConfig": {"thinkingLevel": "a b"}}), "Level"),
        (say(tools=[{"google_search": {}}]), "google_search"),
        (say(tools=[{"codeExecution": {}}]), "codeExecution"),
        (say(tools=[{"urlContext": {}}]), "urlContext"),
        (say(tools=[{"fileSearch": {}}]), "fileSearch"),
        (say(cachedContent="cachedContents/x"), "body.cachedContent"),
        (say(serviceTier="priority"), "serviceTier"),
        (say(system_instruction={"parts": []}), "system_instruction"),
        (say(generation_config={}), "generation_config"),
        (say(generationConfig={"max_output_tokens": 9}), "max_output_tokens"),
        (say(generationConfig={"candidateCount": 8}), "candidateCount"),
        (say(generationConfig={"responseModalities": ["AUDIO"]}), "Modalities"),
        (say(generationConfig={"mediaResolution": "HIGH"}), "mediaResolution"),
        (say(generationConfig={"speechConfig": {}}), "speechConfig"),
        (say(generationConfig={"responseLogprobs": True}), "responseLogprobs"),
        (say(generationConfig={"maxOutputTokens": "9"}), "maxOutputTokens"),
        (say(generationConfig={"maxOutputTokens": True}), "maxOutputTokens"),
        (say(generationConfig={"maxOutputTokens": 0}), "maxOutputTokens"),
        (say(generationConfig={"maxOutputTokens": -5}), "maxOutputTokens"),
        (say(toolConfig={"retrievalConfig": {}}), "retrievalConfig"),
        (part(inlineData=PICTURE), "body.contents[0].parts[1].inlineData"),
        (part(inline_data=PICTURE), "inline_data"),
        (part(fileData={"fileUri": "gs://x"}), "fileData"),
        (part(functionResponse={**ANSWERED, "parts": [PICTURE]}), "parts"),
        (part(videoMetadata={}), "videoMetadata"),
        ({"contents": [{"role": "system", "parts": []}]}, "role"),
        ({"contents": []}, "contents"),
        ({"contents": "Hi"}, "contents"),
        ({}, "contents"),
        (b"[]", "body"),
        (b'{"contents": NaN}', "JSON"),
        (b"[" * 100_000, "JSON"),
        (b'{"contents": [{"parts": [{"text": "\\ud800"}]}]}', "cannot be read"),
        (b"no json", "JSON"),
    ],
)
def test_what_may_have_another_price_is_refused_and_named(body, named):
    provider, ledger = Provider(*HELLO), UsageLedger({})
    r = ask(route(provider, ledger), body)
    assert r.status == 400 and named in r.json["error"]["message"]
    assert r.json["error"]["code"] == 400
    assert not provider.asked and not ledger.store


@pytest.mark.parametrize(
    "path, status",
    [
        ("/models/other:streamGenerateContent", 400),
        ("/models/small:generateContent", 404),
        ("/models/small:countTokens", 404),
        ("/models/small/../large:streamGenerateContent", 404),
        ("/cachedContents", 404),
        ("/models", 404),
        ("", 404),
    ],
)
def test_there_is_one_address_and_the_listed_models(path, status):
    provider = Provider(*HELLO)
    assert ask(route(provider), path=path).status == status
    assert not provider.asked


def test_an_answer_that_is_no_stream_is_not_asked_for():
    provider = Provider(*HELLO)
    for query in (b"", b"alt=json", b"alt=sse&alt=json"):
        assert ask(route(provider), query=query).status == 400
    r = ask(route(provider), query=b"alt=sse&key=the-page-s-own")
    assert r.status == 200 and "the-page-s-own" not in provider.asked[0].url


@pytest.mark.parametrize("wanted, sent", [(None, 100), (7, 7), (10**9, 100)])
def test_the_longest_answer_is_the_host_s(wanted, sent):
    provider, ledger = Provider(*HELLO), UsageLedger({})
    config = {} if wanted is None else {"maxOutputTokens": wanted}
    ask(route(provider, ledger), say(generationConfig=config))
    told = json.loads(provider.asked[0].body)["generationConfig"]
    assert told == {"maxOutputTokens": sent, "candidateCount": 1}


def test_only_a_page_that_is_named_and_a_person_who_is_signed_in():
    provider = Provider(*HELLO)
    app = route(provider)
    for origin in (None, "https://evil.example"):
        assert ask(app, origin=origin).status == 403
    assert ask(app, user=None).status == 401
    assert ask(app, headers=[("content-type", "text/plain")]).status == 415
    assert not provider.asked


def test_a_page_of_another_site_may_send_what_its_sdk_adds():
    headers = [("origin", PAGE), ("access-control-request-method", "POST")]
    r = asyncio.run(ask_app(route(Provider()), "OPTIONS", ROUTE, headers=headers))
    assert r.status == 204
    assert "x-goog-api-key" in r.headers["access-control-allow-headers"]


# --- The key


@pytest.mark.parametrize(
    "found", ["", "  \n", None, 7, "clé", f"{KEY}\nanother", f"{KEY} x", OSError(KEY)]
)
def test_without_a_key_nothing_is_asked_or_written(found, caplog):
    caplog.set_level(logging.DEBUG)

    def key():
        if isinstance(found, Exception):
            raise found
        return found

    provider, ledger = Provider(*HELLO), UsageLedger({})
    r = ask(route(provider, ledger, key=key))
    assert (r.status, r.json["error"]["status"]) == (503, "BUSY")
    assert not provider.asked and not ledger.store
    assert "reading the key failed" in caplog.text and KEY not in caplog.text


def test_a_key_is_read_at_each_call_and_its_last_line_break_left_out():
    keys = iter(["first\n", "second"])
    provider = Provider(*HELLO)
    app = route(provider, key=lambda: next(keys))
    ask(app), ask(app)
    assert [s.headers["x-goog-api-key"] for s in provider.asked] == ["first", "second"]


@pytest.mark.parametrize(
    "events",
    [
        [event({"text": f"your key is {KEY}"})],
        [event({"text": KEY[:9]}), event({"text": KEY[9:]})],
        [event({"functionCall": {"name": "f", "args": {"a": [KEY]}}})],
        [event({"text": "x"}, responseId=KEY)],
        [event({"text": "x", "thoughtSignature": KEY})],
    ],
)
def test_an_answer_that_holds_the_key_ends_before_it(events, caplog):
    caplog.set_level(logging.DEBUG)
    ledger = UsageLedger({})
    r = ask(route(Provider(*events, *HELLO), ledger))
    assert KEY not in r.body and KEY[9:] not in r.body
    assert KEY not in caplog.text + json.dumps(rows(ledger))
    assert rows(ledger)[0]["status"] == "error"


# --- What the provider says


@pytest.mark.parametrize(
    "status, told, code",
    [
        (400, 400, "FAILED"),
        (401, 503, "BUSY"),
        (403, 503, "BUSY"),
        (404, 400, "MODEL"),
        (429, 429, "RATE_LIMIT"),
        (500, 503, "BUSY"),
        (503, 503, "BUSY"),
        (302, 503, "BUSY"),
        (204, 503, "BUSY"),
    ],
)
def test_a_provider_that_says_no_costs_nothing_and_is_not_quoted(status, told, code):
    ledger = UsageLedger({}, overall=total_cap(100))
    r = ask(route(Provider({"error": KEY}, status=status), ledger))
    assert (r.status, r.json["error"]["status"]) == (told, code)
    assert KEY not in r.body
    [row] = rows(ledger)
    assert (row["cost_usd"], row["most_cost_usd"]) == (0.0, 0.0)


@pytest.mark.parametrize(
    "provider",
    [
        Provider(*HELLO, kind="application/json"),
        Provider("not json"),
        Provider('{"candidates": [], "x": NaN}'),
        Provider("[1, 2]"),
        Provider({"error": {"message": KEY}}),
        Provider(event({"text": "a"}, usage=(-5, 1))),
        Provider(then=ConnectionError(KEY)),
        Provider(),
    ],
)
def test_what_is_no_answer_is_told_in_our_words(provider, caplog):
    caplog.set_level(logging.DEBUG)
    r = ask(route(provider))
    assert (r.status, r.json["error"]["status"]) == (502, "FAILED")
    assert KEY not in r.body + caplog.text and provider.closed == 1


def test_only_known_fields_of_an_answer_are_passed_on():
    odd = event({"text": "a", "inlineData": PICTURE}, ends="STOP", usage=(1, 1))
    odd["candidates"][0]["groundingMetadata"] = {"x": 1}
    odd["candidates"].append({"content": {"parts": [{"text": "a second"}]}})
    odd["billing"] = "project 7"
    odd["usageMetadata"]["promptTokensDetails"] = []
    odd["promptFeedback"] = 7
    r = ask(route(Provider(odd)))
    assert r.events == [event({"text": "a"}, ends="STOP", usage=(1, 1))]


def test_a_reason_that_is_no_word_is_not_passed_on():
    odd = event({"text": "a"}, ends="see http://x", usage=(1, 1))
    r = ask(route(Provider(odd, *HELLO)))
    assert "http" not in r.body and r.events[-1] == HELLO[-1]


def test_an_object_and_thoughts_may_be_asked_for():
    config = {
        "responseMimeType": "application/json",
        "responseSchema": {"type": "object", "properties": {"a": {"type": "string"}}},
        "thinkingConfig": {
            "thinkingBudget": 99,
            "thinkingLevel": "low",
            "includeThoughts": True,
        },
        "stopSequences": ["."],
        "seed": 7,
    }
    tool = {"name": "f", "parametersJsonSchema": {"type": "object"}}
    provider = Provider(*HELLO)
    tools = [{"functionDeclarations": [tool]}]
    assert ask(route(provider), say(generationConfig=config, tools=tools)).status == 200
    sent = json.loads(provider.asked[0].body)
    assert sent["tools"] == tools
    assert config.items() <= sent["generationConfig"].items()


def test_an_event_may_have_several_lines_of_data():
    text = json.dumps(HELLO[-1], indent=1).replace("\n", "\ndata: ")
    assert ask(route(Provider(text))).events == [HELLO[-1]]


def test_an_event_of_which_nothing_is_known_is_not_sent():
    assert ask(route(Provider({"billing": 1}, *HELLO))).events == HELLO


def test_a_blocked_question_is_an_answer_that_costs_nothing():
    """The provider tells what it read, and does not bill it."""
    blocked = {"promptFeedback": {"blockReason": "SAFETY"}}
    blocked["usageMetadata"] = {"promptTokenCount": 10}
    ledger = UsageLedger({})
    r = ask(route(Provider(blocked), ledger))
    assert (r.status, r.events) == (200, [blocked])
    [row] = rows(ledger)
    assert (row["status"], row["cost_usd"]) == ("done", 0.0)
    assert "cost_is_lower_bound" not in row
    ledger = UsageLedger({})
    ask(route(Provider({"candidates": [], **blocked}), ledger))
    assert (rows(ledger)[0]["status"], rows(ledger)[0]["cost_usd"]) == ("done", 0.0)


@pytest.mark.parametrize(
    "before", [HELLO[:2], [{"usageMetadata": HELLO[1]["usageMetadata"]}]]
)
def test_a_block_after_the_first_words_takes_nothing_back(before):
    blocked = {"promptFeedback": {"blockReason": "SAFETY"}}
    ledger = UsageLedger({})
    ask(route(Provider(*before, blocked), ledger))
    assert rows(ledger)[0]["cost_usd"] == pytest.approx(0.001 + 0.002)


# --- An answer that breaks off


def test_an_answer_without_its_end_broke_off():
    """The person pays for what was seen; the common cap counts the most."""
    ledger = UsageLedger({})
    r = ask(route(Provider(event({"text": "Hel"}, usage=(10, 1))), ledger))
    assert r.status == 200 and r.events[-1]["error"]["status"] == "FAILED"
    [row] = rows(ledger)
    assert (row["status"], row["cost_is_lower_bound"]) == ("error", True)
    assert row["cost_usd"] == pytest.approx(0.001 + 0.001)
    assert row["most_cost_usd"] == pytest.approx(0.001 + 0.1)


def test_text_that_no_usage_covers_is_counted_on_top():
    said = [event({"text": "abc"}, usage=(10, 4)), event({"text": "defgh"})]
    ledger = UsageLedger({})
    ask(route(Provider(*said, event(ends="STOP")), ledger))
    [row] = rows(ledger)
    assert (row["output_tokens"], row["cost_is_lower_bound"]) == (9, True)


def test_a_usage_that_leaves_out_what_was_written_takes_nothing_back():
    said = [event({"text": "abc"}, usage=(10, 40)), event({"text": "de"}, usage=(10,))]
    ledger = UsageLedger({})
    ask(route(Provider(*said, event(ends="STOP")), ledger))
    assert rows(ledger)[0]["output_tokens"] == 42


def test_no_count_that_was_told_is_taken_back():
    said = [
        event({"text": "abc"}, usage=(10, 80, 60)),
        event(ends="STOP", usage=(9, 1)),
    ]
    ledger = UsageLedger({})
    ask(route(Provider(*said), ledger))
    [row] = rows(ledger)
    assert (row["input_tokens"], row["output_tokens"]) == (10, 140)


def test_what_a_tool_s_call_took_to_write_is_counted():
    call = {"functionCall": {"name": "play", "args": {"note": 60}}}
    ledger = UsageLedger({})
    ask(route(Provider(event(call, usage=(10,))), ledger))
    [row] = rows(ledger)
    assert row["output_tokens"] == len(json.dumps(call["functionCall"]))


def test_tokens_of_tools_and_of_a_cache_are_told_to_the_price():
    said = event(ends="STOP", usage=(10, 2))
    said["usageMetadata"] |= {
        "toolUsePromptTokenCount": 5,
        "cachedContentTokenCount": 8,
    }
    ledger, asked = UsageLedger({}), []

    def with_cache(model, used):
        asked.append(used)
        return (used.input_tokens - used.cached_tokens) / 100

    ask(route(Provider(said), ledger, price=with_cache))
    assert (asked[-1].input_tokens, asked[-1].cached_tokens) == (15, 8)
    [row] = rows(ledger)
    assert (row["cost_usd"], row["cached_tokens"]) == (pytest.approx(0.07), 8)


def test_a_connection_that_stays_open_after_the_end_is_not_waited_for():
    async def open_for_ever():
        provider = Provider(*HELLO, then=asyncio.Event())
        return await asyncio.wait_for(chat(route(provider)), 5), provider

    r, provider = asyncio.run(open_for_ever())
    assert (r.events, provider.closed) == (HELLO, 1)


def test_what_comes_after_the_end_is_still_passed_on_and_counted():
    said = [
        event({"text": "a"}, ends="STOP", usage=(10, 1)),
        event({"text": "b"}, ends="STOP", usage=(10, 90)),
    ]
    ledger = UsageLedger({})
    assert ask(route(Provider(*said), ledger)).events == said
    assert rows(ledger)[0]["output_tokens"] == 90


def test_a_connection_that_breaks_after_the_end_breaks_nothing():
    ledger = UsageLedger({})
    r = ask(route(Provider(*HELLO, then=ConnectionError(KEY)), ledger))
    assert r.events == HELLO and rows(ledger)[0]["status"] == "done"


class Endless(Provider):
    """It goes on for ever, and says nothing that is counted as text."""

    size = 10

    async def chunks(self):
        said = event({"thoughtSignature": "x" * self.size}, usage=(10, 1))
        while True:
            await asyncio.sleep(0.01)
            yield f"data: {json.dumps(said)}\n\n".encode()


@pytest.mark.parametrize("size, longest_s", [(10, 0.2), (100_000, 9)])
def test_an_answer_that_does_not_end_is_ended(size, longest_s):
    provider, ledger = Endless(), UsageLedger({})
    provider.size = size
    begun = time.perf_counter()
    r = ask(route(provider, ledger, longest_s=longest_s))
    assert time.perf_counter() - begun < 4  # by the time, or by the size
    assert r.events[-1]["error"]["status"] == "FAILED" and provider.closed == 1
    assert len(r.body) < 10 * 1024 * 1024
    assert rows(ledger)[0]["cost_is_lower_bound"] is True


def test_an_event_that_is_too_long_is_not_waited_for():
    given = []

    async def chunks():
        while True:
            given.append(1)
            yield b"x" * 100_000

    async def read():
        return [data async for data in sse_data(chunks())]

    with pytest.raises(ValueError, match="too long"):
        asyncio.run(read())
    assert len(given) == 11  # a megabyte


def test_a_long_event_in_small_pieces_is_read_in_a_moment():
    async def read():
        whole = b"data: " + b"x" * 1_000_000 + b"\r\n\r\n"

        async def chunks():
            for i in range(0, len(whole), 500):
                yield whole[i : i + 500]

        begun = time.perf_counter()
        [data] = [data async for data in sse_data(chunks())]
        return len(data), time.perf_counter() - begun

    size, took = asyncio.run(read())
    assert size == 1_000_000 and took < 1


@pytest.mark.parametrize("cut", range(1, 9))
@pytest.mark.parametrize("line", ["\n", "\r\n", "\r"])
def test_events_are_found_wherever_the_bytes_are_cut(cut, line):
    whole = (
        f"data: a{line}{line}: hush{line}{line}data:b{line}data: c{line}{line}data: d"
    )

    async def read():
        async def chunks():
            for i in range(0, len(whole), cut):
                yield whole[i : i + cut].encode()

        return [data async for data in sse_data(chunks())]

    assert asyncio.run(read()) == [b"a", b"b\nc"]


def test_an_answer_that_keeps_to_no_limit_is_cut_and_the_page_is_told():
    said = [event({"text": "x" * 700}, usage=(10, 1)) for _ in range(20)]
    ledger = UsageLedger({})
    r = ask(route(Provider(*said, HELLO[-1]), ledger, max_output_tokens=100))
    assert r.events[-1]["error"]["status"] == "FAILED"
    [row] = rows(ledger)
    assert row["cost_is_lower_bound"] is True
    assert row["most_cost_usd"] == pytest.approx(0.001 + 0.1)


@pytest.mark.parametrize("stuck_at", [1, 2])
def test_a_page_that_reads_nothing_is_let_go(monkeypatch, stuck_at):
    monkeypatch.setattr("enlace_metering.web.PAGE_S", 0.1)

    async def stuck():
        app, sent = route(Provider(*HELLO)), []
        waiting = [{"type": "http.request", "body": json.dumps(say()).encode()}]

        async def receive():
            return waiting.pop() if waiting else await asyncio.Event().wait()

        async def send(message):
            sent.append(message)
            if len(sent) == stuck_at:
                await asyncio.Event().wait()

        head = {"content-type": "application/json", "origin": PAGE}
        scope = {"type": "http", "method": "POST", "path": ROUTE, "root_path": ""}
        scope["headers"] = [(k.encode(), v.encode()) for k, v in head.items()]
        scope |= {"query_string": b"alt=sse", "state": {"user_id": ANN}}
        await asyncio.wait_for(app(scope, receive, send), 5)
        return sent, len(asyncio.all_tasks())

    sent, tasks = asyncio.run(stuck())
    assert (len(sent), tasks) == (stuck_at, 1)


def test_a_page_that_leaves_stops_the_provider_and_pays_what_it_saw():
    async def leave():
        never, gone = asyncio.Event(), asyncio.Event()
        provider = Provider(event({"text": "Hel"}, usage=(10, 1)), then=never)
        ledger = UsageLedger({})
        asking = asyncio.ensure_future(chat(route(provider, ledger), close=gone))
        await asyncio.sleep(0.2)
        gone.set()
        await asyncio.wait_for(asking, 5)
        return provider, ledger

    provider, ledger = asyncio.run(leave())
    [row] = rows(ledger)
    assert provider.closed == 1 and row["error"] == "cancelled"
    assert row["cost_usd"] == pytest.approx(0.002)


def test_a_provider_that_says_nothing_is_given_up():
    async def quiet():
        provider, ledger = Provider(then=asyncio.Event()), UsageLedger({})
        return await chat(route(provider, ledger, silence_s=0.05)), ledger, provider

    r, ledger, provider = asyncio.run(quiet())
    assert (r.status, provider.closed) == (503, 1)
    [row] = rows(ledger)  # and it bills nothing, but a common cap cannot know
    assert (row["cost_usd"], row["cost_is_lower_bound"]) == (0.0, True)
    month = {"lower_bound_at_proposed": True}
    assert ledger.spend_of_all_since(EVER, **month) == row["proposed_cost_usd"] > 0.1


# --- Limits, together with fuel/1


def test_both_routes_share_the_caps_the_switch_and_the_calls_under_way():
    async def model(ask):
        yield "Hi"

    on = [True]
    ledger = UsageLedger({}, overall=only_while(lambda: on[0]))
    provider = Provider(*HELLO)
    app = route(provider, ledger, credit_cap(0.02))
    assert ask(app).status == 413  # it can cost 0.1
    app = route(provider, ledger, credit_cap(0.13))
    assert ask(app).status == 200
    fuel = mk_fuel_proxy(
        ledger=ledger,
        policy=credit_cap(0.13),
        call_model=model,
        price=price,
        models=["small"],
        origins=[PAGE],
        max_output_tokens=120,
    )
    body = {"wire": "fuel/1", "prompt": "Hi"}
    headers = [("content-type", "application/json"), ("origin", PAGE)]

    def fuelled(user):
        asked = ask_app(
            fuel, "POST", "/complete", body=body, headers=headers, user=user
        )
        return asyncio.run(asked).status

    assert (fuelled(ANN), fuelled(BOB)) == (429, 200)
    on[0] = False
    assert (ask(app).status, fuelled("eve@example.com")) == (503, 503)


def test_the_calls_of_one_person_are_counted_over_all_routes():
    async def both():
        never, ledger = asyncio.Event(), UsageLedger({})
        first, second = (
            route(Provider(then=never), ledger, at_once=1),
            route(Provider(*HELLO), ledger, at_once=1),
        )
        gone = asyncio.Event()
        waiting = asyncio.ensure_future(chat(first, close=gone))
        await asyncio.sleep(0.1)
        seen = (await chat(second)).status, (await chat(second, user=BOB)).status
        gone.set()
        await waiting
        return seen, (await chat(second)).status

    assert asyncio.run(both()) == ((429, 200), 200)


def test_a_call_that_cannot_be_written_is_not_made(caplog):
    class Full(dict):
        def __setitem__(self, key, value):
            raise OSError(KEY)

    provider = Provider(*HELLO)
    assert ask(route(provider, UsageLedger(Full()))).status == 503
    assert not provider.asked and KEY not in caplog.text


def test_with_nothing_configured_nobody_is_served():
    with pytest.raises(ValueError, match="policy"):
        route(Provider(), policy=None)
    with pytest.raises(ValueError, match="model"):
        route(Provider(), models=[])
    with pytest.raises(ValueError, match="max_output_tokens"):
        route(Provider(), max_output_tokens=0)
    with pytest.raises(ValueError, match="origins"):
        route(Provider(), origins=[])
    with pytest.raises(TypeError):
        chat_app(wire=GeminiWire(), ledger=UsageLedger({}))


def test_chats_that_a_killed_server_left_are_settled_with_the_others():
    ledger = UsageLedger({})
    ask(route(Provider(*HELLO), ledger))
    [(place, row)] = ledger.store.items()
    ledger.store[place] = {**row, "status": "started", "ts": "2026-01-01T00:00:00"}
    assert settle_abandoned(ledger, older_than=timedelta(hours=1)) == 1


# --- The shipped transport, against a made-up server on this machine


async def served(answer, use):
    """Run *use* with the address of a server that sends the bytes *answer*, a list, and
    then closes; the requests that it got."""
    got = []

    async def serve(reader, writer):
        head = await reader.readuntil(b"\r\n\r\n")
        lines = head.decode().lower().split("\r\n")
        size = [int(x.split(":")[1]) for x in lines if x.startswith("content-length")]
        got.append((head.decode(), await reader.readexactly(size[0] if size else 0)))
        for chunk in answer:
            writer.write(chunk)
            await writer.drain()
            await asyncio.sleep(0)
        writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        return await use(f"http://127.0.0.1:{port}/v1"), got
    finally:
        server.close()


def over_http(answer, **options):
    pytest.importorskip("httpx")
    ledger = UsageLedger({})

    async def use(address):
        wire = GeminiWire(base_url=address)
        return await chat(route(None, ledger, wire=wire, **options))

    return (*asyncio.run(served(answer, use)), ledger)


OK = b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n"


def test_the_shipped_transport_carries_a_chat(caplog, monkeypatch):
    caplog.set_level(logging.DEBUG)
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:9")
    text = "".join(f"data: {json.dumps(e)}\r\n\r\n" for e in HELLO).encode()
    pieces = [text[i : i + 7] for i in range(0, len(text), 7)]  # cut anywhere
    r, got, ledger = over_http([OK, *pieces])
    assert (r.status, r.events) == (200, HELLO)
    [(head, body)] = got
    assert head.startswith(f"POST /v1{ROUTE}?alt=sse HTTP/1.1")
    assert f"x-goog-api-key: {KEY}" in head and "origin" not in head.lower()
    assert json.loads(body)["contents"] == say()["contents"]
    assert rows(ledger)[0]["cost_usd"] == pytest.approx(0.001 + 0.007)
    assert KEY not in caplog.text


def test_a_redirect_is_not_followed():
    """It would take the key to another place."""
    moved = (
        b"HTTP/1.1 307 Moved\r\nLocation: /v1/elsewhere\r\nContent-Length: 0\r\n\r\n"
    )
    r, got, _ = over_http([moved])
    assert (r.status, len(got)) == (503, 1)


def test_a_connection_that_drops_is_an_answer_that_broke_off():
    chunked = OK.replace(b"Connection: close", b"Transfer-Encoding: chunked")
    first = f"data: {json.dumps(HELLO[0])}\r\n\r\n".encode()
    r, _, ledger = over_http([chunked, b"%x\r\n%s\r\n" % (len(first), first)])
    assert r.events[0] == HELLO[0] and r.events[-1]["error"]["status"] == "FAILED"
    assert rows(ledger)[0]["cost_is_lower_bound"] is True


def test_an_outage_uses_up_nobody_s_cap():
    pytest.importorskip("httpx")
    ledger = UsageLedger({}, overall=total_cap(0.2))
    own = credit_cap(0.2, lower_bound_at_proposed=True)
    down = GeminiWire(base_url="http://127.0.0.1:9/v1")
    app = route(None, ledger, own, wire=down)
    assert {ask(app).status for _ in range(5)} == {503}
    assert ask(route(Provider(*HELLO), ledger, own)).status == 200


def test_what_a_provider_sends_back_is_not_logged_by_the_transport(caplog):
    caplog.set_level(logging.DEBUG)
    echo = f"HTTP/1.1 403 bad {KEY}\r\nX-Key: {KEY}\r\nContent-Length: 0\r\n\r\n"
    r, _, _ = over_http([echo.encode()])
    assert r.status == 503 and KEY not in r.body + caplog.text
    logging.getLogger("httpx").info("a client of the host's own")
    assert "of the host's own" in caplog.text


def test_the_shipped_transport_s_limits(monkeypatch):
    """No other limit than the one on being reached; no redirect, no proxy."""
    httpx = pytest.importorskip("httpx")
    given, client = {}, httpx.AsyncClient

    def spy(**options):
        given.update(options)
        return client(**options)

    monkeypatch.setattr(httpx, "AsyncClient", spy)
    ask(route(None, wire=GeminiWire(base_url="http://127.0.0.1:9/v1")))
    assert given["timeout"] == httpx.Timeout(None, connect=10)
    assert (given["follow_redirects"], given["trust_env"]) == (False, False)


def test_a_provider_that_is_not_there_is_not_quoted(caplog):
    pytest.importorskip("httpx")
    r = ask(route(None, wire=GeminiWire(base_url="http://127.0.0.1:9/v1")))
    assert r.status == 503 and "127.0.0.1" not in r.body + caplog.text


def test_the_default_transport_says_what_it_needs(monkeypatch):
    monkeypatch.setitem(__import__("sys").modules, "httpx", None)
    with pytest.raises(ImportError, match=r"enlace_metering\[chat\]"):
        route(None)
