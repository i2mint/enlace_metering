"""Tests for the durable usage ledger (over a plain dict)."""

from datetime import datetime, timedelta, timezone

import pytest

from enlace_metering.ledger import (
    ABANDONED,
    UsageLedger,
    safe_key_component,
    safe_principal,
)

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
    got = led.spend_since(
        "o@x.com", NOW - timedelta(hours=1), lower_bound_at_proposed=True
    )
    assert got == pytest.approx(2.0)


class _Counting(dict):
    """A store that says which rows were read, and lists as a folder does."""

    def __init__(self):
        super().__init__()
        self.read = []

    def __getitem__(self, key):
        self.read.append(key.rsplit("/", 1)[-1])
        return dict(super().__getitem__(key))


SINCE = datetime(2026, 1, 1, tzinfo=timezone.utc)


def test_a_settled_row_is_read_once_and_the_sum_stays_right():
    store = _Counting()
    here, elsewhere = UsageLedger(store, remember_settled=True), UsageLedger(store)
    for n in range(3):
        here.record(_entry("ann", str(n), cost=1.0))
    here.record({**_entry("ann", "run", status="started"), "proposed_cost_usd": 4.0})

    def spent():
        store.read.clear()
        total = here.spend_since("ann", SINCE, started_at_proposed=True)
        assert total == elsewhere.spend_since("ann", SINCE, started_at_proposed=True)
        return total, sorted(store.read[: -len(store)])

    assert spent() == (7.0, ["0.json", "1.json", "2.json", "run.json"])
    assert spent() == (7.0, ["run.json"])  # its price is still to come
    elsewhere.record(_entry("ann", "run", cost=2.0, status="error"))
    elsewhere.record(_entry("ann", "new", cost=0.5))
    assert spent() == (5.5, ["new.json", "run.json"])
    assert spent() == (5.5, [])
    assert here.count_since("ann", SINCE) == 5
    here.record(_entry("ann", "0", cost=9.0))  # corrected through this ledger
    del store["ann/2026-08/1.json"]
    assert spent() == (12.5, ["0.json"])


def test_what_is_remembered_answers_every_question_alike():
    store = {}
    ledgers = [UsageLedger(store, remember_settled=on) for on in (True, False)]
    unknown = {"cost_is_lower_bound": True, "proposed_cost_usd": 3.0}
    ledgers[0].record({**_entry("ann", "1", cost=0.0, status="error"), **unknown})
    ledgers[0].record({**_entry("ann", "2", cost=1.0), "origin": "https://a.example"})
    ledgers[0].record({**_entry("ann", "3", cost=1.0), "ts": "?"})
    ledgers[0].record(_entry("ann", "4", cost=1.0, ts=NOW - timedelta(days=40)))
    for _ in range(2):
        for since in (SINCE, NOW - timedelta(hours=1), NOW + timedelta(hours=1)):
            for options in (
                {},
                {"lower_bound_at_proposed": True},
                {"origin": "https://a.example"},
            ):
                one, other = (x.spend_since("ann", since, **options) for x in ledgers)
                assert one == other
            one, other = (x.count_since("ann", since) for x in ledgers)
            assert one == other


def test_an_abandoned_call_that_ends_after_all_is_counted():
    store = {}
    ledger = UsageLedger(store, remember_settled=True)
    ledger.record({**_entry("ann", "1", cost=0.0, status="error"), "error": ABANDONED})
    assert ledger.spend_since("ann", SINCE) == 0
    UsageLedger(store).record(_entry("ann", "1", cost=2.0))  # its own process
    assert ledger.spend_since("ann", SINCE) == 2.0


def test_a_row_whose_write_failed_is_read_again():
    class Failing(dict):
        def __setitem__(self, key, value):
            super().__setitem__(key, value)
            if value["cost_usd"] == 2.0:
                raise OSError("written, and not known to be")

    ledger = UsageLedger(Failing(), remember_settled=True)
    ledger.record(_entry("ann", "1", cost=1.0))
    assert ledger.spend_since("ann", SINCE) == 1.0
    with pytest.raises(OSError):
        ledger.record(_entry("ann", "1", cost=2.0))
    assert ledger.spend_since("ann", SINCE) == 2.0


def test_the_listing_of_one_person_s_rows_is_given_never_guessed():
    class Wrapped(dict):
        """As a wrapper that passes on the ``keys_under`` of the store inside it."""

        def keys_under(self, prefix):
            return [f"ledger/{key}" for key in self]

    store = Wrapped()
    ledger = UsageLedger(store)
    ledger.record(_entry("Ann", "1", cost=1.0))
    ledger.record(_entry("bob", "1", cost=5.0))
    assert ledger.spend_since("ANN", SINCE) == 1.0

    asked = []

    def of_one(prefix):
        asked.append(prefix)
        return [key for key in store if key.startswith(prefix)]

    ledger = UsageLedger(store, keys_under=of_one)
    assert ledger.spend_since("ANN", SINCE) == 1.0 and asked == ["ann/"]


def test_a_listing_of_other_keys_is_refused_at_the_first_row():
    """Before any row that nobody would see could be spent past."""
    store = {}
    for listing in (
        lambda prefix: [f"ledger/{key}" for key in store],
        lambda prefix: [key.removeprefix(prefix) for key in store],
        lambda prefix: iter(()),
    ):
        ledger = UsageLedger(store, keys_under=listing)
        for _ in range(2):  # not only the first time
            with pytest.raises(ValueError, match="this very store"):
                ledger.record(_entry("ann", "1", cost=50.0))


def test_a_row_corrected_while_it_is_read_is_read_again():
    class Slow(dict):
        def __getitem__(self, key):
            old = super().__getitem__(key)
            if meanwhile:
                meanwhile.pop()()
            return old

    meanwhile = []
    ledger = UsageLedger(Slow(), remember_settled=True)
    ledger.record(_entry("ann", "1", cost=1.0))
    meanwhile.append(lambda: ledger.record(_entry("ann", "1", cost=2.0)))
    assert ledger.spend_since("ann", SINCE) == 1.0
    assert ledger.spend_since("ann", SINCE) == 2.0


def test_a_row_is_as_it_was_when_recorded():
    """A caller that changes its row and records it again never shows half of it."""
    store = {}
    writer, reader = UsageLedger(store), UsageLedger(store, remember_settled=True)
    row = _entry("ann", "1", cost=0.0, status="started")
    writer.record(row)
    row["status"] = "error"
    assert reader.spend_since("ann", SINCE) == 0
    row["cost_usd"] = 7.0
    writer.record(row)
    assert reader.spend_since("ann", SINCE) == 7.0
