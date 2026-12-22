"""The ``fuel/1`` endpoint: who may call, what is counted, and what a page is told.

The app is driven as a server drives it, with a stand-in for the model, so a page that
closes the request in the middle of an answer can be played too.
"""

from __future__ import annotations

import asyncio
import errno
import gc
import json
import logging
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest

from enlace_metering import (
    UsageLedger,
    call_count_cap,
    credit_cap,
    per_call_cap,
    per_page,
    per_principal,
)
from enlace_metering.fuel import (
    _THREADS,
    Ask,
    Caller,
    Finish,
    FuelRefused,
    MeteredModel,
    Usage,
    _no_longer_than,
    fuel_app,
    mk_fuel_proxy,
    parse_ask,
    prepaid_balance,
    settle_abandoned,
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

    def seller(self, **options):
        """The same shop without the wire."""
        options = {"balance": self.left, "call_model": answer, **options}
        return MeteredModel(
            ledger=self.ledger,
            price=price,
            models=["small"],
            max_output_tokens=20,
            **options,
        )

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

    shop = Shop(granted=0.6, call_model=slow, at_once=6)  # one call can cost 0.27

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
    assert capped.complete().status == 200
    r = (
        capped.complete()
    )  # a period that is used up comes back: nothing is to be bought
    assert (r.status, r.json["code"]) == (429, "rate_limit")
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


def test_a_refusal_after_some_work_is_paid_for_that_work():
    shop = Shop(call_model=_raises(FuelRefused("declined"), Usage(100, 3)))
    assert shop.complete().status == 422
    [row] = shop.rows
    assert row["cost_usd"] == pytest.approx(price("small", Usage(100, 3)))


def test_an_error_in_the_middle_ends_the_stream_and_pays_for_what_came():
    shop = Shop(call_model=_raises(RuntimeError(SECRET), Usage(100, 0), "a" * 40))
    r = shop.complete()
    assert r.status == 200 and r.whole
    assert r.events[-2]["type"] == "error" and r.events[-2]["code"] == "failed"
    assert SECRET not in r.body and "finish" not in r.body
    [row] = shop.rows
    # What it told, and for the rest the most: never more than it was allowed.
    assert row["cost_usd"] == pytest.approx(price("small", Usage(100, 20)))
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
    # The prompt was read, and nobody told how long it was: its bytes, and the framing.
    assert row["error"] == "cancelled" and row["input_tokens"] == 2 + 64
    assert row["cost_usd"] == pytest.approx(price("small", Usage(66, 0)))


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
    assert row["status"] == "error" and row["cost_usd"] < row["proposed_cost_usd"]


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


def test_a_request_ends_once_its_call_is_settled():
    async def closing():
        closed = asyncio.Event()

        async def model(ask):
            closed.set()
            await asyncio.sleep(60)
            yield "never"

        shop = Shop(call_model=model)
        await complete(shop.app, close=closed)
        return [row["status"] for row in shop.rows]  # before the loop ends

    assert asyncio.run(asyncio.wait_for(closing(), 5)) == ["error"]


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
    assert row["cost_usd"] == pytest.approx(price("small", Usage(104, 20)))
    assert row["cost_is_lower_bound"] is True


def _closing_at(model, prompt="Hi", **options):
    """The shop once a page has closed its call where *model(closed, ask)* says so."""
    shop, sent = None, []

    async def closing():
        nonlocal shop
        closed = asyncio.Event()
        shop = Shop(call_model=lambda ask: model(closed, ask), **options)
        sent.append(await complete(shop.app, prompt, close=closed))

    asyncio.run(asyncio.wait_for(closing(), 5))
    return shop


def test_closing_early_is_no_way_to_pay_less():
    """A provider that tells its usage at the end, and a page that never waits for it."""

    async def model(closed, ask):
        if not ask.prompt.startswith("silent"):
            yield "語" * 10
        closed.set()
        await asyncio.sleep(60)
        yield Usage(10, 10)

    [row] = _closing_at(model, "silent" + "x" * 94, granted=50).rows
    assert (row["input_tokens"], row["output_tokens"]) == (164, 0)
    assert row["cost_usd"] == pytest.approx(price("small", Usage(164, 0)))
    [row] = _closing_at(model, granted=50).rows  # 30 bytes, and never above the cap
    assert (row["input_tokens"], row["output_tokens"]) == (66, 20)


def test_what_the_model_told_before_the_page_closed_is_what_counts():
    async def model(closed, ask):
        yield Usage(10, 0)
        yield "Hello "
        yield Usage(10, 1)
        yield "you"
        closed.set()
        await asyncio.sleep(60)

    [row] = _closing_at(model).rows
    assert (row["input_tokens"], row["output_tokens"]) == (10, 1 + 3)
    [row] = _closing_at(model, count_tokens=lambda text: len(text.split())).rows
    assert (row["input_tokens"], row["output_tokens"]) == (10, 1 + 1)


started = asyncio.Event()  # each test makes its own, in its loop


async def _cancel_becomes_an_error(ask):
    started.set()
    try:
        await asyncio.sleep(60)
    except asyncio.CancelledError:
        raise ConnectionError(SECRET) from None
    yield "never"


async def _closing_fails(ask):
    started.set()
    try:
        await asyncio.sleep(60)
    finally:
        raise RuntimeError(SECRET)
    yield "never"


async def _a_group_fails(ask):
    started.set()
    try:
        await asyncio.sleep(60)
    except asyncio.CancelledError:
        raise BaseExceptionLike([GeneratorExit(), RuntimeError(SECRET)]) from None
    yield "never"


class BaseExceptionLike(BaseException):
    """As a task group raises on every Python: no ``Exception``."""


@pytest.mark.parametrize(
    "model", [_cancel_becomes_an_error, _closing_fails, _a_group_fails]
)
@pytest.mark.parametrize("ends", ["page", "silence"])
def test_an_error_that_the_stop_itself_caused_is_no_free_call(caplog, model, ends):
    shop = Shop(call_model=model, **({"silence_s": 0.05} if ends == "silence" else {}))

    async def closing():
        global started
        started = asyncio.Event()
        return await complete(shop.app, close=started if ends == "page" else None)

    r = asyncio.run(asyncio.wait_for(closing(), 5))
    [row] = shop.rows
    assert row["cost_usd"] == pytest.approx(price("small", Usage(66, 0)))
    assert row["cost_is_lower_bound"]
    if ends == "page":
        assert r is None and row["error"] == "cancelled"
    else:
        assert (r.status, r.json["code"]) == (503, "busy")
        assert row["error"] == "TimeoutError"
    assert "sk-live" not in caplog.text and "never retrieved" not in caplog.text


@pytest.mark.parametrize("ends", ["cut", "stops"])
def test_a_usage_told_early_does_not_pay_for_what_comes_after(ends):
    async def early(ask):
        yield Usage(10, 0)
        for _ in range(100 if ends == "cut" else 3):
            yield "x" * 100

    shop = Shop(call_model=early)
    r = shop.complete(maxOutputTokens=5)
    [row] = shop.rows
    assert row["status"] == "done" and row["cost_is_lower_bound"]
    assert (row["input_tokens"], row["output_tokens"]) == (10, 5)  # the most allowed
    said = r.events[-2]
    assert said["finishReason"] == ("length" if ends == "cut" else "stop")
    assert "usage" not in said["messageMetadata"]


def _ends_when_stopped(*told, last=None):
    """A provider that takes the cancel for the end of its answer."""

    async def call_model(ask):
        for piece in told:
            yield piece
        try:
            await asyncio.sleep(5)
        except asyncio.CancelledError:
            if last is not None:
                yield last

    return call_model


@pytest.mark.parametrize("stop", ["silence", "closed"])
@pytest.mark.parametrize(
    "told, last",
    [
        (("half an ",), None),
        ((Usage(12, 0), "half an "), None),
        ((Usage(0, 0),), None),
        (("half an ",), Usage(0, 0)),
        (("half an ",), "answer"),
    ],
)
def test_an_answer_that_ends_because_it_was_stopped_has_not_ended(stop, told, last):
    shop = Shop(call_model=_ends_when_stopped(*told, last=last), silence_s=0.05)
    if stop == "silence":
        r = shop.complete()
        text = any(isinstance(piece, str) for piece in told)
        code = r.events[-2]["code"] if text else r.json["code"]
        assert code == "busy"
    else:
        shop = Shop(call_model=_ends_when_stopped(*told, last=last))
        asyncio.run(_closed_soon(shop.app))
    (row,) = shop.rows
    assert row["status"] == "error" and row["cost_is_lower_bound"] is True
    assert row["error"] == ("TimeoutError" if stop == "silence" else "cancelled")
    assert row["cost_usd"] > 0


async def _closed_soon(app):
    gone = asyncio.Event()
    asyncio.get_running_loop().call_later(0.03, gone.set)
    try:
        await asyncio.wait_for(complete(app, close=gone), 3)
    except BaseException as e:  # noqa: BLE001 - whatever a closed request ends in
        assert not isinstance(e, asyncio.TimeoutError)


@pytest.mark.parametrize("before", [(), ("Hello",)])
def test_a_provider_s_own_timeout_or_cancel_is_its_failure(before):
    """A connection that never opened costs nothing; what was said is paid."""

    async def inner_cancelled(ask):
        for piece in before:
            yield piece
        task = asyncio.ensure_future(asyncio.sleep(5))
        task.cancel()
        await task

    for call_model, name in (
        (_raises(OSError(errno.ETIMEDOUT, "no route"), *before), "TimeoutError"),
        (_raises(asyncio.TimeoutError(), *before), "TimeoutError"),
        (inner_cancelled, "CancelledError"),
    ):
        if name == "CancelledError" and not hasattr(asyncio.Task, "cancelling"):
            continue  # nobody can tell there: it is paid, as a stop
        shop = Shop(call_model=call_model)
        shop.complete()
        (row,) = shop.rows
        assert (row["status"], row["error"]) == ("error", name)
        assert (row["cost_usd"] > 0) == bool(before)

        async def without_the_wire(model):
            return [p async for p in model.complete(Caller(ANN), Ask("Hi"))]

        with pytest.raises(FuelRefused):  # a cancel would be taken for the host's own
            asyncio.run(without_the_wire(Shop().seller(call_model=call_model)))


@pytest.mark.parametrize("end", [SystemExit, KeyboardInterrupt])
def test_a_provider_that_ends_the_program_is_not_quoted(caplog, end):
    shop = Shop(call_model=_raises(end("sk-SECRET")))
    with pytest.raises(BaseException) as raised:
        shop.complete()
        gc.collect()
    assert not isinstance(raised.value, Exception)
    del raised
    gc.collect()
    assert "SECRET" not in caplog.text
    assert [row["status"] for row in shop.rows] == ["error"]


@pytest.mark.skipif(
    not hasattr(asyncio.Task, "cancelling"), reason="nobody can tell before 3.11"
)
@pytest.mark.parametrize("closing", ["raises", "returns", "fails"])
@pytest.mark.parametrize(
    "said", ["Hello", "x" * 5000]
)  # then silent, or cut for length
def test_a_cancel_is_never_lost_in_a_provider_s_closing(closing, said):
    """Without the wire too: who asked the call to stop hears that it stopped."""

    async def call_model(ask):
        try:
            yield said
            await asyncio.sleep(5)
        finally:
            try:
                await asyncio.sleep(0.2)
            except asyncio.CancelledError:
                if closing == "raises":
                    raise
                if closing == "fails":
                    raise ValueError("sk-SECRET") from None

    model = Shop().seller(call_model=call_model, silence_s=0.02)

    async def cancelled_while_it_closes():
        async def call():
            return [p async for p in model.complete(Caller(ANN), Ask("Hi"))]

        task = asyncio.ensure_future(call())
        await asyncio.sleep(0.1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(cancelled_while_it_closes())


def test_a_hello_that_is_closed_takes_no_other_s_answer():
    """Also while the reading they share waits for a free thread."""
    held, shop = threading.Event(), Shop()
    busy = [_THREADS.submit(held.wait, 5) for _ in range(_THREADS._max_workers)]

    async def two():
        ask = [ask_app(shop.app, "GET", "/hello") for _ in range(2)]
        first, second = [asyncio.ensure_future(one) for one in ask]
        await asyncio.sleep(0.02)
        first.cancel()
        await asyncio.sleep(0.02)
        held.set()
        return await second

    assert asyncio.run(two()).status == 200
    assert all(one.result() for one in busy)


def test_a_closing_that_is_cancelled_by_itself_does_not_undo_the_answer():
    class Pieces:
        def __init__(self, ask):
            self.told = iter(["Hello", Usage(12, 3)])

        def __aiter__(self):
            return self

        async def __anext__(self):
            try:
                return next(self.told)
            except StopIteration:
                raise StopAsyncIteration from None

        async def aclose(self):
            raise asyncio.CancelledError

    if not hasattr(asyncio.Task, "cancelling"):
        pytest.skip("nobody can tell before 3.11")
    shop = Shop(call_model=Pieces)
    r = shop.complete()
    assert r.events[-2]["type"] == "finish"
    assert [row["status"] for row in shop.rows] == ["done"]


@pytest.mark.parametrize("wrong", [RuntimeError(SECRET), BaseExceptionLike(SECRET)])
def test_a_failure_to_close_does_not_change_how_the_answer_ended(caplog, wrong):
    async def cut(ask):
        try:
            for _ in range(100):
                yield "x" * 100
        finally:
            raise wrong

    shop = Shop(call_model=cut)
    r = shop.complete(maxOutputTokens=5)
    assert r.events[-2]["finishReason"] == "length" and r.events[-1] == "[DONE]"
    [row] = shop.rows
    assert row["status"] == "done" and "error" not in row
    assert "closing the call failed" in caplog.text and "sk-live" not in caplog.text


def test_an_error_that_is_no_exception_is_not_quoted(caplog):
    async def group(ask):
        raise BaseExceptionLike(SECRET)
        yield "never"

    shop = Shop(call_model=group)
    r = shop.complete()
    assert (r.status, r.json["code"]) == (502, "failed")
    assert shop.rows[0]["cost_usd"] == 0  # refused by the provider, unprompted
    assert "sk-live" not in caplog.text and "never retrieved" not in caplog.text


def test_a_tokenizer_of_the_host_s_own_makes_calls_reach_further():
    words = Shop(count_tokens=lambda text: len(text.split()))
    words.complete("one two three", system="be brief")
    Shop().complete("one two three")
    [row] = words.rows
    assert row["proposed_cost_usd"] == pytest.approx(price("small", Usage(69, 20)))


def test_a_model_that_is_given_up_for_its_silence_is_paid_for_its_reading():
    async def silent(ask):
        await asyncio.sleep(60)
        yield "never"

    shop = Shop(call_model=silent, silence_s=0.02)
    assert shop.complete().status == 503
    [row] = shop.rows
    assert (row["error"], row["input_tokens"]) == ("TimeoutError", 66)


@pytest.mark.parametrize("used", [Usage(10, None), Usage(-1, 2), Usage(1.5, 2)])
def test_a_usage_that_cannot_be_priced_leaves_no_call_at_its_highest(used):
    async def model(ask):
        yield "x"
        yield used
        yield "y"

    shop = Shop(call_model=model)
    assert shop.complete().events[-2]["code"] == "failed"
    [row] = shop.rows
    assert (row["status"], row["error"], row["output_tokens"]) == (
        "error",
        "ValueError",
        1,
    )
    assert row["cost_usd"] == pytest.approx(price("small", Usage(66, 1)))


def test_a_price_that_fails_at_the_end_keeps_the_highest():
    asked = []

    def once(model, usage):
        asked.append(usage)
        return price(model, usage) if len(asked) == 1 else 1 / 0

    ledger = UsageLedger({})
    app = mk_fuel_proxy(
        ledger=ledger,
        price=once,
        balance=lambda who: 100.0,
        models=["small"],
        call_model=answer,
        origins=[PAGE],
    )
    assert asyncio.run(complete(app)).text == "Hello there"
    [row] = ledger.store.values()
    assert row["cost_usd"] == row["proposed_cost_usd"] > 0
    assert row["status"] == "done" and row["cost_is_lower_bound"] is True


def test_a_model_that_does_not_keep_to_the_cap_is_cut(caplog):
    said = []

    async def chatty(ask):
        for _ in range(10_000):
            said.append("word " * 20)
            yield said[-1]

    r = Shop(call_model=chatty).complete()
    assert r.events[-2]["finishReason"] == "length"
    assert len(said) == 13  # 20 tokens allowed, at most 64 characters each
    assert "does not keep to max_output_tokens" in caplog.text


def test_a_model_that_never_waits_leaves_room_for_others():
    async def eager(ask):
        for _ in range(10**7):
            yield ""

    [row] = _closing_at(lambda closed, ask: (closed.set(), eager(ask))[1]).rows
    assert row["error"] == "cancelled"


# --- How the provider's code runs


def test_a_provider_may_set_limits_and_groups_over_its_whole_answer():
    anyio = pytest.importorskip("anyio")

    async def grouped(ask):
        with anyio.fail_after(5):
            async with anyio.create_task_group() as group:
                group.start_soon(anyio.sleep, 0)
                yield "Hello "
                await asyncio.sleep(0.01)
                yield "there"
                yield Usage(10, 2)

    r = Shop(call_model=grouped).complete()
    assert (r.text, r.events[-2]["type"]) == ("Hello there", "finish")


def test_a_provider_s_own_limit_ends_its_answer():
    async def limited(ask):
        async with _no_longer_than(0.03):
            while True:
                yield "x"
                await asyncio.sleep(0.005)

    r = asyncio.run(asyncio.wait_for(complete(Shop(call_model=limited).app), 5))
    assert r.events[-2]["code"] == "busy"


@pytest.mark.parametrize("python", ["this one", "3.10"])
def test_a_limit_starts_no_task_and_keeps_a_cancel(monkeypatch, python):
    if python == "3.10":
        monkeypatch.delattr(asyncio, "timeout", raising=False)

    async def limits():
        before = asyncio.all_tasks()
        async with _no_longer_than(5):
            assert asyncio.all_tasks() == before
        with pytest.raises(asyncio.TimeoutError):
            async with _no_longer_than(0.01):
                await asyncio.sleep(5)
        async with _no_longer_than(0.01):
            pass
        await asyncio.sleep(0.03)  # nothing comes after

        async def waits():
            async with _no_longer_than(5):
                await asyncio.sleep(5)

        task = asyncio.ensure_future(waits())
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(asyncio.wait_for(limits(), 3))


def test_words_said_while_a_model_is_stopped_go_nowhere(caplog):
    caplog.set_level(logging.DEBUG)

    async def model(closed, ask):
        try:
            closed.set()
            yield "x"
            await asyncio.sleep(60)
        finally:
            raise RuntimeError(SECRET)

    import gc

    [row] = _closing_at(model).rows
    gc.collect()
    assert SECRET not in caplog.text + json.dumps(row)
    assert "never retrieved" not in caplog.text


def test_a_plain_iterator_will_do_for_a_model():
    class Plain:
        def __init__(self, ask):
            self.left = ["Hello", Usage(10, 1)]

        def __aiter__(self):
            return self

        async def __anext__(self):
            if not self.left:
                raise StopAsyncIteration
            return self.left.pop(0)

    shop = Shop(call_model=Plain)
    assert shop.complete().events[-2]["type"] == "finish"
    assert shop.rows[0]["status"] == "done"


@pytest.mark.parametrize("piece", [b"bytes", 5, None])
def test_a_piece_that_is_no_text_ends_the_answer_as_failed(piece):
    async def model(ask):
        yield "Hello"
        yield piece

    r = Shop(call_model=model).complete()
    assert r.whole and r.events[-2]["code"] == "failed"

    class Own:
        def complete(self, caller, ask):
            return model(ask)

    r = asyncio.run(complete(fuel_app(Own(), origins=[PAGE])))
    assert r.whole and r.events[-2]["code"] == "failed"


def test_an_answer_that_cannot_be_sent_starts_no_second_one():
    class Own:
        async def complete(self, caller, ask):
            yield "Hello"
            yield Finish("stop", {"odd": object()})

    r = asyncio.run(complete(fuel_app(Own(), origins=[PAGE])))
    assert (r.status, r.whole) == (200, False)


def test_a_page_that_does_not_read_keeps_no_call_open():
    async def not_reading():
        shop, forever = Shop(), asyncio.Event()
        body = {"wire": "fuel/1", "prompt": "Hi"}
        waiting = [{"type": "http.request", "body": json.dumps(body).encode()}]

        async def receive():
            return waiting.pop() if waiting else await forever.wait()

        headers = [(b"origin", PAGE.encode()), (b"content-type", b"application/json")]
        scope = {"type": "http", "method": "POST", "path": "/complete"}
        scope.update(headers=headers, state={"user_id": ANN})
        call = asyncio.ensure_future(shop.app(scope, receive, lambda m: forever.wait()))
        for _ in range(200):
            await asyncio.sleep(0.01)
            if shop.rows and shop.rows[0]["status"] == "done":
                break
        call.cancel()
        return shop.rows[0]["status"]

    assert asyncio.run(not_reading()) == "done"


def test_a_loop_that_ends_leaves_no_row_at_its_highest_price():
    """What ``asyncio.run`` does to the calls under way when a server returns."""

    async def silent(ask):
        await asyncio.sleep(60)
        yield "never"

    class Late(dict):
        def __setitem__(self, key, value):
            time.sleep(0.02)
            super().__setitem__(key, value)

    for wait in (0, 0.005, 0.03, 0.1):  # while it is admitted, and while it runs
        ledger = UsageLedger(Late())
        app = mk_fuel_proxy(
            ledger=ledger,
            price=price,
            balance=lambda who: 100.0,
            models=["small"],
            call_model=silent,
            origins=[PAGE],
        )

        async def server():
            for _ in range(3):
                asyncio.ensure_future(complete(app, close=asyncio.Event()))
            await asyncio.sleep(wait)

        asyncio.run(server())
        assert "started" not in [row["status"] for row in ledger.store.values()]


# --- One person, several endpoints, several requests


def test_endpoints_on_one_ledger_count_together():
    async def slow(ask):
        await asyncio.sleep(0.05)
        yield Usage(10, 1)

    first = Shop(granted=0.3, call_model=slow)

    def slowly(who):
        left = first.left(who)
        time.sleep(0.02)
        return left

    def endpoint():
        return mk_fuel_proxy(
            ledger=UsageLedger(first.store),
            price=price,
            balance=slowly,
            models=["small"],
            call_model=slow,
            max_output_tokens=20,
            origins=[PAGE],
        )

    async def at_once():
        return await asyncio.gather(*(complete(endpoint()) for _ in range(4)))

    statuses = sorted(r.status for r in asyncio.run(at_once()))
    assert statuses == [200, 402, 402, 402]


def test_one_person_has_a_few_requests_at_once_and_holds_up_nobody():
    held, asked = threading.Event(), []

    def balance(who):
        asked.append(who)
        if who == ANN:
            held.wait(5)
        return 100.0

    shop = Shop(balance=balance)

    async def crowd():
        anns = [asyncio.ensure_future(complete(shop.app)) for _ in range(20)]
        await asyncio.sleep(0.05)
        bob = await asyncio.wait_for(complete(shop.app, user=BOB), 2)
        held.set()
        return bob, await asyncio.gather(*anns)

    bob, anns = asyncio.run(crowd())
    assert bob.status == 200
    assert sorted(r.status for r in anns) == [200] * 4 + [429] * 16
    assert asked.count(ANN) == 4
    assert shop.complete().status == 200  # their turns are given back


def test_the_hellos_of_one_person_are_answered_and_take_one_thread():
    """byok takes a hello that is refused, or late, for an endpoint that has nothing to
    sell: neither this person's own calls nor another's hellos may be in its way."""
    held, asked = threading.Event(), []

    def balance(who):
        asked.append(who)
        if who == ANN and asked.count(ANN) > 4:
            held.wait(5)
        return 100.0

    async def slow(ask):
        await go.wait()
        yield "Hello"

    shop = Shop(balance=balance, call_model=slow)

    async def crowd():
        global go
        go = asyncio.Event()
        calls = [asyncio.ensure_future(complete(shop.app)) for _ in range(4)]
        while len(asked) < 4:
            await asyncio.sleep(0.01)
        ask = [ask_app(shop.app, "GET", "/hello") for _ in range(40)]
        hellos = [asyncio.ensure_future(one) for one in ask]
        await asyncio.sleep(0.05)
        hellos.pop().cancel()  # one page that is closed takes no other's answer
        bob = ask_app(shop.app, "GET", "/hello", user="bob@example.com")
        assert (await asyncio.wait_for(bob, 1)).status == 200
        assert not any(one.done() for one in hellos)
        held.set()
        go.set()
        return await asyncio.gather(*hellos), await asyncio.gather(*calls)

    hellos, calls = asyncio.run(crowd())
    assert [r.status for r in calls] == [200] * 4
    assert [r.status for r in hellos] == [200] * 39
    assert asked.count(ANN) == 5  # four calls, and one reading for all the hellos
    assert hello(shop.app).status == 200 and asked.count(ANN) == 6  # not kept


def test_a_name_in_capitals_is_the_same_person_without_the_wire_too():
    shop = Shop(granted=0.31)  # enough for one call
    model = shop.seller(at_once=1)

    async def one(who):
        try:
            return [p async for p in model.complete(Caller(who), Ask("Hi"))][:1]
        except FuelRefused as e:
            return e.code

    async def both():
        return await asyncio.gather(one(ANN.upper()), one(ANN))

    assert sorted(map(str, asyncio.run(both()))) == ["['Hello ']", "rate_limit"]
    assert {row["principal"] for row in shop.rows} == {ANN}
    fuel = asyncio.run(Shop().seller().hello(Caller(ANN.upper())))
    assert fuel["balance"] == 5.0


def test_a_row_is_settled_while_nobody_reads_it():
    """The store of a file system: a row being written cannot be read."""

    class Files(dict):
        writing = False

        def __setitem__(self, key, value):
            self.writing = True
            time.sleep(0.01)
            super().__setitem__(key, value)
            self.writing = False

        def __getitem__(self, key):
            if self.writing:
                raise ValueError("half a row")
            return super().__getitem__(key)

    ledger = UsageLedger(Files())
    app = mk_fuel_proxy(
        ledger=ledger,
        price=price,
        balance=prepaid_balance(ledger, lambda who: 100.0),
        models=["small"],
        call_model=answer,
        origins=[PAGE],
        at_once=8,
    )

    async def at_once():
        return await asyncio.gather(*(complete(app) for _ in range(8)))

    assert {r.status for r in asyncio.run(at_once())} == {200}


def test_calls_left_by_a_killed_server_are_settled_once_they_are_old():
    now = datetime(2026, 1, 2, tzinfo=timezone.utc)
    ledger = UsageLedger({})
    row = {"principal": ANN, "month": "2026-01", "tool": "fuel.complete"}
    row |= {"status": "started", "cost_usd": 1.0, "ts": "2026-01-01T00:00:00+00:00"}
    for given in (
        {"id": "old"},
        {"id": "new", "ts": "2026-01-01T23:30:00+00:00"},
        {"id": "done", "status": "done"},
        {"id": "other", "tool": "render"},
        {"id": "undated", "ts": "?"},
    ):
        ledger.record({**row, **given})
    ledger.store[f"{ANN}/2026-01/broken.json"] = None
    settle = {"older_than": timedelta(hours=1), "now": lambda: now}
    assert settle_abandoned(ledger, **settle) == 1
    assert settle_abandoned(ledger, **settle) == 0
    costs = {k.split("/")[-1]: r["cost_usd"] for k, r in ledger.store.items() if r}
    assert costs.pop("old.json") == 0 and set(costs.values()) == {1.0}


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


def test_a_row_that_landed_though_the_ledger_failed_costs_nothing():
    class Network(dict):
        failed = False

        def __setitem__(self, key, value):
            super().__setitem__(key, value)
            if not self.failed:
                self.failed = True
                raise TimeoutError

    ledger = UsageLedger(Network())
    app = mk_fuel_proxy(
        ledger=ledger,
        price=price,
        balance=lambda who: 100.0,
        models=["small"],
        call_model=_never,
        origins=[PAGE],
    )
    assert asyncio.run(complete(app)).status == 503
    [row] = ledger.store.values()
    assert (row["status"], row["cost_usd"]) == ("error", 0)


def test_a_call_larger_than_any_may_be_is_not_told_to_wait():
    shop = Shop(policy=per_call_cap(0.01), call_model=_never)
    r = shop.complete()
    assert (r.status, r.json["code"]) == (413, "failed")
    assert r.json["error"] == "This call is larger than one call may be."


@pytest.mark.parametrize("amount", [True, "5", None, float("inf")])
def test_what_is_no_amount_covers_no_call(amount):
    assert Shop(balance=lambda who: amount, call_model=_never).complete().status == 503


@pytest.mark.parametrize(
    "options, said",
    [
        ({"credits_per_usd": 0}, "credits_per_usd"),
        ({"credits_per_usd": float("nan")}, "credits_per_usd"),
        ({"at_once": 0}, "at_once"),
    ],
)
def test_a_setting_that_would_not_work_is_refused_at_once(options, said):
    with pytest.raises(ValueError, match=said):
        Shop(**options)


@pytest.mark.parametrize("models", ["small", []])
def test_the_models_are_a_list(models):
    with pytest.raises(ValueError, match="models"):
        MeteredModel(
            ledger=UsageLedger({}),
            call_model=answer,
            price=price,
            models=models,
            balance=lambda who: 1.0,
        )


@pytest.mark.parametrize("where", ["principal_of", "balance", "policy", "ledger"])
def test_an_error_s_words_are_not_logged(caplog, where):
    def fails(*_):
        raise RuntimeError(SECRET)

    class Store(dict):
        __setitem__ = fails

    caplog.set_level(logging.DEBUG)
    ledger = UsageLedger(Store() if where == "ledger" else {})
    options = {"balance": lambda who: 100.0}
    if where != "ledger":
        options[where] = fails
    app = mk_fuel_proxy(
        ledger=ledger,
        price=price,
        models=["small"],
        call_model=_never,
        origins=[PAGE],
        **options,
    )
    assert asyncio.run(complete(app)).status == 503
    r = hello(app)
    assert SECRET not in caplog.text + r.body and "RuntimeError" in caplog.text


def test_a_ledger_lost_in_the_middle_keeps_the_highest_price(caplog):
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
    assert "failed: OSError" in caplog.text and "disk full" not in caplog.text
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
        (["https://apps.example.com?x"], ValueError),
        (["https://Apps.example.com"], ValueError),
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


def test_a_body_that_does_not_end_is_given_up():
    async def half():
        sent, first = [], [{"type": "http.request", "body": b"{", "more_body": True}]

        async def receive():
            return first.pop() if first else await asyncio.Event().wait()

        async def send(message):
            sent.append(message)

        headers = [(b"origin", PAGE.encode()), (b"content-type", b"application/json")]
        scope = {"type": "http", "method": "POST", "path": "/complete"}
        scope.update(headers=headers, state={"user_id": ANN})
        await Shop(call_model=_never, body_s=0.02).app(scope, receive, send)
        return Reply(sent)

    assert asyncio.run(asyncio.wait_for(half(), 3)).status == 408


def test_a_page_that_leaves_while_it_sends_is_told_nothing():
    async def leaving():
        sent = []

        async def receive():
            return {"type": "http.disconnect"}

        async def send(message):
            sent.append(message)

        headers = [(b"origin", PAGE.encode()), (b"content-type", b"application/json")]
        scope = {"type": "http", "method": "POST", "path": "/complete"}
        scope.update(headers=headers, state={"user_id": ANN})
        await Shop(call_model=_never).app(scope, receive, send)
        return sent

    assert asyncio.run(leaving()) == []


def test_nothing_that_is_sent_may_be_kept():
    shop = Shop()
    for r in (hello(shop.app), shop.complete(), shop.complete(origin=None)):
        assert r.headers["cache-control"] == "no-store"
        assert r.headers["vary"] == "Origin"
        assert r.headers["x-content-type-options"] == "nosniff"
    assert shop.complete().headers["x-accel-buffering"] == "no"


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

    async def pieces():
        return [p async for p in seller.complete(Caller(ANN), Ask("Hi"))]

    *words, end = asyncio.run(pieces())
    assert words == ["Hello ", "there"] and end.metadata["cost"] == pytest.approx(0.03)


def test_a_page_cannot_use_up_what_a_person_has_for_the_others():
    other = "https://other.example"
    store = {}
    ledger = UsageLedger(store, remember_settled=True)
    app = mk_fuel_proxy(
        ledger=ledger,
        price=price,
        call_model=answer,
        models=["small"],
        origins=[PAGE, other],
        max_output_tokens=20,
        balance=prepaid_balance(ledger, lambda who: 100.0),
        policy=per_page(call_count_cap(2)),
    )

    def status(origin):
        return asyncio.run(complete(app, origin=origin)).status

    assert [status(PAGE) for _ in range(3)] == [200, 200, 429]
    assert [status(other) for _ in range(3)] == [200, 200, 429]
    assert [row["origin"] for row in store.values()] == [PAGE] * 2 + [other] * 2
