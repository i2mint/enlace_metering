"""Tests for the gating strategy formulas (pure, no deps)."""

from datetime import datetime, timedelta, timezone

import pytest

from enlace_metering import policy as P

NOW = datetime(2026, 8, 15, 12, 0, 0, tzinfo=timezone.utc)


class FakeUsage:
    """A stub UsageQuery returning preset spend/count (records what it was asked)."""

    def __init__(self, spend=0.0, count=0):
        self._spend = spend
        self._count = count
        self.since_seen = []

    def spend_since(self, principal, since):
        self.since_seen.append(since)
        return self._spend

    def count_since(self, principal, since):
        self.since_seen.append(since)
        return self._count


def _req(*, spend=0.0, count=0, proposed=None, principal="u@x.com"):
    return P.GateRequest(
        principal=principal,
        ledger=FakeUsage(spend=spend, count=count),
        now=NOW,
        proposed_cost_usd=proposed,
        tool="t",
    )


def test_unlimited_always_allows():
    assert P.unlimited()(_req(spend=1e9)).allow is True


def test_credit_cap_under_over_and_forward_looking():
    cap = P.credit_cap(10.0, period="month")
    assert cap(_req(spend=5.0)).allow is True  # under
    d = cap(_req(spend=10.0))
    assert d.allow is False and "credit cap" in d.reason  # at cap
    assert cap(_req(spend=8.0, proposed=3.0)).allow is False  # would cross (11>10)
    assert cap(_req(spend=8.0, proposed=1.0)).allow is True  # 9 <= 10
    assert cap(_req(spend=3.0)).remaining_usd == pytest.approx(7.0)


def test_credit_cap_queries_calendar_month_start():
    P.credit_cap(10.0)(_req(spend=0.0)).allow  # trigger the query
    req = _req(spend=0.0)
    P.credit_cap(10.0)(req)
    assert req.ledger.since_seen[-1] == datetime(2026, 8, 1, 0, 0, tzinfo=timezone.utc)


def test_rolling_window_cap():
    cap = P.rolling_window_cap(5.0, window=timedelta(days=1))
    assert cap(_req(spend=4.0)).allow is True
    assert cap(_req(spend=5.0)).allow is False
    req = _req(spend=0.0)
    cap(req)
    assert req.ledger.since_seen[-1] == NOW - timedelta(days=1)  # sliding, not calendar


def test_per_call_cap_needs_estimate():
    cap = P.per_call_cap(2.0)
    assert cap(_req(proposed=3.0)).allow is False
    assert cap(_req(proposed=1.5)).allow is True
    assert cap(_req(proposed=None)).allow is True  # nothing to compare -> allow


def test_rolling_window_calls_asks_for_the_trailing_window():
    cap = P.rolling_window_calls(3, window=timedelta(minutes=10))
    assert cap(_req(count=2)).allow is True
    assert cap(_req(count=3)).allow is False
    req = _req(count=0)
    cap(req)
    assert req.ledger.since_seen[-1] == NOW - timedelta(minutes=10)


@pytest.mark.parametrize(
    "kw",
    [dict(max_calls=-1, window=timedelta(1)), dict(max_calls=1, window=timedelta(0))],
)
def test_rolling_window_calls_validates(kw):
    with pytest.raises(ValueError):
        P.rolling_window_calls(**kw)


def test_rolling_window_calls_with_a_real_ledger_and_a_fake_clock():
    from enlace_metering import UsageLedger

    ledger = UsageLedger({})
    cap = P.rolling_window_calls(2, window=timedelta(minutes=10))

    def call(at, principal="u@x.com"):
        req = P.GateRequest(principal=principal, ledger=ledger, now=at, tool="t")
        decision = cap(req)
        if decision.allow:  # the middleware records a row once a call is allowed
            ledger.record(
                {
                    "id": f"{at.isoformat()}-{principal}",
                    "principal": principal,
                    "month": at.strftime("%Y-%m"),
                    "ts": at.isoformat(),
                    "tool": "t",
                }
            )
        return decision.allow

    t0 = NOW
    assert call(t0) and call(t0 + timedelta(minutes=1))
    assert not call(t0 + timedelta(minutes=2))  # 2 in the window
    assert call(t0 + timedelta(minutes=2), principal="other@x.com")  # per principal
    assert call(t0 + timedelta(minutes=10, seconds=1))  # the first left the window
    assert not call(t0 + timedelta(minutes=10, seconds=2))


def test_call_count_cap():
    cap = P.call_count_cap(3, period="day")
    assert cap(_req(count=2)).allow is True
    assert cap(_req(count=3)).allow is False


def test_balance_gate():
    empty = P.balance_gate(lambda p: 0.0)
    assert empty(_req()).allow is False
    funded = P.balance_gate(lambda p: 5.0)
    assert funded(_req(proposed=3.0)).allow is True
    assert funded(_req(proposed=10.0)).allow is False  # can't cover


def test_per_principal_routing_and_deny_by_default():
    pol = P.per_principal({"Owner@X.com": P.unlimited()}, default=P.credit_cap(1.0))
    assert (
        pol(_req(principal="owner@x.com", spend=1e6)).allow is True
    )  # owner, case-insensitive
    assert pol(_req(principal="other@x.com", spend=5.0)).allow is False  # default cap
    no_default = P.per_principal({"owner@x.com": P.unlimited()})
    assert (
        no_default(_req(principal="stranger@x.com")).allow is False
    )  # deny-by-default


def test_require_all_first_denial_wins():
    pol = P.require_all(P.per_call_cap(2.0), P.credit_cap(20.0))
    assert pol(_req(proposed=3.0, spend=0.0)).allow is False  # per-call denies first
    assert pol(_req(proposed=1.0, spend=25.0)).allow is False  # credit denies
    assert pol(_req(proposed=1.0, spend=5.0)).allow is True  # both ok
    assert P.require_all()(_req()).allow is True  # vacuous


def test_period_start_boundaries():
    assert P._period_start(NOW, "month") == datetime(2026, 8, 1, tzinfo=timezone.utc)
    assert P._period_start(NOW, "day") == datetime(2026, 8, 15, tzinfo=timezone.utc)
    assert P._period_start(NOW, "hour") == datetime(
        2026, 8, 15, 12, tzinfo=timezone.utc
    )
    # 2026-08-15 is a Saturday -> week (Mon) start is 2026-08-10
    assert P._period_start(NOW, "week") == datetime(2026, 8, 10, tzinfo=timezone.utc)
    with pytest.raises(ValueError):
        P._period_start(NOW, "fortnight")


def test_decision_is_truthy():
    assert bool(P.Decision(True)) is True and bool(P.Decision(False)) is False


class _LowerBoundUsage:
    """A UsageQuery that honours ``lower_bound_at_proposed`` with preset sums."""

    def __init__(self, plain, at_proposed):
        self.plain, self.at_proposed = plain, at_proposed

    def spend_since(self, principal, since, *, lower_bound_at_proposed=False):
        return self.at_proposed if lower_bound_at_proposed else self.plain

    def count_since(self, principal, since):
        return 0


def _lb_req(ledger):
    return P.GateRequest(principal="u@x.com", ledger=ledger, now=NOW)


@pytest.mark.parametrize(
    "make",
    [
        lambda **kw: P.credit_cap(10.0, **kw),
        lambda **kw: P.rolling_window_cap(10.0, window=timedelta(days=1), **kw),
    ],
)
def test_lower_bound_option_is_opt_in_and_changes_the_verdict(make):
    usage = _LowerBoundUsage(plain=4.0, at_proposed=12.0)
    assert make()(_lb_req(usage)).allow is True  # default: unchanged
    assert make(lower_bound_at_proposed=True)(_lb_req(usage)).allow is False


def test_a_two_argument_usage_query_still_works_by_default():
    # FakeUsage.spend_since has no lower_bound_at_proposed keyword: only opting in needs it.
    req = _req(spend=4.0)
    assert P.credit_cap(10.0)(req).allow is True
    with pytest.raises(TypeError):
        P.credit_cap(10.0, lower_bound_at_proposed=True)(req)


@pytest.mark.parametrize(
    "policy", [P.credit_cap(1.0), P.rolling_window_cap(1.0, window=timedelta(days=1))]
)
def test_a_call_dearer_than_the_whole_cap_is_told_so(policy):
    """Trying again later would not help, which is what ``call_too_large`` says."""
    for spend, proposed, too_large in (
        (0, 1.5, True),
        (0.8, 0.5, False),
        (1, 0, False),
    ):
        decision = policy(_req(spend=spend, proposed=proposed))
        assert (decision.allow, decision.call_too_large) == (False, too_large)
    assert policy(_req(spend=0, proposed=1.0)).allow


def test_per_page_counts_each_pages_calls_by_itself():
    from enlace_metering.ledger import UsageLedger

    ledger = UsageLedger({})
    rows = [("a", 2.0), ("a", 1.0), ("b", 0.5), (None, 4.0)]
    for n, (page, cost) in enumerate(rows):
        row = {"principal": "ann", "month": "2026-08", "id": str(n)}
        ledger.record(
            {**row, "ts": NOW.isoformat(), "cost_usd": cost, "origin": page}
            if page
            else {**row, "ts": NOW.isoformat(), "cost_usd": cost}
        )

    def ask(policy, origin, who="ann"):
        return policy(P.GateRequest(who, ledger, NOW, 0.5, origin=origin)).allow

    money = P.per_page(P.credit_cap(3.0))
    calls = P.per_page(P.rolling_window_calls(2, window=timedelta(hours=1)))
    for policy in (money, calls):
        assert not ask(policy, "a") and ask(policy, "b") and ask(policy, "new")
        assert not ask(policy, None)  # from no page: all of theirs
        assert ask(policy, "a", who="bob")
    assert not ask(P.credit_cap(3.0), "new")
    assert ask(P.per_page(P.require_all(P.unlimited(), money)), "b")  # one in another

    # What a policy asks for is asked of the page's calls too.
    unknown = {"cost_is_lower_bound": True, "proposed_cost_usd": 2.0, "origin": "b"}
    row = {"principal": "ann", "month": "2026-08", "id": "u", "ts": NOW.isoformat()}
    ledger.record({**row, "status": "error", "cost_usd": 0.0, **unknown})
    assert ask(money, "b")
    assert not ask(P.per_page(P.credit_cap(2.9, lower_bound_at_proposed=True)), "b")
    assert ask(P.per_page(P.credit_cap(3.1, lower_bound_at_proposed=True)), "b")


@pytest.mark.parametrize(
    "make",
    [
        lambda **kw: P.credit_cap(3.0, **kw),
        lambda **kw: P.rolling_window_cap(3.0, window=timedelta(days=1), **kw),
    ],
)
def test_calls_under_way_count_in_a_cap_only_when_asked_for(make):
    from enlace_metering.ledger import UsageLedger

    assert make()(_req(spend=2.0)).allow  # a query object that knows no option
    ledger = UsageLedger({})
    row = {"principal": "ann", "month": "2026-08", "ts": NOW.isoformat()}
    under_way = {"status": "started", "proposed_cost_usd": 2.5, "origin": "a"}
    ledger.record({**row, "id": "1", **under_way})
    ended = {"status": "error", "cost_usd": 0.0, "cost_is_lower_bound": True}
    ledger.record({**row, "id": "2", "proposed_cost_usd": 0.4, **ended})

    def ask(policy, proposed, origin=None):
        return policy(P.GateRequest("ann", ledger, NOW, proposed, origin=origin))

    assert ask(make(), 3.0).remaining_usd == 3.0
    assert "under way" not in ask(make(), 3.1).reason
    counting = make(started_at_proposed=True)
    assert ask(counting, 0.5).allow and not ask(counting, 0.6).allow
    both = make(started_at_proposed=True, lower_bound_at_proposed=True)
    assert ask(both, 0.1).allow and not ask(both, 0.2).allow
    page = P.per_page(counting)
    assert not ask(page, 0.6, origin="a").allow and ask(page, 3.0, origin="b").allow
