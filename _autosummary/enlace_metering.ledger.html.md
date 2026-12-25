# enlace_metering.ledger

Durable usage ledger — the *recording* half of metering.

Records one entry per metered call into an injected `MutableMapping` (a `dol`
file store in prod — which grows to `s3dol` / `sqldol` untouched; a plain
`dict` in tests), keyed `{principal}/{YYYY-MM}/{id}.json` so “what did X spend
this month” is a cheap subtree scan. Implements
[`enlace_metering.policy.UsageQuery`](enlace_metering.policy.html.md#enlace_metering.policy.UsageQuery) (`spend_since` / `count_since`) so
policies gate on real accumulated usage.

**Storage-agnostic** — any `MutableMapping`; there is no `dol` dependency (the
store is dependency-injected). *Every* key component is traversal-checked, so neither
a hostile identity nor a hostile operation name can escape the ledger prefix.

### Functions

| [`safe_principal`](#enlace_metering.ledger.safe_principal)(principal)             | A traversal-safe, lowercased key component for a principal (email / `sub`).   |
|----------------------------------------------------------------------------------------|-------------------------------------------------------------------------------|
| [`safe_key_component`](#enlace_metering.ledger.safe_key_component)(value, \*[, what]) | A traversal-safe key component: reject empty, separators, `.`/`..`, NUL.      |

### Classes

| [`UsageLedger`](#enlace_metering.ledger.UsageLedger)(store[, remember_settled, ...])   | Append/overwrite usage ledger over an injected `MutableMapping`.   |
|------------------------------------------------------------------------------------------------|--------------------------------------------------------------------|

### *class* enlace_metering.ledger.UsageLedger(store, remember_settled=False, keys_under=None, overall=None)

Bases: [`object`](https://docs.python.org/3/builtins/functions.html#object)

Append/overwrite usage ledger over an injected `MutableMapping`.

`record` writes one entry keyed `{principal}/{month}/{id}.json`; the metering
middleware calls it twice per call (write-ahead `started` then the `done` /
`error` update) under the **same** `id`, so the store ends with the final
entry (its `cost_usd` is what `spend_since` sums). Entries need at least
`principal`, `month` (`YYYY-MM`), `id`, and — for costed calls — `ts`
(ISO) and `cost_usd`.

With `remember_settled=True`, a row that says `done` or `error` is read from the
store once by this object, so that a question about thousands of rows lists their
names and reads only the new ones (and those of calls given up for lost, which may
end after all). Rows of other processes are seen as before. What is
not seen is a settled row that something else than this object changes later: leave it
off when you correct rows in place. A row that is removed counts no more, either way.
It keeps some 500 bytes for each row it has read, until this object goes.

`keys_under` lists the store’s keys that start with `{principal}/`, for a store
that can do so without going through everybody’s: `UsageLedger(store,
keys_under=store.keys_under)`. It must give the keys of *store* itself. A wrapper
that changes the keys may pass on the listing of the store inside it, whose keys are
others, and rows that are not seen are not counted: so it is never looked for on the
store, and the first `record` raises when the listing does not have its row.

`overall` is a policy that every call on this ledger is held to, whoever makes it
and by whichever route, beside the policy of the route:
`UsageLedger(store, overall=total_cap(50))`. It is given here, once, so that no
route can forget it. [`admission`](enlace_metering.admission.html.md#module-enlace_metering.admission) asks it, for the calls that
come through this object: another ledger over the same store has none unless you
give it one, and two store objects over the same files do not wait for each other.
It is asked with the whole store held, so it must not wait for a person’s rows
([`settle_abandoned`](enlace_metering.fuel.html.md#enlace_metering.fuel.settle_abandoned) does), nor hang.

#### count_since(principal, since, `*`, origin=None)

Number of the principal’s entries at/after `since` (from `origin`).

* **Return type:**
  [`int`](https://docs.python.org/3/builtins/functions.html#int)

#### spend_of_all_since(since, `*`, lower_bound_at_proposed=False, started_at_proposed=False)

What [`spend_since()`](#enlace_metering.ledger.UsageLedger.spend_since) says, of everybody together. One difference: with
`lower_bound_at_proposed` a call that was written off still counts at its
estimate, since the provider may have billed it.

It lists the names of all rows, and reads those since *since*: give the ledger
`remember_settled=True` to read each settled one once.

* **Return type:**
  [`float`](https://docs.python.org/3/builtins/functions.html#float)

#### spend_since(principal, since, `*`, lower_bound_at_proposed=False, started_at_proposed=False, origin=None)

Total `cost_usd` across the principal’s entries at/after `since`.

A row flagged `cost_is_lower_bound` (an errored or unmetered call whose real
cost is unknown) counts at its recorded `cost_usd` (often 0.0 or `None`),
so a cap under-counts it. With `lower_bound_at_proposed=True` such a row
counts at `max(recorded cost, proposed_cost_usd)` when the call carried a
finite `proposed_cost_usd` estimate, unless it was written off
([`settle_abandoned()`](enlace_metering.fuel.html.md#enlace_metering.fuel.settle_abandoned)). With `started_at_proposed=True` so does
a call under way (`status` is `"started"`), whose row has no cost yet. An
estimate below nothing counts as nothing. A row that says what it can have cost
at most, now that it has ended (`most_cost_usd`), counts at that instead of at
its estimate. With `origin`, only calls made from
that page’s origin count. The defaults leave the sum unchanged.

* **Return type:**
  [`float`](https://docs.python.org/3/builtins/functions.html#float)

### enlace_metering.ledger.safe_key_component(value, `*`, what='key')

A traversal-safe key component: reject empty, separators, `.`/`..`, NUL.

The ledger key is `{principal}/{month}/{id}.json`; every component is
caller-influenced (the `id` embeds the tool name), so every component is
checked. `what` names the component in the error message.

* **Return type:**
  [`str`](https://docs.python.org/3/builtins/stdtypes.html#str)

### enlace_metering.ledger.safe_principal(principal)

A traversal-safe, lowercased key component for a principal (email / `sub`).

Rejects empty, path-separator, `.`/`..`, and NUL so a hostile identity can’t
escape its ledger prefix. Identity is case-insensitive (enlace_auth mints
`sub = email`), so this lowercases too.

* **Return type:**
  [`str`](https://docs.python.org/3/builtins/stdtypes.html#str)
