"""Letting a call in, and closing its row: what every route that spends has in common.

:func:`admit` asks the policy and writes the call's row, at the most it can cost, as one
step; :func:`settle` replaces that row with what became of the call. Neither knows what
the call is: a prompt, a chat, or a slice of time. They speak of rows and dollars.

Two locks, always in this order: the one on the person's rows, for what the policy asks
about that person; then, when the ledger has an ``overall`` policy, the one on the whole
store, for that policy and the writing. So the calls of two people cannot pass a cap over
everybody together, and nobody waits for the balance of somebody else.

Both wait for their locks: from a worker thread only, never on an event loop.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Collection

from .ledger import UsageLedger, _money, one_at_a_time, writing
from .policy import Decision, GatePolicy, GateRequest


class NotAdmitted(Exception):
    """A call that a policy refused, with its *decision*."""

    def __init__(self, decision: Decision):
        self.decision = decision
        super().__init__(decision.reason)


def _ask(policy: GatePolicy, request: GateRequest) -> None:
    decision = policy(request)
    if not isinstance(decision, Decision):  # a forgotten return is no yes
        raise TypeError("a policy gives a Decision")
    if not decision.allow:
        raise NotAdmitted(decision)


def _checked_amount(value: Any, *, what: str) -> float:
    """*value*, if it is money that a cap can count."""
    amount = _money(value)
    if amount is None or amount < 0:
        raise ValueError(f"{what} is no amount")
    return amount


def admit(
    ledger: UsageLedger,
    policy: GatePolicy,
    row: dict,
    *,
    now: datetime,
    groups: Collection[str] = frozenset(),
) -> dict:
    """Write *row* as a call that starts, if *policy* and the ledger's ``overall`` allow
    it, and give it back as written; else raise :class:`NotAdmitted`.

    *row* is a ledger entry whose ``proposed_cost_usd`` is the most the call can cost. It
    is written at that cost. Whatever goes wrong on the way is raised, and nothing may run
    then: a call that cannot be written down is not made.

    >>> from datetime import timezone
    >>> from enlace_metering.policy import credit_cap, total_cap
    >>> now = datetime(2026, 1, 2, tzinfo=timezone.utc)
    >>> ledger = UsageLedger({}, overall=total_cap(5))
    >>> def call(who, n):
    ...     return {"principal": who, "month": "2026-01", "id": n, "tool": "chat",
    ...             "ts": now.isoformat(), "proposed_cost_usd": 3.0}
    >>> row = admit(ledger, credit_cap(4), call("ann", "1"), now=now)
    >>> row["status"], row["cost_usd"]
    ('started', 3.0)
    >>> admit(ledger, credit_cap(4), call("bob", "2"), now=now)
    Traceback (most recent call last):
      ...
    enlace_metering.admission.NotAdmitted: the monthly limit of this service is reached
    >>> _ = settle(ledger, row, {"status": "done", "cost_usd": 0.5})
    >>> _ = admit(ledger, credit_cap(4), call("bob", "2"), now=now)
    """
    if policy is None:
        raise TypeError("a call needs a policy: unlimited() to only record")
    most = _checked_amount(row["proposed_cost_usd"], what="the most a call can cost")
    overall = getattr(ledger, "overall", None)
    request = GateRequest(
        principal=row["principal"],
        ledger=ledger,
        now=now,
        proposed_cost_usd=most,
        tool=row.get("tool"),
        origin=row.get("origin"),
        groups=groups,
    )
    row = {**row, "status": "started", "cost_usd": most}
    with one_at_a_time(ledger, row["principal"]):
        _ask(policy, request)
        with writing(ledger, row["principal"]):
            if overall is not None:
                _ask(overall, request)
            try:
                ledger.record(row)
            except Exception:  # it may be there all the same: no call will run
                never = {"status": "error", "error": "unwritten", "cost_usd": 0.0}
                ledger.record({**row, **never})
                raise
    return row


def settle(ledger: UsageLedger, row: dict, fields: dict) -> dict:
    """Replace *row* by itself with *fields*: how the call ended, and its ``cost_usd``.

    When nobody can tell the cost to the last cent, say so (``cost_is_lower_bound``), and
    the most it can have been (``most_cost_usd``), which a cap over everybody counts.
    What is no amount is not written: the row then stays as it was, at the most."""
    row = {**row, **fields}
    _checked_amount(row["cost_usd"], what="the cost of a call")
    with writing(ledger, row["principal"]):
        ledger.record(row)
    return row


__all__ = ["NotAdmitted", "admit", "settle"]
