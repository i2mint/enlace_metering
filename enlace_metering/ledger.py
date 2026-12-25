"""Durable usage ledger — the *recording* half of metering.

Records one entry per metered call into an injected ``MutableMapping`` (a ``dol``
file store in prod — which grows to ``s3dol`` / ``sqldol`` untouched; a plain
``dict`` in tests), keyed ``{principal}/{YYYY-MM}/{id}.json`` so "what did X spend
this month" is a cheap subtree scan. Implements
:class:`enlace_metering.policy.UsageQuery` (``spend_since`` / ``count_since``) so
policies gate on real accumulated usage.

**Storage-agnostic** — any ``MutableMapping``; there is no ``dol`` dependency (the
store is dependency-injected). *Every* key component is traversal-checked, so neither
a hostile identity nor a hostile operation name can escape the ledger prefix.
"""

from __future__ import annotations

import logging
import math
import threading
import weakref
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Iterator, MutableMapping, Optional

_logger = logging.getLogger(__name__)


def safe_key_component(value: str, *, what: str = "key") -> str:
    """A traversal-safe key component: reject empty, separators, ``.``/``..``, NUL.

    The ledger key is ``{principal}/{month}/{id}.json``; every component is
    caller-influenced (the ``id`` embeds the tool name), so every component is
    checked. ``what`` names the component in the error message.
    """
    v = (value or "").strip()
    if not v or "/" in v or "\\" in v or v in (".", "..") or "\x00" in v:
        raise ValueError(f"unsafe {what} key: {value!r}")
    return v


def safe_principal(principal: str) -> str:
    """A traversal-safe, lowercased key component for a principal (email / ``sub``).

    Rejects empty, path-separator, ``.``/``..``, and NUL so a hostile identity can't
    escape its ledger prefix. Identity is case-insensitive (enlace_auth mints
    ``sub = email``), so this lowercases too.
    """
    return safe_key_component((principal or "").lower(), what="principal")


def _as_utc(dt: datetime) -> datetime:
    """Make ``dt`` timezone-aware, treating a naive value as UTC.

    The ledger's timestamps are UTC by construction (the middleware writes
    ``datetime.now(timezone.utc).isoformat()``), but an entry written by another
    producer — or a ``since`` passed by a host — may be naive. Normalizing here keeps
    the queries total: comparing a naive to an aware datetime raises ``TypeError``,
    which in a fail-closed middleware would turn one badly-stamped ledger row into a
    hard failure of every subsequent gated call.
    """
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)  # rows are filed by the month of UTC


def _money(value) -> Optional[float]:
    """*value* as a finite float amount, else ``None``. A NaN or inf row would poison
    the sum, and every cap compares against it (``nan >= cap`` is False forever); a
    bool is not money."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value) if math.isfinite(value) else None
    return None


def _entry_ts(entry: dict) -> Optional[datetime]:
    """Parse an entry's ISO ``ts`` to an aware datetime, or ``None`` if absent/bad.

    ``None`` is treated as "include" by the queries (conservative — a call with an
    unparseable timestamp still counts toward usage). A parsed-but-naive timestamp is
    read as UTC (see :func:`_as_utc`).
    """
    raw = entry.get("ts")
    if not isinstance(raw, str):
        return None
    try:
        return _as_utc(datetime.fromisoformat(raw))
    except (ValueError, OverflowError):
        return None


#: The ``error`` of a call that was settled because its process was thought dead.
ABANDONED = "abandoned"
#: What the queries read of a row.
_ASKED = (
    "ts",
    "status",
    "cost_usd",
    "cost_is_lower_bound",
    "proposed_cost_usd",
    "most_cost_usd",
    "origin",
)


def _spend(
    entries: Iterable[dict],
    since: datetime,
    *,
    lower_bound_at_proposed: bool,
    started_at_proposed: bool,
    written_off_too: bool = False,
) -> float:
    """The cost of the *entries* at/after *since* (:meth:`UsageLedger.spend_since`)."""
    total = 0.0
    for entry in entries:
        ts = _entry_ts(entry)
        if ts is not None and ts < since:
            continue
        cost, most = _money(entry.get("cost_usd")), None
        if started_at_proposed and entry.get("status") == "started":
            most = _money(entry.get("proposed_cost_usd"))
        elif (
            lower_bound_at_proposed
            and entry.get("cost_is_lower_bound") is True
            and (written_off_too or entry.get("error") != ABANDONED)
        ):
            most = _money(entry.get("most_cost_usd"))
            if most is None:
                most = _money(entry.get("proposed_cost_usd"))
        if most is not None:
            cost = max(most, 0.0) if cost is None else max(cost, most, 0.0)
        if cost is not None:
            total += cost
    return total


#: Held for a moment, to remember a row only if none was written since it was read.
_remembering = threading.Lock()


@dataclass(frozen=True)
class UsageLedger:
    """Append/overwrite usage ledger over an injected ``MutableMapping``.

    ``record`` writes one entry keyed ``{principal}/{month}/{id}.json``; the metering
    middleware calls it twice per call (write-ahead ``started`` then the ``done`` /
    ``error`` update) under the **same** ``id``, so the store ends with the final
    entry (its ``cost_usd`` is what ``spend_since`` sums). Entries need at least
    ``principal``, ``month`` (``YYYY-MM``), ``id``, and — for costed calls — ``ts``
    (ISO) and ``cost_usd``.

    With ``remember_settled=True``, a row that says ``done`` or ``error`` is read from the
    store once by this object, so that a question about thousands of rows lists their
    names and reads only the new ones (and those of calls given up for lost, which may
    end after all). Rows of other processes are seen as before. What is
    not seen is a settled row that something else than this object changes later: leave it
    off when you correct rows in place. A row that is removed counts no more, either way.
    It keeps some 500 bytes for each row it has read, until this object goes.

    ``keys_under`` lists the store's keys that start with ``{principal}/``, for a store
    that can do so without going through everybody's: ``UsageLedger(store,
    keys_under=store.keys_under)``. It must give the keys of *store* itself. A wrapper
    that changes the keys may pass on the listing of the store inside it, whose keys are
    others, and rows that are not seen are not counted: so it is never looked for on the
    store, and the first ``record`` raises when the listing does not have its row.

    ``overall`` is a policy that every call on this ledger is held to, whoever makes it
    and by whichever route, beside the policy of the route:
    ``UsageLedger(store, overall=total_cap(50))``. It is given here, once, so that no
    route can forget it. :mod:`~enlace_metering.admission` asks it, for the calls that
    come through this object: another ledger over the same store has none unless you
    give it one, and two store objects over the same files do not wait for each other.
    It is asked with the whole store held, so it must not wait for a person's rows
    (:func:`settle_abandoned <enlace_metering.fuel.settle_abandoned>` does), nor hang.
    """

    store: MutableMapping
    remember_settled: bool = False
    keys_under: Optional[Callable[[str], Iterable[str]]] = None
    overall: Optional[Callable[[Any], Any]] = None
    _settled: dict = field(default_factory=dict, init=False, repr=False, compare=False)
    _last_write: list = field(
        default_factory=lambda: [None], init=False, repr=False, compare=False
    )
    _listing_seen: list = field(
        default_factory=list, init=False, repr=False, compare=False
    )

    def record(self, entry: dict) -> str:
        principal = safe_principal(entry["principal"])
        month = safe_key_component(str(entry["month"]), what="month")
        entry_id = safe_key_component(str(entry["id"]), what="id")
        key = f"{principal}/{month}/{entry_id}.json"
        try:
            # A copy: what the caller does to its row next is not recorded yet.
            self.store[key] = dict(entry)
        finally:  # whatever the store has now, it is to be read again
            with _remembering:
                self._last_write[0] = object()
                self._settled.pop(key, None)
        if not self._listing_seen:
            if self.keys_under and key not in self.keys_under(f"{principal}/"):
                raise ValueError(
                    f"keys_under does not list {key!r}, which was just written: give "
                    "the listing of this very store, or none"
                )
            if self.overall and key not in list(self.store):
                raise ValueError(
                    f"the store does not list {key!r}, which was just written, so "
                    "nothing can be summed over everybody"
                )
            self._listing_seen.append(True)
        return key

    def _entry(self, key: str) -> dict:
        """The row under *key*, or what the queries need of it, remembered."""
        known = self._settled.get(key)
        if known is not None:
            return known
        last_write = self._last_write[0]
        entry = self.store[key]
        # An abandoned call may run in another process after all, and be settled again.
        if (
            self.remember_settled
            and entry.get("status") in ("done", "error")
            and entry.get("error") != ABANDONED
        ):
            with _remembering:
                if self._last_write[0] is last_write:  # else perhaps of this row
                    self._settled[key] = {k: entry[k] for k in _ASKED if k in entry}
        return entry

    def _entries_for(
        self,
        principal: str,
        *,
        since_month: Optional[str] = None,
        origin: Optional[str] = None,
    ) -> Iterator[dict]:
        """Yield a principal's entries (those of one *origin*, when given), pruning by
        month (``YYYY-MM`` string order) so a query scans only the relevant months, not
        the whole store."""
        prefix = safe_principal(principal) + "/"
        for key in list(self.keys_under(prefix) if self.keys_under else self.store):
            if not key.startswith(prefix):
                continue
            if since_month is not None:
                parts = key.split("/")
                if len(parts) >= 2 and parts[1] < since_month:
                    continue
            entry = self._entry(key)
            if origin is None or entry.get("origin") == origin:
                yield entry

    def _all_entries(self, *, since_month: str) -> Iterator[dict]:
        """Yield everybody's entries from *since_month* on. One that cannot be read is
        named in the log and stops the sum: a cap that skips a row is no cap."""
        for key in list(self.store):
            parts = key.split("/")
            if len(parts) != 3 or parts[1] < since_month:  # or no row of a ledger
                continue
            try:
                entry = self._entry(key)
                entry.get  # a row is a mapping
            except Exception:
                if key not in self.store:  # removed since it was listed
                    continue
                _logger.error("enlace_metering: cannot read the row %s", parts[2])
                raise
            yield entry

    def spend_of_all_since(
        self,
        since: datetime,
        *,
        lower_bound_at_proposed: bool = False,
        started_at_proposed: bool = False,
    ) -> float:
        """What :meth:`spend_since` says, of everybody together. One difference: with
        ``lower_bound_at_proposed`` a call that was written off still counts at its
        estimate, since the provider may have billed it.

        It lists the names of all rows, and reads those since *since*: give the ledger
        ``remember_settled=True`` to read each settled one once.
        """
        since = _as_utc(since)
        return _spend(
            self._all_entries(since_month=since.strftime("%Y-%m")),
            since,
            lower_bound_at_proposed=lower_bound_at_proposed,
            started_at_proposed=started_at_proposed,
            written_off_too=True,
        )

    def spend_since(
        self,
        principal: str,
        since: datetime,
        *,
        lower_bound_at_proposed: bool = False,
        started_at_proposed: bool = False,
        origin: Optional[str] = None,
    ) -> float:
        """Total ``cost_usd`` across the principal's entries at/after ``since``.

        A row flagged ``cost_is_lower_bound`` (an errored or unmetered call whose real
        cost is unknown) counts at its recorded ``cost_usd`` (often 0.0 or ``None``),
        so a cap under-counts it. With ``lower_bound_at_proposed=True`` such a row
        counts at ``max(recorded cost, proposed_cost_usd)`` when the call carried a
        finite ``proposed_cost_usd`` estimate, unless it was written off
        (:func:`~enlace_metering.fuel.settle_abandoned`). With ``started_at_proposed=True`` so does
        a call under way (``status`` is ``"started"``), whose row has no cost yet. An
        estimate below nothing counts as nothing. A row that says what it can have cost
        at most, now that it has ended (``most_cost_usd``), counts at that instead of at
        its estimate. With ``origin``, only calls made from
        that page's origin count. The defaults leave the sum unchanged.
        """
        since = _as_utc(since)
        entries = self._entries_for(
            principal, since_month=since.strftime("%Y-%m"), origin=origin
        )
        return _spend(
            entries,
            since,
            lower_bound_at_proposed=lower_bound_at_proposed,
            started_at_proposed=started_at_proposed,
        )

    def count_since(
        self, principal: str, since: datetime, *, origin: Optional[str] = None
    ) -> int:
        """Number of the principal's entries at/after ``since`` (from ``origin``)."""
        since = _as_utc(since)
        since_month = since.strftime("%Y-%m")
        n = 0
        for entry in self._entries_for(
            principal, since_month=since_month, origin=origin
        ):
            ts = _entry_ts(entry)
            if ts is None or ts >= since:
                n += 1
        return n


__all__ = ["UsageLedger", "safe_principal", "safe_key_component"]


_locks: "weakref.WeakValueDictionary" = weakref.WeakValueDictionary()
_finding_a_lock = threading.Lock()


def lock_of(ledger: UsageLedger, principal: str) -> threading.RLock:
    """The lock on the rows of *principal*, the same for whoever asks on this store in
    this process: with it, a check and the row it lets in are one step, for tools and AI
    calls alike. Its holder may need the event loop (a balance that asks an async client),
    so never block the loop on it: try, and sleep in between."""
    return _lock(ledger, str(principal).lower())


def _lock(ledger: UsageLedger, whose: str) -> threading.RLock:
    store = getattr(ledger, "store", ledger)
    with _finding_a_lock:
        return _locks.setdefault((id(store), whose), threading.RLock())


@contextmanager
def one_at_a_time(ledger: UsageLedger, principal: str) -> Iterator[None]:
    """Hold :func:`lock_of`, waiting for it: from a worker thread only."""
    with lock_of(ledger, principal):
        yield


@contextmanager
def writing(ledger: UsageLedger, principal: str) -> Iterator[None]:
    """:func:`one_at_a_time`, for whoever writes a row: with an ``overall`` policy, the
    whole store is held as well, after the person, so that nobody sums everybody's rows
    while one is being replaced."""
    with one_at_a_time(ledger, principal):
        if getattr(ledger, "overall", None) is None:
            yield
        else:
            with _lock(ledger, "/"):  # which no person can be called
                yield
