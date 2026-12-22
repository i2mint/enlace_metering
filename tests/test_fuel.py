"""The ``fuel/1`` endpoint: who may call, what is counted, and what a page is told.

The app is driven as a server drives it, with a stand-in for the model, so a page that
closes the request in the middle of an answer can be played too.
"""

from __future__ import annotations

import asyncio
import json
import logging
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone

import pytest

from enlace_metering import UsageLedger, call_count_cap, credit_cap, per_principal
from enlace_metering.fuel import (
    Finish,
    FuelRefused,
    MeteredModel,
    Usage,
    fuel_app,
    mk_fuel_proxy,
    parse_ask,
    prepaid_balance,
)

PAGE = "https://apps.example.com"
ANN, BOB = "ann@example.com", "bob@example.com"
SECRET = "sk-live-123 said the provider"


def price(model: str, usage: Usage) -> float:
    """A cent for ten tokens in, a cent for a token out; the big model is ten times that."""
    cents = usage.input_tokens / 10 + usage.output_tokens
    return cents / 100 * (10 if model == "big" else 1)


async def answer(ask):
    """A model that says two words and what they took."""
    yield "Hello "
    yield "there"
    yield Usage(input_tokens=10, output_tokens=2)


class Reply:
    """What the app sent for one request."""

    def __init__(self, sent):
        self.status = sent[0]["status"]
        self.headers = {k.decode(): v.decode() for k, v in sent[0]["headers"]}
        self.body = b"".join(m.get("body", b"") for m in sent[1:]).decode()
        self.whole = not sent[-1].get("more_body")

    @property
    def json(self):
        return json.loads(self.body)

    @property
    def events(self):
        lines = [e.removeprefix("data: ") for e in self.body.split("\n\n") if e]
        return [e if e == "[DONE]" else json.loads(e) for e in lines]

    @property
    def text(self):
        return "".join(e.get("delta", "") for e in self.events[:-1])


async def ask_app(app, method, path, *, body=None, headers=(), user=ANN, close=None):
    """One request. *close*: an event at which the page closes it."""
    data = body if isinstance(body, bytes) else json.dumps(body or {}).encode()
    waiting = [{"type": "http.request", "body": data, "more_body": False}]
    sent, done = [], asyncio.Event()

    async def receive():
        if waiting:
            return waiting.pop(0)
        await (close or done).wait()
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    raw = [(k.encode(), v.encode()) for k, v in headers]
    state = {"user_id": user} if user else {}
    scope = {"type": "http", "method": method, "path": path, "headers": raw}
    scope.update(query_string=b"", root_path="")
    await app({**scope, "state": state}, receive, send)
    done.set()
    return Reply(sent) if sent else None


JSON = ("content-type", "application/json")


def complete(
    app,
    prompt="Hi",
    *,
    origin=PAGE,
    headers=(JSON,),
    user=ANN,
    close=None,
    path="/complete",
    **more,
):
    """The coroutine of one ``complete``."""
    body = {"wire": "fuel/1", "prompt": prompt, **more}
    headers = [*headers, *([("origin", origin)] if origin else [])]
    return ask_app(
        app, "POST", path, body=body, headers=headers, user=user, close=close
    )


def hello(app, *, origin=None, user=ANN):
    headers = [("origin", origin)] if origin else []
    return asyncio.run(ask_app(app, "GET", "/hello", headers=headers, user=user))


class Shop:
    """An endpoint that sells to Ann, who bought *granted* USD."""

    def __init__(self, granted=5.0, **options):
        self.store = {}
        self.ledger = UsageLedger(self.store)
        self.left = prepaid_balance(self.ledger, lambda who: {ANN: granted}.get(who, 0))
        options = {"balance": self.left, "call_model": answer, **options}
        self.app = mk_fuel_proxy(
            ledger=self.ledger,
            price=price,
            models=["small", "big"],
            origins=[PAGE],
            max_output_tokens=20,
            **options,
        )

    @property
    def rows(self):
        return list(self.store.values())

    def complete(self, *args, **kwargs):
        return asyncio.run(complete(self.app, *args, **kwargs))


# --- An answer, and what it costs


def test_an_answer_is_streamed_and_paid_at_what_it_took():
    shop = Shop(credits_per_usd=100)
    assert hello(shop.app).json == {
        "fuel": {
            "wire": "fuel/1",
            "label": "Credits",
            "unit": "credits",
            "balance": 500,
        }
    }
    r = shop.complete()
    assert (r.status, r.text, r.whole) == (200, "Hello there", True)
    assert r.headers["content-type"] == "text/event-stream"
    kinds = [e if e == "[DONE]" else e["type"] for e in r.events]
    assert kinds == [
        "start",
        "text-start",
        *["text-delta"] * 2,
        "text-end",
        "finish",
        "[DONE]",
    ]
    usage = {"inputTokens": 10, "outputTokens": 2}
    assert r.events[-2] == {
        "type": "finish",
        "finishReason": "stop",
        "messageMetadata": {"model": "small", "cost": 3.0, "usage": usage},
    }
    [row] = shop.rows
    assert row["status"] == "done" and row["cost_usd"] == pytest.approx(0.03)
    assert (row["principal"], row["origin"], row["model"]) == (ANN, PAGE, "small")
    assert "cost_is_lower_bound" not in row
    assert "Hi" not in json.dumps(row)  # no prompt in the ledger
    assert hello(shop.app).json["fuel"]["balance"] == pytest.approx(497)


def test_in_dollars_unless_credits_are_named():
    fuel = hello(Shop().app).json["fuel"]
    assert (fuel["unit"], fuel["balance"]) == ("usd", 5.0)


def test_the_call_is_written_at_the_most_it_can_cost_before_it_runs():
    seen = []

    async def looks(ask):
        seen.extend(dict(r) for r in shop.rows)
        yield "x"
        yield Usage(1, 1)

    shop = Shop(call_model=looks)
    shop.complete("é" * 100)
    [row] = seen
    assert row["status"] == "started"
    # 200 bytes and the framing in, 20 tokens out: more than any tokenizer would count
    assert row["cost_usd"] == row["proposed_cost_usd"] == pytest.approx(0.464)


def test_calls_side_by_side_cannot_spend_the_same_credit():
    running = 0

    async def slow(ask):
        nonlocal running
        running += 1
        await asyncio.sleep(0.05)
        yield "x"
        yield Usage(10, 1)

    shop = Shop(granted=0.6, call_model=slow)  # one call can cost 0.27

    async def at_once():
        return await asyncio.gather(*(complete(shop.app) for _ in range(6)))

    statuses = sorted(r.status for r in asyncio.run(at_once()))
    assert statuses == [200, 200, 402, 402, 402, 402] and running == 2
    assert shop.complete().status == 200  # settled: there is room again


def test_a_slow_ledger_does_not_let_calls_past_each_other():
    async def waits(ask):
        await asyncio.sleep(0.5)  # nobody has ended while the others ask
        yield Usage(10, 1)

    def slow(who):
        left = shop.left(who)
        time.sleep(0.02)
        return left

    shop = Shop(granted=0.6, balance=slow, call_model=waits)  # one can cost 0.27

    async def at_once():
        return await asyncio.gather(*(complete(shop.app) for _ in range(4)))

    statuses = sorted(r.status for r in asyncio.run(at_once()))
    assert statuses == [200, 200, 402, 402]


def test_the_credit_must_cover_the_call_and_a_used_up_one_says_so():
    shop = Shop(granted=0.25)
    r = shop.complete()
    assert (r.status, r.json["code"]) == (402, "no_credit") and shop.rows == []
    assert hello(shop.app).status == 200
    r = hello(shop.app, user=BOB)
    assert (r.status, r.json["code"]) == (402, "no_credit")


def test_a_policy_is_asked_too_and_a_count_is_no_matter_of_credit():
    shop = Shop(policy=call_count_cap(1))
    assert shop.complete().status == 200
    r = shop.complete()
    assert (r.status, r.json["code"]) == (429, "rate_limit")
    capped = Shop(balance=None, policy=credit_cap(0.28))
    assert [capped.complete().status, capped.complete().status] == [200, 402]
    assert "balance" not in hello(capped.app).json["fuel"]
    listed = Shop(balance=None, policy=per_principal({BOB: credit_cap(1)}))
    assert listed.complete().status == 429 and listed.rows == []


def test_the_page_s_model_is_a_wish_and_its_cap_can_only_lower_the_host_s():
    asked = []

    async def notes(ask):
        asked.append((ask.model, ask.max_output_tokens, ask.system))
        yield "x"
        yield Usage(10, 1)

    shop = Shop(granted=50, call_model=notes)
    shop.complete(model="big", maxOutputTokens=5, system="Be brief")
    shop.complete(model="gigantic", maxOutputTokens=10**9)
    assert asked == [("big", 5, "Be brief"), ("small", 20, None)]
    assert [r["cost_usd"] for r in shop.rows] == pytest.approx([0.2, 0.02])


# --- Calls that do not end well


def _raises(error, *before):
    async def model(ask):
        for piece in before:
            yield piece
        raise error

    return model


@pytest.mark.parametrize(
    "error, status, code",
    [
        (RuntimeError(SECRET), 502, "failed"),
        (FuelRefused("declined"), 422, "declined"),
        (FuelRefused("rate_limit"), 429, "rate_limit"),
        (FuelRefused(SECRET), 502, "failed"),
    ],
)
def test_a_provider_s_words_go_nowhere(caplog, error, status, code):
    caplog.set_level(logging.DEBUG)
    shop = Shop(call_model=_raises(error))
    r = shop.complete()
    assert (r.status, r.json["code"]) == (status, code)
    [row] = shop.rows
    assert (row["status"], row["cost_usd"]) == ("error", 0)
    assert row["cost_is_lower_bound"] is True
    for said in (r.body, json.dumps(row), caplog.text):
        assert SECRET not in said
    assert shop.left(ANN) == 5.0


def test_an_error_in_the_middle_ends_the_stream_and_pays_for_what_came():
    shop = Shop(call_model=_raises(RuntimeError(SECRET), Usage(100, 0), "a" * 40))
    r = shop.complete()
    assert r.status == 200 and r.whole
    assert r.events[-2]["type"] == "error" and r.events[-2]["code"] == "failed"
    assert SECRET not in r.body and "finish" not in r.body
    [row] = shop.rows
    assert row["cost_usd"] == pytest.approx(price("small", Usage(100, 11)))
    assert row["status"] == "error" and row["cost_is_lower_bound"] is True


def test_closing_the_request_stops_the_model_and_the_bill():
    stopped = []

    async def endless(ask):
        try:
            yield Usage(10, 0)
            for i in range(10**6):
                yield "word"
                if i == 3:
                    closed.set()
                await asyncio.sleep(0.001)
        finally:
            stopped.append(i)

    shop = Shop(call_model=endless)

    async def closing():
        global closed
        closed = asyncio.Event()
        return await complete(shop.app, close=closed)

    r = asyncio.run(asyncio.wait_for(closing(), 5))
    assert stopped and stopped[0] < 50 and "finish" not in r.body
    [row] = shop.rows
    assert (row["status"], row["error"]) == ("error", "cancelled")
    assert 0 < row["cost_usd"] < row["proposed_cost_usd"]


def test_closing_it_before_the_first_word_too():
    async def silent(ask):
        closed.set()
        await asyncio.sleep(60)
        yield "never"

    shop = Shop(call_model=silent)

    async def closing():
        global closed
        closed = asyncio.Event()
        return await complete(shop.app, close=closed)

    assert asyncio.run(asyncio.wait_for(closing(), 5)) is None
    [row] = shop.rows
    assert (row["error"], row["cost_usd"]) == ("cancelled", 0)


def test_a_server_that_stops_leaves_no_call_at_its_highest_price():
    async def silent(ask):
        running.set()
        await asyncio.sleep(60)
        yield "never"

    shop = Shop(call_model=silent)

    async def stopping():
        global running
        running = asyncio.Event()
        call = asyncio.ensure_future(complete(shop.app))
        await running.wait()
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call

    asyncio.run(asyncio.wait_for(stopping(), 5))
    [row] = shop.rows
    assert (row["status"], row["cost_usd"]) == ("error", 0)


class Slow(dict):
    """A store that takes its time over the first row, and says when it has begun."""

    def __init__(self):
        self.begun = threading.Event()

    def __setitem__(self, key, value):
        if not self.begun.is_set():
            self.begun.set()
            time.sleep(0.1)
        super().__setitem__(key, value)


def test_a_call_given_up_while_it_is_being_written_down_costs_nothing():
    store = Slow()
    app = mk_fuel_proxy(
        ledger=UsageLedger(store),
        price=price,
        balance=lambda who: 100.0,
        models=["small"],
        call_model=_never,
        origins=[PAGE],
    )

    async def giving_up():
        call = asyncio.ensure_future(complete(app))
        await asyncio.to_thread(store.begun.wait, 5)
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call

    asyncio.run(giving_up())
    [row] = store.values()
    assert (row["status"], row["error"], row["cost_usd"]) == ("error", "cancelled", 0)


def test_the_model_is_closed_before_the_call_is_settled():
    seen = []

    class Provider:
        """An iterator of one's own, which nothing closes unless it is told to."""

        def __aiter__(self):
            return self

        async def __anext__(self):
            closed.set()
            return "word"

        async def aclose(self):
            seen.append([row["status"] for row in shop.rows])

    shop = Shop(call_model=lambda ask: Provider())

    async def closing():
        global closed
        closed = asyncio.Event()
        await complete(shop.app, close=closed)

    asyncio.run(asyncio.wait_for(closing(), 5))
    assert seen == [["started"]] and shop.rows[0]["status"] == "error"


def test_nothing_is_left_running_after_an_answer():
    async def answered():
        await complete(Shop().app, close=asyncio.Event())  # a page that stays
        await asyncio.sleep(0)
        return asyncio.all_tasks() - {asyncio.current_task()}

    assert asyncio.run(answered()) == set()


def test_a_model_that_says_nothing_is_given_up():
    async def silent(ask):
        await asyncio.sleep(60)
        yield "never"

    r = Shop(call_model=silent, silence_s=0.05).complete()
    assert (r.status, r.json["code"]) == (503, "busy")


@pytest.mark.parametrize(
    "reason, said",
    [("length", "length"), ("content-filter", "content-filter"), ("odd", "error")],
)
def test_an_answer_cut_off_says_why(reason, said):
    async def cut(ask):
        yield "Hel"
        yield Usage(10, 20, finish_reason=reason)

    assert Shop(call_model=cut).complete().events[-2]["finishReason"] == said


def test_an_answer_whose_usage_is_never_told_is_not_free():
    async def mute(ask):
        yield "a" * 40

    shop = Shop(call_model=mute)
    r = shop.complete("b" * 40)
    assert r.events[-2]["finishReason"] == "stop"
    [row] = shop.rows
    assert row["cost_usd"] == pytest.approx(price("small", Usage(11, 11)))
    assert row["cost_is_lower_bound"] is True


# --- What cannot be told refuses the call


class Broken(dict):
    """A store that takes *writes* more rows."""

    def __init__(self, writes):
        self.writes = writes

    def __setitem__(self, key, value):
        self.writes -= 1
        if self.writes < 0:
            raise OSError("disk full")
        super().__setitem__(key, value)


def _never(ask):
    raise AssertionError("the model must not run")


@pytest.mark.parametrize(
    "options",
    [
        {"ledger": UsageLedger(Broken(0))},
        {"price": lambda model, usage: float("nan")},
        {"price": lambda model, usage: -1.0},
        {"price": lambda model, usage: None},
        {"balance": lambda who: float("nan")},
        {"balance": lambda who: 1 / 0},
        {"policy": lambda request: 1 / 0},
    ],
)
def test_nothing_runs_that_cannot_be_counted(options):
    given = {
        "ledger": UsageLedger({}),
        "price": price,
        "balance": lambda who: 100.0,
        "models": ["small"],
        "call_model": _never,
        **options,
    }
    r = asyncio.run(complete(mk_fuel_proxy(origins=[PAGE], **given)))
    assert (r.status, r.json["code"]) == (503, "busy")


def test_a_ledger_lost_in_the_middle_keeps_the_highest_price():
    ledger = UsageLedger(Broken(1))
    app = mk_fuel_proxy(
        ledger=ledger,
        price=price,
        balance=lambda who: 100.0,
        models=["small"],
        call_model=answer,
        origins=[PAGE],
    )
    r = asyncio.run(complete(app))
    assert r.text == "Hello there" and r.events[-2]["type"] == "finish"
    [row] = ledger.store.values()
    assert (row["status"], row["cost_usd"]) == ("started", row["proposed_cost_usd"])


def test_a_seller_without_any_limit_must_say_so():
    with pytest.raises(ValueError, match="nothing limits"):
        Shop(balance=None)


# --- Who may call


@pytest.mark.parametrize(
    "origin",
    [
        None,
        "null",
        "https://evil.example",
        "https://apps.example.com.evil.example",
        "http://apps.example.com",
        "https://apps.example.com:8443",
        "https://APPS.example.com",
    ],
)
def test_only_the_pages_listed_may_spend(origin):
    shop = Shop(call_model=_never)
    r = shop.complete(origin=origin)
    assert (r.status, r.json["code"]) == (403, "no_source")
    assert "access-control-allow-origin" not in r.headers
    assert shop.rows == []


def test_two_origins_are_none():
    shop, evil = Shop(call_model=_never), "https://evil.example"
    for first, last in ((PAGE, evil), (evil, PAGE)):
        headers = (JSON, ("origin", first))
        assert shop.complete(headers=headers, origin=last).status == 403


@pytest.mark.parametrize("kind", ["text/plain", "", "application/jsonp", "text/json"])
def test_only_a_json_body_is_read(kind):
    r = Shop(call_model=_never).complete(headers=[("content-type", kind)])
    assert (r.status, r.json["code"]) == (415, "failed")
    kind = "Application/JSON; charset=utf-8"
    assert Shop().complete(headers=[("content-type", kind)]).status == 200


@pytest.mark.parametrize("user", [None, "", "shared", "../bob", "a/b"])
def test_nobody_signed_in_spends_nothing(user):
    shop = Shop(call_model=_never)
    r = shop.complete(user=user)
    assert (r.status, r.json["code"]) == (401, "no_source")
    assert hello(shop.app, user=user).status == 401


def test_who_is_calling_is_the_host_s_to_say():
    async def from_header(scope):
        return dict(scope["headers"]).get(b"x-user", b"").decode()

    shop = Shop(principal_of=from_header)
    assert (
        shop.complete(user=None, headers=[JSON, ("x-user", "Ann@Example.com")]).status
        == 200
    )
    assert shop.rows[0]["principal"] == ANN
    assert shop.complete().status == 401
    broken = Shop(principal_of=lambda scope: 1 / 0, call_model=_never)
    assert broken.complete().status == 503


def test_one_person_s_credit_is_not_another_s():
    shop = Shop()
    assert shop.complete(user=BOB).status == 402
    shop.complete()
    assert {row["principal"] for row in shop.rows} == {ANN}


def test_a_page_on_another_origin_that_is_listed_can_read_the_answer():
    app = Shop().app
    r = hello(app, origin=PAGE)
    assert r.headers["access-control-allow-origin"] == PAGE
    assert "access-control-allow-credentials" not in r.headers
    r = hello(app, origin="https://evil.example")
    assert r.status == 403 and "access-control-allow-origin" not in r.headers
    for origin, status in ((PAGE, 204), ("https://evil.example", 403)):
        r = asyncio.run(
            ask_app(
                app, "OPTIONS", "/complete", headers=[("origin", origin)], user=None
            )
        )
        assert r.status == status
        assert ("access-control-allow-headers" in r.headers) == (status == 204)


@pytest.mark.parametrize(
    "origins, error",
    [
        ([], ValueError),
        (["*"], ValueError),
        (["null"], ValueError),
        (["https://apps.example.com/"], ValueError),
        (["https://apps.example.com/app"], ValueError),
        (["apps.example.com"], ValueError),
        (PAGE, TypeError),
    ],
)
def test_a_list_of_pages_that_would_not_work_is_refused_at_once(origins, error):
    with pytest.raises(error):
        fuel_app(object(), origins=origins)


# --- What is sent


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"[]",
        b"{",
        b"\xff",
        b"[" * 100_000,
        b'{"wire": "fuel/2", "prompt": "Hi"}',
        b'{"wire": "fuel/1"}',
        b'{"wire": "fuel/1", "prompt": "  "}',
        b'{"wire": "fuel/1", "prompt": ["Hi"]}',
        b'{"wire": "fuel/1", "prompt": "Hi", "system": 5}',
        b'{"wire": "fuel/1", "prompt": "Hi", "model": {}}',
        b'{"wire": "fuel/1", "prompt": "Hi", "maxOutputTokens": 0}',
        b'{"wire": "fuel/1", "prompt": "Hi", "maxOutputTokens": true}',
        b'{"wire": "fuel/1", "prompt": "Hi", "maxOutputTokens": 1.5}',
    ],
)
def test_a_body_that_is_not_the_wire_s_is_refused(body):
    with pytest.raises(ValueError):
        parse_ask(body)
    shop = Shop(call_model=_never)
    headers = [JSON, ("origin", PAGE)]
    r = asyncio.run(ask_app(shop.app, "POST", "/complete", body=body, headers=headers))
    assert (r.status, r.json["code"], shop.rows) == (400, "failed", [])


def test_a_body_too_long_is_not_read_to_its_end():
    shop = Shop(call_model=_never, max_body=1000)
    assert shop.complete("x" * 1000).status == 413


@pytest.mark.parametrize(
    "method, path",
    [("GET", "/"), ("GET", "/complete"), ("POST", "/hello"), ("GET", "/x/hello")],
)
def test_there_is_nothing_else(method, path):
    r = asyncio.run(ask_app(Shop().app, method, path, headers=[("origin", PAGE)]))
    assert (r.status, r.json["code"]) == (404, "no_source")


def test_a_handler_of_one_s_own_can_stand_behind_the_wire():
    class Echo:
        async def hello(self, caller):
            return {"label": caller.principal, "unit": "none"}

        async def complete(self, caller, ask):
            yield ask.prompt
            yield Finish("stop", {"model": "echo"})

    app = fuel_app(Echo(), origins=[PAGE])
    assert hello(app).json["fuel"] == {"wire": "fuel/1", "label": ANN, "unit": "none"}
    assert (
        asyncio.run(complete(app, 'a\n\ndata: "b"\u2028')).text
        == 'a\n\ndata: "b"\u2028'
    )


def test_a_handler_that_stops_without_an_end_gave_no_answer():
    class Half:
        async def complete(self, caller, ask):
            yield "Hel"

    r = asyncio.run(complete(fuel_app(Half(), origins=[PAGE])))
    assert r.events[-2]["code"] == "failed"


def test_mounted_in_a_host():
    from starlette.applications import Starlette
    from starlette.routing import Mount

    host = Starlette(routes=[Mount("/api/fuel", app=Shop().app)])
    for path, status in (
        ("/api/fuel/hello", 200),
        ("/api/fuel/api/fuel/hello", 404),
        ("/hello", 404),
    ):
        assert asyncio.run(ask_app(host, "GET", path)).status == status
    r = asyncio.run(complete(host, path="/api/fuel/complete"))
    assert (r.status, r.text) == (200, "Hello there")


def test_the_month_of_a_row_is_the_one_a_cap_looks_in():
    now = datetime.fromisoformat("2026-02-01T00:30:00+01:00")  # January still, in UTC
    shop = Shop(now=lambda: now)
    shop.complete()
    [key] = shop.store
    assert key.startswith(f"{ANN}/2026-01/")
    since = datetime(2026, 1, 31, tzinfo=timezone.utc)
    assert shop.ledger.spend_since(ANN, since) == pytest.approx(0.03)


def test_it_needs_no_package():
    code = (
        "import sys, enlace_metering as em; em.mk_fuel_proxy, em.MeteredModel;"
        "print([m for m in ('fastmcp', 'starlette', 'httpx') if m in sys.modules])"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert out.stdout.strip() == "[]", out.stderr


def test_the_seller_can_be_used_without_the_wire():
    seller = MeteredModel(
        ledger=UsageLedger({}),
        call_model=answer,
        price=price,
        models=["small"],
        balance=lambda who: 100.0,
    )
    from enlace_metering.fuel import Ask, Caller

    async def pieces():
        return [p async for p in seller.complete(Caller(ANN), Ask("Hi"))]

    *words, end = asyncio.run(pieces())
    assert words == ["Hello ", "there"] and end.metadata["cost"] == pytest.approx(0.03)
