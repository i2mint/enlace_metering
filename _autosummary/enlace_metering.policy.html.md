# enlace_metering.policy

Access-gating policies — the *enforcement* half of metering (deny before spend).

Usage-based systems separate **enforcement** (may this call proceed?) from
**billing/recording** (what did it cost?). The gate runs *before* the ledger ever
sees the event: entitlement/quota checks are a distinct layer from the meter that
records spend (see the package README for the research + sources). This module is
that gate — and it is a **strategy**: whether to let a principal use a resource is a
pure function `GatePolicy = (GateRequest) -> Decision` that a host plugs in, with a
library of parameterized constructors for the common credit-based formulas.

Everything here is **pure + dependency-free** (no fastmcp, no storage engine): a
policy reads usage through the small [`UsageQuery`](#enlace_metering.policy.UsageQuery) protocol (which
[`UsageLedger`](enlace_metering.ledger.html.md#enlace_metering.ledger.UsageLedger) implements) and returns a
[`Decision`](#enlace_metering.policy.Decision). That keeps the formulas unit-testable against a dict and reusable
outside any connector.

Progressive disclosure: default to [`unlimited()`](#enlace_metering.policy.unlimited) or a single
[`credit_cap()`](#enlace_metering.policy.credit_cap); compose with [`require_all()`](#enlace_metering.policy.require_all) / [`per_principal()`](#enlace_metering.policy.per_principal) for
tiered plans (e.g. the owner unlimited, everyone else a monthly cap).

### Module Attributes

| [`GatePolicy`](#enlace_metering.policy.GatePolicy)   | decide whether `request` may proceed.   |
|---------------------------------------------------------------|-----------------------------------------|

### Functions

| [`unlimited`](#enlace_metering.policy.unlimited)()                                   | Always allow — the meter still records, but nothing is gated (e.g. the owner).                                                                                                      |
|------------------------------------------------------------------------------------------------|-------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| [`credit_cap`](#enlace_metering.policy.credit_cap)(usd_per_period, \*[, period, ...]) | Deny once spend in the current calendar `period` reaches `usd_per_period`.                                                                                                          |
| [`rolling_window_cap`](#enlace_metering.policy.rolling_window_cap)(usd, \*, window[, ...])    | Deny once spend in the trailing `window` reaches `usd`.                                                                                                                             |
| [`per_call_cap`](#enlace_metering.policy.per_call_cap)(usd)                             | Deny a single call whose *estimated* cost exceeds `usd`.                                                                                                                            |
| [`call_count_cap`](#enlace_metering.policy.call_count_cap)(max_calls, \*[, period])       | Deny once the principal has made `max_calls` in the current calendar `period`.                                                                                                      |
| [`rolling_window_calls`](#enlace_metering.policy.rolling_window_calls)(max_calls, \*, window)   | Deny once the principal has made `max_calls` calls in the trailing `window`.                                                                                                        |
| [`balance_gate`](#enlace_metering.policy.balance_gate)(get_balance)                     | Deny when a principal's prepaid balance can't cover the call.                                                                                                                       |
| [`per_principal`](#enlace_metering.policy.per_principal)(policies, \*[, default])        | Route to a per-principal policy (tiered plans): `{email: policy, ...}`.                                                                                                             |
| [`per_group`](#enlace_metering.policy.per_group)(policies, \*[, default])            | Route by the groups that the host puts a person in: `{group: policy, ...}`.                                                                                                         |
| [`total_cap`](#enlace_metering.policy.total_cap)(usd_per_period, \*[, period])       | Deny everybody once all that everybody spent in the current calendar `period` reaches `usd_per_period`: the most that this ledger lets in, by the prices and estimates it is given. |
| [`only_while`](#enlace_metering.policy.only_while)(is_on)                             | A switch: allow only while `is_on()` answers exactly `True`.                                                                                                                        |
| [`per_page`](#enlace_metering.policy.per_page)(policy)                              | *policy* for each page by itself: it sees only what was used from the page's origin.                                                                                                |
| [`require_all`](#enlace_metering.policy.require_all)(\*policies)                       | Allow only if every policy allows; first denial wins (AND / most-restrictive).                                                                                                      |

### Classes

| [`UsageQuery`](#enlace_metering.policy.UsageQuery)(\*args, \*\*kwargs)                | The read side a policy needs: a principal's spend / call-count since a time.   |
|------------------------------------------------------------------------------------------------|--------------------------------------------------------------------------------|
| [`Decision`](#enlace_metering.policy.Decision)(allow[, reason, remaining_usd, ...]) | A gate outcome.                                                                |
| [`GateRequest`](#enlace_metering.policy.GateRequest)(principal, ledger, now[, ...])    | Everything a policy needs to decide one call.                                  |

### *class* enlace_metering.policy.Decision(allow, reason='', remaining_usd=None, call_too_large=False, no_credit=False, closed=False)

Bases: [`object`](https://docs.python.org/3/builtins/functions.html#object)

A gate outcome. `allow` is the verdict; `reason` is a human-facing
explanation (surfaced to the caller on denial, and useful as a remaining-budget
note on approval). `remaining_usd` is set by cap policies when meaningful,
`call_too_large` by one that will refuse this call whenever it is made,
`no_credit` by one that will refuse it until credit is bought, and `closed` by
one that refuses everybody ([`only_while()`](#enlace_metering.policy.only_while)).

### enlace_metering.policy.GatePolicy

decide whether `request` may proceed. Pure — no I/O beyond
the injected [`UsageQuery`](#enlace_metering.policy.UsageQuery). Host apps register one per connector (or per
principal via [`per_principal()`](#enlace_metering.policy.per_principal)).

* **Type:**
  A gating strategy

alias of `Callable`[[[`GateRequest`](#enlace_metering.policy.GateRequest)], [`Decision`](#enlace_metering.policy.Decision)]

### *class* enlace_metering.policy.GateRequest(principal, ledger, now, proposed_cost_usd=None, tool=None, origin=None, groups=frozenset({}))

Bases: [`object`](https://docs.python.org/3/builtins/functions.html#object)

Everything a policy needs to decide one call.

`ledger` is the usage read-side ([`UsageQuery`](#enlace_metering.policy.UsageQuery)); `now` is injected
(timezone-aware UTC) so policies are deterministic + testable; `proposed_cost_usd`
is this call’s *estimated* cost when the host can estimate it (else `None` — the
gate then blocks on already-accumulated usage, the “you’ve hit your limit” model);
`tool` is the operation name (for logging / per-tool policies); `origin` is the
page the call comes from, where there is one ([`per_page()`](#enlace_metering.policy.per_page)); `groups` are the
names of the groups that the host puts this person in ([`per_group()`](#enlace_metering.policy.per_group)).

### *class* enlace_metering.policy.UsageQuery(\*args, \*\*kwargs)

Bases: [`Protocol`](https://docs.python.org/3/library/typing.html#typing.Protocol)

The read side a policy needs: a principal’s spend / call-count since a time.

[`UsageLedger`](enlace_metering.ledger.html.md#enlace_metering.ledger.UsageLedger) implements this; a test can pass any
object with these two methods. `since` is timezone-aware UTC.

`lower_bound_at_proposed` asks `spend_since` to count rows flagged
`cost_is_lower_bound` at their call’s `proposed_cost_usd` instead of their
recorded figure; `started_at_proposed` asks the same for calls under way, whose
rows have no cost yet. Policies pass each **only when opted in**, so a query object
that knows neither (two positional arguments) keeps working.
[`prepaid_balance()`](enlace_metering.fuel.html.md#enlace_metering.fuel.prepaid_balance) always asks for the second, and
[`per_page()`](#enlace_metering.policy.per_page) for more (`origin`): they need a
[`UsageLedger`](enlace_metering.ledger.html.md#enlace_metering.ledger.UsageLedger).

### enlace_metering.policy.balance_gate(get_balance)

Deny when a principal’s prepaid balance can’t cover the call.

`get_balance(principal) -> remaining_usd` is host-supplied (a credit store).
Denies if the balance is non-positive, or (when estimable) below the call’s
`proposed_cost_usd`. This is the true prepaid-credits model — burn-down lives in
the host’s balance store; this only gates.

* **Return type:**
  [`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`GateRequest`](#enlace_metering.policy.GateRequest)], [`Decision`](#enlace_metering.policy.Decision)]

### enlace_metering.policy.call_count_cap(max_calls, `*`, period='day')

Deny once the principal has made `max_calls` in the current calendar `period`.

A count-based quota (no cost model needed) — useful for free/rate-limited tools.

* **Return type:**
  [`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`GateRequest`](#enlace_metering.policy.GateRequest)], [`Decision`](#enlace_metering.policy.Decision)]

### enlace_metering.policy.credit_cap(usd_per_period, `*`, period='month', lower_bound_at_proposed=False, started_at_proposed=False)

Deny once spend in the current calendar `period` reaches `usd_per_period`.

The prepaid-credit / metered-cap formula: a principal gets `usd_per_period` of
spend per calendar period (default monthly), resetting on the boundary. When the
host supplies `proposed_cost_usd` the check is forward-looking (deny a call that
*would* cross the cap); otherwise it denies the next call once already at/over the
cap (“you’ve hit your limit”).

`lower_bound_at_proposed=True` counts rows the meter flagged
`cost_is_lower_bound` (an errored or unmetered call, recorded at about 0) at
their call’s `proposed_cost_usd`, so the cap does not under-count them. Off by
default: the sum is unchanged.

`started_at_proposed=True` counts the calls under way at their
`proposed_cost_usd` too. **Without it, calls sent side by side are each checked
against the same sum, and can pass the cap together.** With it they cannot, within
one process, by more than their estimates were too low; a call without an estimate
counts once it has ended. A call belongs to the period in which it began. One whose
process was killed stays under way until
[`settle_abandoned()`](enlace_metering.fuel.html.md#enlace_metering.fuel.settle_abandoned) writes it off. Off by default.

```pycon
>>> from datetime import timezone
>>> from enlace_metering.ledger import UsageLedger
>>> now, ledger = datetime(2026, 1, 2, tzinfo=timezone.utc), UsageLedger({})
>>> row = {"principal": "ann", "month": "2026-01", "ts": now.isoformat()}
>>> _ = ledger.record({**row, "id": "1", "status": "started", "proposed_cost_usd": 4})
>>> request = GateRequest("ann", ledger, now, proposed_cost_usd=2)
>>> credit_cap(5)(request).allow
True
>>> credit_cap(5, started_at_proposed=True)(request).reason
'monthly credit cap of $5.00 reached (spent $4.00 this month, calls under way included)'
```

* **Return type:**
  [`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`GateRequest`](#enlace_metering.policy.GateRequest)], [`Decision`](#enlace_metering.policy.Decision)]

### enlace_metering.policy.only_while(is_on)

A switch: allow only while `is_on()` answers exactly `True`.

An error, `None` or any other answer is off. So let it look for something that says
*serve*, not for something that says *stop*: `only_while(Path("serving").exists)`
is off when the file, its folder or its disk is gone. To stop every route at once,
give it to the ledger: `UsageLedger(store, overall=require_all(only_while(is_on),
total_cap(50)))`. It is asked for each call, and must answer at once: others wait
for it. A call that is under way goes on to its end.

```pycon
>>> only_while(lambda: True)(None).allow, only_while(lambda: "yes")(None).allow
(True, False)
```

* **Return type:**
  [`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`GateRequest`](#enlace_metering.policy.GateRequest)], [`Decision`](#enlace_metering.policy.Decision)]

### enlace_metering.policy.per_call_cap(usd)

Deny a single call whose *estimated* cost exceeds `usd`.

Needs `proposed_cost_usd` (the host must estimate); a call with no estimate is
allowed (nothing to compare). Pair with a period cap via [`require_all()`](#enlace_metering.policy.require_all) to
bound both the per-call blast radius and the cumulative spend.

* **Return type:**
  [`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`GateRequest`](#enlace_metering.policy.GateRequest)], [`Decision`](#enlace_metering.policy.Decision)]

### enlace_metering.policy.per_group(policies, `*`, default=None)

Route by the groups that the host puts a person in: `{group: policy, ...}`.

The **first** group of *policies* that the person is in decides, so write the most
generous one first. Each person is held to it alone: it is no budget that a group
shares. `default` handles a person in none of them; without one, they are
**denied**, and so is everybody when nothing says who is in which group.

```pycon
>>> policy = per_group({"staff": unlimited(), "friends": per_call_cap(1)})
>>> def may(*groups):
...     request = GateRequest("ann", None, None, 2.0, groups=groups)
...     return policy(request).allow
>>> may("friends", "staff"), may("friends"), may("others"), may()
(True, False, False, False)
```

* **Return type:**
  [`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`GateRequest`](#enlace_metering.policy.GateRequest)], [`Decision`](#enlace_metering.policy.Decision)]

### enlace_metering.policy.per_page(policy)

*policy* for each page by itself: it sees only what was used from the page’s origin.

So one site cannot use up what a person has for all of them:
`require_all(balance_gate(left), per_page(credit_cap(1, period="day")))`. A call that
comes from no page (an MCP tool) is held against all that the person used.

A balance is not usage, and is the same for every page.

* **Return type:**
  [`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`GateRequest`](#enlace_metering.policy.GateRequest)], [`Decision`](#enlace_metering.policy.Decision)]

### enlace_metering.policy.per_principal(policies, `*`, default=None)

Route to a per-principal policy (tiered plans): `{email: policy, ...}`.

`default` handles principals not in the map (e.g. owner unlimited, everyone else
a cap: `per_principal({owner: unlimited()}, default=credit_cap(10))`). With no
`default`, an unlisted principal is **denied** (deny-by-default).

* **Return type:**
  [`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`GateRequest`](#enlace_metering.policy.GateRequest)], [`Decision`](#enlace_metering.policy.Decision)]

### enlace_metering.policy.require_all(\*policies)

Allow only if every policy allows; first denial wins (AND / most-restrictive).

E.g. `require_all(per_call_cap(2), credit_cap(20))` — bound both a single call
and the monthly total. With no policies, allows (vacuous truth).

* **Return type:**
  [`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`GateRequest`](#enlace_metering.policy.GateRequest)], [`Decision`](#enlace_metering.policy.Decision)]

### enlace_metering.policy.rolling_window_calls(max_calls, `*`, window)

Deny once the principal has made `max_calls` calls in the trailing `window`.

The sliding-window cousin of [`call_count_cap()`](#enlace_metering.policy.call_count_cap) (N checks per 10 minutes
rather than per calendar day), and the call-count cousin of
[`rolling_window_cap()`](#enlace_metering.policy.rolling_window_cap). It counts the principal’s ledger rows, so it holds
across processes that share the ledger, needs no cost model, and suits free
tools: pair it with `metered_tools` or `is_free_call` as needed. The call
being gated is not yet in the ledger, so `max_calls` calls are allowed and
the next is refused until the oldest leaves the window.

* **Return type:**
  [`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`GateRequest`](#enlace_metering.policy.GateRequest)], [`Decision`](#enlace_metering.policy.Decision)]

### enlace_metering.policy.rolling_window_cap(usd, `*`, window, lower_bound_at_proposed=False, started_at_proposed=False)

Deny once spend in the trailing `window` reaches `usd`.

A sliding window (e.g. `$5` per rolling 24h) rather than a calendar reset —
smoother rate control. Forward-looking when `proposed_cost_usd` is given.

`lower_bound_at_proposed=True` counts rows the meter flagged
`cost_is_lower_bound` (an errored or unmetered call, recorded at about 0) at
their call’s `proposed_cost_usd`, so the cap does not under-count them. Off by
default: the sum is unchanged. `started_at_proposed=True` counts the calls under
way so too, as in [`credit_cap()`](#enlace_metering.policy.credit_cap); a call belongs to the moment it began, so let
`window` be longer than the longest call.

* **Return type:**
  [`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`GateRequest`](#enlace_metering.policy.GateRequest)], [`Decision`](#enlace_metering.policy.Decision)]

### enlace_metering.policy.total_cap(usd_per_period, `*`, period='month')

Deny everybody once all that everybody spent in the current calendar `period`
reaches `usd_per_period`: the most that this ledger lets in, by the prices and
estimates it is given. (Set a limit at the provider too, if it has one.)

Give it to the ledger, not to a route: `UsageLedger(store, overall=total_cap(50))`.
There it is checked and the call written as one step, whoever calls; as a route’s
policy, the calls of two people could pass it together. Calls under way count at
their estimate, and one whose cost is not known at the most it can have cost, also
once it was written off. A person’s own cap counts the same way only with
`lower_bound_at_proposed=True`: without it, somebody whose calls keep breaking off
pays little, and can use this up for everybody. The refusal says nothing of what
others spent.

It needs a [`UsageLedger`](enlace_metering.ledger.html.md#enlace_metering.ledger.UsageLedger), which lists all its rows for
each call: give it `remember_settled=True`.

* **Return type:**
  [`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`GateRequest`](#enlace_metering.policy.GateRequest)], [`Decision`](#enlace_metering.policy.Decision)]

### enlace_metering.policy.unlimited()

Always allow — the meter still records, but nothing is gated (e.g. the owner).

* **Return type:**
  [`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`GateRequest`](#enlace_metering.policy.GateRequest)], [`Decision`](#enlace_metering.policy.Decision)]
