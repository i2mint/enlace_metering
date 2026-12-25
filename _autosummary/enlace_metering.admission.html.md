# enlace_metering.admission

Letting a call in, and closing its row: what every route that spends has in common.

[`admit()`](#enlace_metering.admission.admit) asks the policy and writes the call’s row, at the most it can cost, as one
step; [`settle()`](#enlace_metering.admission.settle) replaces that row with what became of the call. Neither knows what
the call is: a prompt, a chat, or a slice of time. They speak of rows and dollars.

Two locks, always in this order: the one on the person’s rows, for what the policy asks
about that person; then, when the ledger has an `overall` policy, the one on the whole
store, for that policy and the writing. So the calls of two people cannot pass a cap over
everybody together, and nobody waits for the balance of somebody else.

Both wait for their locks: from a worker thread only, never on an event loop.

### Functions

| [`admit`](#enlace_metering.admission.admit)(ledger, policy, row, \*, now[, groups])   | Write *row* as a call that starts, if *policy* and the ledger's `overall` allow it, and give it back as written; else raise [`NotAdmitted`](#enlace_metering.admission.NotAdmitted).   |
|--------------------------------------------------------------------------------------------------|---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| [`settle`](#enlace_metering.admission.settle)(ledger, row, fields)                     | Replace *row* by itself with *fields*: how the call ended, and its `cost_usd`.                                                                                                              |

### Exceptions

| [`NotAdmitted`](#enlace_metering.admission.NotAdmitted)(decision)   | A call that a policy refused, with its *decision*.   |
|--------------------------------------------------------------------------|------------------------------------------------------|

### *exception* enlace_metering.admission.NotAdmitted(decision)

Bases: [`Exception`](https://docs.python.org/3/builtins/exceptions.html#Exception)

A call that a policy refused, with its *decision*.

### enlace_metering.admission.admit(ledger, policy, row, `*`, now, groups=frozenset({}))

Write *row* as a call that starts, if *policy* and the ledger’s `overall` allow
it, and give it back as written; else raise [`NotAdmitted`](#enlace_metering.admission.NotAdmitted).

*row* is a ledger entry whose `proposed_cost_usd` is the most the call can cost. It
is written at that cost. Whatever goes wrong on the way is raised, and nothing may run
then: a call that cannot be written down is not made.

```pycon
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
```

* **Return type:**
  [`dict`](https://docs.python.org/3/builtins/stdtypes.html#dict)

### enlace_metering.admission.settle(ledger, row, fields)

Replace *row* by itself with *fields*: how the call ended, and its `cost_usd`.

When nobody can tell the cost to the last cent, say so (`cost_is_lower_bound`), and
the most it can have been (`most_cost_usd`), which a cap over everybody counts.
What is no amount is not written: the row then stays as it was, at the most.

* **Return type:**
  [`dict`](https://docs.python.org/3/builtins/stdtypes.html#dict)
