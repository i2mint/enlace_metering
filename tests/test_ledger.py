"""Tests for the durable usage ledger (over a plain dict)."""

from datetime import datetime, timedelta, timezone

import pytest

from enlace_metering.ledger import UsageLedger, safe_key_component, safe_principal

NOW = datetime(2026, 8, 15, 12, 0, 0, tzinfo=timezone.utc)


def _entry(principal, eid, *, cost=None, ts=NOW, month=None, status="done"):
    return {
        "principal": principal,
        "id": eid,
        "month": month or ts.strftime("%Y-%m"),
        "ts": ts.isoformat(),
        "cost_usd": cost,
        "status": status,
    }


def test_record_keys_by_principal_month_id_and_overwrites():
    store = {}
    led = UsageLedger(store)
    key = led.record(_entry("U@X.com", "abc", cost=None, status="started"))
    assert key == "u@x.com/2026-08/abc.json"  # lowercased principal
    led.record(
        _entry("U@X.com", "abc", cost=1.5, status="done")
    )  # same id -> overwrite
    assert len(store) == 1
    assert store[key]["cost_usd"] == 1.5


def test_spend_since_sums_costs_in_window():
    store = {}
    led = UsageLedger(store)
    led.record(_entry("a@x.com", "1", cost=2.0, ts=NOW))
    led.record(_entry("a@x.com", "2", cost=3.0, ts=NOW - timedelta(hours=1)))
    led.record(
        _entry("a@x.com", "3", cost=5.0, ts=NOW - timedelta(days=40))
    )  # older month
    led.record(_entry("b@x.com", "4", cost=99.0, ts=NOW))  # other principal
    # this calendar month (from Aug 1): entries 1 + 2 = 5.0; entry 3 (June/July) excluded
    since_month = datetime(2026, 8, 1, tzinfo=timezone.utc)
    assert led.spend_since("a@x.com", since_month) == pytest.approx(5.0)
    # trailing 30 min: only entry 1
    assert led.spend_since("a@x.com", NOW - timedelta(minutes=30)) == pytest.approx(2.0)


def test_count_since_counts_entries():
    store = {}
    led = UsageLedger(store)
    led.record(_entry("a@x.com", "1", cost=None, ts=NOW))  # no cost still counts
    led.record(_entry("a@x.com", "2", cost=1.0, ts=NOW))
    assert led.count_since("a@x.com", datetime(2026, 8, 1, tzinfo=timezone.utc)) == 2


def test_month_pruning_skips_old_months():
    # An entry keyed to an older month must not be scanned when since is this month.
    store = {}
    led = UsageLedger(store)
    led.record(_entry("a@x.com", "old", cost=100.0, ts=NOW, month="2020-01"))
    assert led.spend_since("a@x.com", datetime(2026, 8, 1, tzinfo=timezone.utc)) == 0.0


def test_safe_principal_rejects_traversal():
    for bad in ("", "   ", "a/b", "..", ".", "a\\b", "x\x00y"):
        with pytest.raises(ValueError):
            safe_principal(bad)
    assert safe_principal("Owner@X.com") == "owner@x.com"


def test_record_rejects_traversal_in_id_and_month():
    # The entry id embeds the (client-supplied) tool name, so it is as
    # caller-influenced as the principal and must be traversal-checked too.
    store = {}
    led = UsageLedger(store)
    with pytest.raises(ValueError):
        led.record(_entry("a@x.com", "1-0-../../../etc/pwn"))
    with pytest.raises(ValueError):
        led.record(_entry("a@x.com", "ok", month="../.."))
    assert store == {}


def test_safe_key_component_preserves_case():
    # Unlike safe_principal, a generic component is not lowercased (ids are opaque).
    assert safe_key_component(" AbC ", what="id") == "AbC"
    with pytest.raises(ValueError):
        safe_key_component("a/b", what="id")


def test_naive_entry_timestamp_is_read_as_utc():
    # A ts written without an offset must not blow up the aware/naive comparison
    # (that would turn one bad row into a hard failure of every gated call).
    store = {}
    led = UsageLedger(store)
    entry = _entry("a@x.com", "naive", cost=1.5)
    entry["ts"] = NOW.replace(tzinfo=None).isoformat()  # "2026-08-15T12:00:00"
    led.record(entry)
    assert led.spend_since("a@x.com", NOW - timedelta(hours=1)) == pytest.approx(1.5)
    assert led.count_since("a@x.com", NOW - timedelta(hours=1)) == 1
    assert led.spend_since("a@x.com", NOW + timedelta(hours=1)) == 0.0


def test_naive_since_is_read_as_utc():
    store = {}
    led = UsageLedger(store)
    led.record(_entry("a@x.com", "1", cost=2.0))
    naive_since = (NOW - timedelta(hours=1)).replace(tzinfo=None)
    assert led.spend_since("a@x.com", naive_since) == pytest.approx(2.0)
    assert led.count_since("a@x.com", naive_since) == 1


def test_spend_since_ignores_non_finite_and_bool_costs():
    """One NaN row would make every later cap comparison False (cap disabled
    for the month); a bool is not money."""
    import math
    from datetime import datetime, timezone

    from enlace_metering import UsageLedger

    led = UsageLedger({})
    now = datetime.now(timezone.utc)
    for i, cost in enumerate([1.0, float("nan"), float("inf"), True, 0.5]):
        led.record(
            {
                "principal": "o@x.com",
                "id": f"r{i}",
                "month": now.strftime("%Y-%m"),
                "ts": now.isoformat(),
                "cost_usd": cost,
            }
        )
    spent = led.spend_since("o@x.com", now.replace(day=1, hour=0, minute=0))
    assert math.isfinite(spent) and spent == 1.5


def _lb_entry(eid, *, cost, proposed, lower_bound=True):
    e = _entry("o@x.com", eid, cost=cost)
    e["proposed_cost_usd"] = proposed
    if lower_bound:
        e["cost_is_lower_bound"] = True
    return e


def test_lower_bound_rows_count_at_proposed_only_when_opted_in():
    led = UsageLedger({})
    since = NOW - timedelta(hours=1)
    led.record(_lb_entry("a", cost=0.0, proposed=2.0))  # error row: recorded at 0
    led.record(_lb_entry("b", cost=None, proposed=1.5))  # unmetered: no cost at all
    led.record(_lb_entry("c", cost=3.0, proposed=1.0))  # known cost above the estimate
    led.record(_lb_entry("d", cost=0.5, proposed=None))  # no estimate: unchanged
    led.record(_lb_entry("e", cost=0.25, proposed=9.0, lower_bound=False))  # exact row
    assert led.spend_since("o@x.com", since) == pytest.approx(3.75)  # default
    got = led.spend_since("o@x.com", since, lower_bound_at_proposed=True)
    assert got == pytest.approx(2.0 + 1.5 + 3.0 + 0.5 + 0.25)


def test_lower_bound_ignores_a_non_finite_or_bool_proposed():
    led = UsageLedger({})
    led.record(_lb_entry("a", cost=1.0, proposed=float("nan")))
    led.record(_lb_entry("b", cost=1.0, proposed=True))
    got = led.spend_since("o@x.com", NOW - timedelta(hours=1), lower_bound_at_proposed=True)
    assert got == pytest.approx(2.0)
