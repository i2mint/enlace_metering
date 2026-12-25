"""Limits over groups and over everybody: who is served, how much, and when nobody is."""

from __future__ import annotations

import asyncio
import logging
import threading
from datetime import datetime, timedelta, timezone

import pytest
from test_fuel import ANN, BOB, PAGE, answer, ask_app, complete, hello, price

from enlace_metering import (
    GateRequest,
    UsageLedger,
    admission,
    credit_cap,
    mk_fuel_proxy,
    only_while,
    per_group,
    prepaid_balance,
    require_all,
    settle_abandoned,
    total_cap,
    unlimited,
)
from enlace_metering import ledger as ledger_mod
from enlace_metering.fuel import FuelRefused, Usage

NOW = datetime(2026, 8, 15, 12, tzinfo=timezone.utc)
EVE = "eve@example.com"


def endpoint(ledger, policy=unlimited(), call_model=answer, **options):
    """A fuel endpoint where a call can cost 27 cents at the most, and costs 3."""
    return mk_fuel_proxy(
        ledger=ledger,
        policy=policy,
        call_model=call_model,
        price=price,
        models=["small"],
        origins=[PAGE],
        max_output_tokens=20,
        **options,
    )


def in_groups(app, *groups, user=ANN):
    """*app*, for somebody whom the host's login puts in *groups*."""

    async def with_groups(scope, receive, send):
        state = {**scope["state"], "user_groups": frozenset(groups)}
        await app({**scope, "state": state}, receive, send)

    return asyncio.run(complete(with_groups, user=user))


def row(n, who="ann", *, ts=NOW, **fields):
    month = ts.strftime("%Y-%m")
    return {"principal": who, "month": month, "id": str(n), "ts": ts.isoformat()} | {
        "tool": "fuel.complete",
        "status": "done",
        **fields,
    }


# --- By group


def test_each_group_has_its_own_limit_and_everybody_else_none():
    ledger = UsageLedger({})
    app = endpoint(ledger, per_group({"staff": unlimited(), "guests": credit_cap(0.3)}))
    assert [in_groups(app, "guests").status for _ in range(3)] == [200, 200, 429]
    assert in_groups(app, "guests", user=BOB).status == 200  # held to it alone
    assert in_groups(app, "guests", "staff").status == 200  # the first that is named
    before = len(ledger.store)
    for groups in ((), ("friends",), ("Staff",), ("s", "t")):
        assert in_groups(app, *groups).status == 429
    assert len(ledger.store) == before


def test_with_no_group_named_nobody_is_served():
    app = endpoint(UsageLedger({}), per_group({}))
    assert in_groups(app, "staff").status == 429
    assert per_group({}, default=unlimited())(GateRequest("ann", None, NOW)).allow


@pytest.mark.parametrize("answers", ["staff", 7, ConnectionError("db down: pw")])
def test_groups_that_cannot_be_told_refuse_the_call(answers, caplog):
    """Also where somebody in no group would be served."""

    def groups_of(scope):
        if isinstance(answers, Exception):
            raise answers
        return answers

    ledger = UsageLedger({})
    app = endpoint(ledger, per_group({}, default=unlimited()), groups_of=groups_of)
    assert asyncio.run(complete(app)).status == 503
    assert not ledger.store and "db down" not in caplog.text


def test_groups_may_be_told_by_an_async_function():
    async def groups_of(scope):
        return ["staff"]

    app = endpoint(
        UsageLedger({}), per_group({"staff": unlimited()}), groups_of=groups_of
    )
    assert asyncio.run(complete(app)).status == 200


def test_a_text_is_no_set_of_groups():
    with pytest.raises(TypeError):
        GateRequest("ann", None, NOW, groups="staff")


# --- One person, over all pages


def test_a_cap_is_one_sum_for_a_person_over_all_pages():
    ledger = UsageLedger({})
    pages = [PAGE, "https://other.example.com"]
    app = mk_fuel_proxy(
        ledger=ledger,
        policy=credit_cap(0.3),
        call_model=answer,
        price=price,
        models=["small"],
        origins=pages,
        max_output_tokens=20,
    )
    seen = [asyncio.run(complete(app, origin=page)).status for page in pages * 2]
    assert seen == [200, 200, 429, 429]


# --- Everybody together


def test_people_who_call_at_one_time_cannot_pass_the_cap_over_everybody():
    """All of them are past their own limits before the first is let in."""
    everybody_is_here = threading.Barrier(6)

    def own_limits(request):
        everybody_is_here.wait(20)
        return unlimited()(request)

    async def slow(ask):
        await asyncio.sleep(0.3)
        yield Usage(10, 2)

    ledger = UsageLedger({}, overall=total_cap(0.6))
    app = endpoint(ledger, own_limits, slow)

    async def six():
        return await asyncio.gather(
            *(complete(app, user=f"{n}@example.com") for n in range(6))
        )

    statuses = sorted(r.status for r in asyncio.run(six()))
    assert statuses == [200, 200, 429, 429, 429, 429]  # 27 cents each, at the most
    assert len(ledger.store) == 2


def test_one_cap_holds_over_two_endpoints_and_says_nothing_of_others():
    ledger = UsageLedger({}, overall=total_cap(0.3))
    first, second = endpoint(ledger), endpoint(ledger)
    assert asyncio.run(complete(first)).status == 200
    assert asyncio.run(complete(second, user=BOB)).status == 200
    assert asyncio.run(complete(first, user=EVE)).status == 429
    decision = ledger.overall(GateRequest("eve", ledger, right_now(), 0.86))
    assert not decision.allow and decision.remaining_usd is None
    assert decision.reason == "the monthly limit of this service is reached"


def right_now():
    return datetime.now(timezone.utc)


def test_what_a_cap_over_everybody_counts():
    ledger = UsageLedger({"notes.txt": "not a row", "a/b": "nor this"})
    unknown = {"status": "error", "cost_usd": 0.1, "cost_is_lower_bound": True}
    for entry, counts in [
        (row(1, "ann", cost_usd=1.0), 1.0),
        (row(2, "bob", cost_usd=2.0), 2.0),
        (row(3, "bob", ts=NOW - timedelta(days=40), cost_usd=50.0), 0),
        (row(4, "eve", status="started", proposed_cost_usd=4.0), 4.0),
        (row(5, "ann", **unknown, proposed_cost_usd=8.0), 8.0),
        (row(6, "ann", **unknown, proposed_cost_usd=8.0, most_cost_usd=0.5), 0.5),
        (row(7, "ann", **unknown, proposed_cost_usd=8.0, most_cost_usd=0.0), 0.1),
        (row(8, "ann", **unknown, proposed_cost_usd=8.0, error="abandoned"), 0.1),
    ]:
        month = NOW.replace(day=1, hour=0)
        both = {"lower_bound_at_proposed": True, "started_at_proposed": True}
        before = ledger.spend_of_all_since(month, **both)
        ledger.record(entry)
        added = ledger.spend_of_all_since(month, **both) - before
        assert added == pytest.approx(counts), entry
    spent = ledger.spend_of_all_since(month, **both)
    for usd, proposed, allowed in [
        (spent + 1, 1.0, True),
        (spent + 1, 1.1, False),
        (spent, None, False),
        (spent + 0.01, None, True),
        (0, 0, False),
    ]:
        assert total_cap(usd)(GateRequest("x", ledger, NOW, proposed)).allow is allowed


def test_a_cap_over_everybody_needs_an_amount_and_a_period():
    for wrong in ({"usd_per_period": -1}, {"usd_per_period": float("nan")}):
        with pytest.raises(ValueError):
            total_cap(**wrong)
    with pytest.raises(ValueError):
        total_cap(1, period="fortnight")


def test_a_row_that_cannot_be_read_refuses_everybody_and_is_named(caplog):
    class Store(dict):
        def __getitem__(self, key):
            if key.endswith("torn.json"):
                raise ValueError("half a file of ann")
            return super().__getitem__(key)

    store = Store()
    month = right_now().strftime("%Y-%m")
    store[f"ann@example.com/{month}/torn.json"] = {}
    app = endpoint(UsageLedger(store, overall=total_cap(100)))
    assert asyncio.run(complete(app, user=BOB)).status == 503
    assert "torn.json" in caplog.text and "ann@" not in caplog.text
    assert len(store) == 1


def test_a_row_that_is_removed_meanwhile_stops_nobody():
    class Store(dict):
        def __iter__(self):
            return iter([*super().__iter__(), "ann/2026-08/gone.json"])

    ledger = UsageLedger(Store())
    ledger.record(row(1, cost_usd=1.0))
    assert ledger.spend_of_all_since(NOW - timedelta(days=1)) == 1.0


def test_every_row_is_written_with_the_whole_store_held():
    """Or a sum over everybody would meet a row that is being replaced."""
    held = []

    class Store(dict):
        def __setitem__(self, key, value):
            free = []

            def look():
                lock = ledger_mod._lock(ledger, "/")
                free.append(lock.acquire(blocking=False))
                if free[0]:
                    lock.release()

            other = threading.Thread(target=look)
            other.start()
            other.join()
            held.append(not free[0])
            super().__setitem__(key, value)

    ledger = UsageLedger(Store(), overall=total_cap(10))
    assert asyncio.run(complete(endpoint(ledger))).status == 200
    assert held == [True, True]
    ledger.record(row(1, status="started", proposed_cost_usd=1.0))
    assert settle_abandoned(ledger, older_than=timedelta(hours=1)) == 1
    assert held == [True, True, False, True]
    ledger = UsageLedger(Store())  # nothing over everybody: nobody waits for others
    assert asyncio.run(complete(endpoint(ledger))).status == 200
    assert held[4:] == [False, False]


def _fails(error, *before):
    async def model(ask):
        for piece in before:
            yield piece
        raise error

    return model


@pytest.mark.parametrize(
    "model, pays, counts",
    [
        # The provider said no: nothing was used, however often a page tries again.
        (_fails(FuelRefused("busy")), 0, 0),
        # It broke, and nobody knows: the most, 66 tokens read and 20 written.
        (_fails(ConnectionError()), 0, 0.266),
        # It told what it had read: that, and all it was allowed to write.
        (_fails(ConnectionError(), Usage(10, 0), "abc"), 0.04, 0.21),
        (_fails(FuelRefused("busy"), Usage(10, 1)), 0.02, 0.21),
        (answer, 0.03, 0.03),
    ],
)
def test_the_person_pays_what_was_seen_and_the_common_cap_counts_the_most(
    model, pays, counts
):
    ledger = UsageLedger({}, overall=total_cap(100))
    asyncio.run(complete(endpoint(ledger, call_model=model)))
    month = right_now().replace(day=1, hour=0, minute=0)
    both = {"lower_bound_at_proposed": True, "started_at_proposed": True}
    assert -prepaid_balance(ledger, lambda who: 0.0)(ANN) == pytest.approx(pays)
    assert ledger.spend_of_all_since(month, **both) == pytest.approx(counts)


def test_the_tools_middleware_refuses_a_ledger_whose_policy_it_would_not_ask():
    pytest.importorskip("fastmcp")
    from enlace_metering import MeteringMiddleware

    with pytest.raises(ValueError, match="overall"):
        MeteringMiddleware(UsageLedger({}, overall=total_cap(1)), allowed={ANN})


# --- The switch


@pytest.mark.parametrize("answers", [False, None, "yes", 1, OSError("gone")])
def test_a_switch_that_does_not_say_yes_stops_everything(answers):
    says, ran = [True], []

    def is_on():
        if isinstance(says[0], Exception):
            raise says[0]
        return says[0]

    async def model(ask):
        ran.append(ask)
        says[0] = answers  # it is switched off while this call is under way
        yield "Hello"
        yield Usage(10, 1)

    ledger = UsageLedger({}, overall=require_all(only_while(is_on), total_cap(50)))
    first, second = (endpoint(ledger, call_model=model) for _ in range(2))
    assert hello(first).status == 200
    assert asyncio.run(complete(first)).status == 200  # which goes on to its end
    for app in (first, second):
        for r in (asyncio.run(complete(app)), hello(app)):
            assert (r.status, r.json["code"]) == (503, "busy")
    assert len(ran) == len(ledger.store) == 1


def test_a_hello_says_when_the_common_cap_is_reached():
    ledger = UsageLedger({}, overall=total_cap(0.5))
    app = endpoint(ledger)
    assert hello(app).status == 200
    ledger.record(row(1, "bob", ts=right_now(), cost_usd=0.5))
    assert (hello(app).status, hello(app).json["code"]) == (429, "rate_limit")


def test_a_service_that_cannot_tell_whether_it_is_open_is_not(caplog):
    caplog.set_level(logging.DEBUG)

    def overall(request):
        raise ConnectionError("db://u:pw@h")

    ledger = UsageLedger({}, overall=overall)
    app = endpoint(ledger)
    assert (hello(app).status, asyncio.run(complete(app)).status) == (503, 503)
    assert "pw@h" not in caplog.text and not ledger.store


def test_nothing_is_let_in_without_a_policy():
    with pytest.raises(TypeError):
        admission.admit(UsageLedger({}), None, row(1, proposed_cost_usd=1.0), now=NOW)


def test_another_site_learns_nothing_of_the_switch():
    ledger = UsageLedger({}, overall=only_while(lambda: False))
    asked = ask_app(
        endpoint(ledger), "GET", "/hello", headers=[("origin", "https://evil.example")]
    )
    assert asyncio.run(asked).status == 403
