# enlace_metering

enlace_metering — usage tracking + credit/quota access-gating for enlace connectors.

The enlace platform’s “usage & access-policy” layer — the sibling of `enlace_auth`
(identity) and `enlace_connector` (deploy). Three cleanly separated concerns (the
research + sources are in the README):

- [`policy`](enlace_metering.policy.html.md#module-enlace_metering.policy) — the **gate** (strategy): pure `GatePolicy` formulas
  ([`unlimited()`](enlace_metering.policy.html.md#enlace_metering.policy.unlimited), [`credit_cap()`](enlace_metering.policy.html.md#enlace_metering.policy.credit_cap),
  [`rolling_window_cap()`](enlace_metering.policy.html.md#enlace_metering.policy.rolling_window_cap), …) that decide allow/deny *before*
  > a call runs. Enforcement is a distinct layer from recording.
- [`ledger`](enlace_metering.ledger.html.md#module-enlace_metering.ledger) — the **meter** (record): [`UsageLedger`](enlace_metering.ledger.html.md#enlace_metering.ledger.UsageLedger)
  over any `MutableMapping` (a `dol` store in prod → grows to blob storage untouched).
- `middleware` — the FastMCP glue (needs the `[mcp]` extra) tying
  identity → gate → write-ahead ledger, fail-closed.
- [`admission`](enlace_metering.admission.html.md#module-enlace_metering.admission) — the two steps of any route that spends: let a call
  in, and close its row.
- [`fuel`](enlace_metering.fuel.html.md#module-enlace_metering.fuel) — model calls sold as credits: an ASGI endpoint speaking
  the public wire `fuel/1`, gated and recorded by the two above. No dependency.
- [`chat`](enlace_metering.chat.html.md#module-enlace_metering.chat) and [`gemini`](enlace_metering.gemini.html.md#module-enlace_metering.gemini) — a provider’s own
  streaming chat, tools included, passed through on the host’s key (`[chat]` extra).
- [`selling`](enlace_metering.selling.html.md#module-enlace_metering.selling) and [`web`](enlace_metering.web.html.md#module-enlace_metering.web) — what those two routes
  share: one answer sold against the ledger, and one request of a web page.

The core (policy + ledger) is **dependency-free**; the middleware is imported lazily,
so `import enlace_metering` never requires `fastmcp`.

### *class* enlace_metering.Decision(allow, reason='', remaining_usd=None, call_too_large=False, no_credit=False, closed=False)

Bases: [`object`](https://docs.python.org/3/builtins/functions.html#object)

A gate outcome. `allow` is the verdict; `reason` is a human-facing
explanation (surfaced to the caller on denial, and useful as a remaining-budget
note on approval). `remaining_usd` is set by cap policies when meaningful,
`call_too_large` by one that will refuse this call whenever it is made,
`no_credit` by one that will refuse it until credit is bought, and `closed` by
one that refuses everybody ([`only_while()`](#enlace_metering.only_while)).

### *class* enlace_metering.GateRequest(principal, ledger, now, proposed_cost_usd=None, tool=None, origin=None, groups=frozenset({}))

Bases: [`object`](https://docs.python.org/3/builtins/functions.html#object)

Everything a policy needs to decide one call.

`ledger` is the usage read-side ([`UsageQuery`](#enlace_metering.UsageQuery)); `now` is injected
(timezone-aware UTC) so policies are deterministic + testable; `proposed_cost_usd`
is this call’s *estimated* cost when the host can estimate it (else `None` — the
gate then blocks on already-accumulated usage, the “you’ve hit your limit” model);
`tool` is the operation name (for logging / per-tool policies); `origin` is the
page the call comes from, where there is one ([`per_page()`](#enlace_metering.per_page)); `groups` are the
names of the groups that the host puts this person in ([`per_group()`](#enlace_metering.per_group)).

### *class* enlace_metering.GeminiWire(`*`, base_url='https://generativelanguage.googleapis.com/v1beta')

Bases: [`object`](https://docs.python.org/3/builtins/functions.html#object)

`POST /models/{model}:streamGenerateContent?alt=sse`, and nothing else of it.

A page keeps the SDK it has, with this route as its base URL, and any text as its key.
*base_url* is where the provider is.

#### allow_headers *= 'content-type, x-goog-api-key, x-goog-api-client, user-agent'*

The headers that Google’s own clients add, for a page of another site.

#### asked(path, query, body, `*`, models, max_output_tokens)

What the page asks, with a body of our own writing.

* **Return type:**
  [`ChatAsk`](enlace_metering.chat.html.md#enlace_metering.chat.ChatAsk)

#### error(refused)

In the shape that Google’s clients read.

* **Return type:**
  [`dict`](https://docs.python.org/3/builtins/stdtypes.html#dict)

#### free_until_first *= True*

//ai.google.dev/gemini-api/docs/billing (December 2026).

* **Type:**
  As Google bills
* **Type:**
  https

#### *async* read(answer)

The events of the answer, and what they tell of the usage.

Google says the usage of the whole answer so far in most events, and has no last
mark: an answer has ended when an event says why, or that the prompt is blocked.
What was told once is not taken back by an event that leaves it out.

* **Return type:**
  [`AsyncIterator`](https://docs.python.org/3/library/typing.html#typing.AsyncIterator)[[`Piece`](enlace_metering.chat.html.md#enlace_metering.chat.Piece)]

#### refusal(status)

What the page is told of the provider’s no.

Google bills no call that it answers with an error, nor one whose prompt it
blocks ([https://ai.google.dev/gemini-api/docs/billing](https://ai.google.dev/gemini-api/docs/billing), seen in December 2026).
For other unusual ends it may bill less than the usage it tells, never more.

* **Return type:**
  [`FuelRefused`](enlace_metering.selling.html.md#enlace_metering.selling.FuelRefused)

### *class* enlace_metering.MeteredModel(\*, ledger, call_model, price, models, policy=None, balance=None, credits_per_usd=None, label='Credits', max_output_tokens=1024, silence_s=120.0, at_once=4, count_tokens=<function most_tokens>, now=<function MeteredModel.<lambda>>)

Bases: [`object`](https://docs.python.org/3/builtins/functions.html#object)

A `FuelHandler` that sells *call_model*’s answers against the ledger.

* **Parameters:**
  * **ledger** ([`UsageLedger`](enlace_metering.ledger.html.md#enlace_metering.ledger.UsageLedger)) – where every call is written, before it runs and once it ended.
  * **call_model** ([`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`Ask`](enlace_metering.fuel.html.md#enlace_metering.fuel.Ask)], [`AsyncIterator`](https://docs.python.org/3/library/typing.html#typing.AsyncIterator)[[`Union`](https://docs.python.org/3/library/typing.html#typing.Union)[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str), [`Usage`](enlace_metering.selling.html.md#enlace_metering.selling.Usage)]]]) – runs a model on an `Ask` whose `model` and
    `max_output_tokens` are set by this class: an async generator of text, and
    of `Usage` whenever the provider tells it. It must keep to that
    `max_output_tokens`, which the credit was checked for. It refuses with
    `FuelRefused`; any other error is `failed`, its words kept here. An
    error before any text or `Usage` costs the person nothing: if your provider
    bills you for such a call, yield its `Usage` before you raise. A cap over
    what may have been spent ([`total_cap()`](enlace_metering.policy.html.md#enlace_metering.policy.total_cap)) counts
    such an error at the most the call can cost, but one that says the provider
    did no work at nothing: raise `FuelRefused("busy")` or `"rate_limit"`
    then. One request for each call: an SDK that tries again by itself is billed
    for each, so turn that off.
  * **price** ([`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str), [`Usage`](enlace_metering.selling.html.md#enlace_metering.selling.Usage)], [`float`](https://docs.python.org/3/builtins/functions.html#float)]) – `(model, Usage) -> USD`. It must not fall when either count grows.
  * **models** ([`Sequence`](https://docs.python.org/3/library/typing.html#typing.Sequence)[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str)]) – the models a page may name; the first is used for any other name.
  * **policy** ([`Optional`](https://docs.python.org/3/library/typing.html#typing.Optional)[[`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`GateRequest`](enlace_metering.policy.html.md#enlace_metering.policy.GateRequest)], [`Decision`](enlace_metering.policy.html.md#enlace_metering.policy.Decision)]]) – a [`GatePolicy`](enlace_metering.policy.html.md#enlace_metering.policy.GatePolicy) over the most the call can
    cost (default: none but the balance).
  * **balance** ([`Optional`](https://docs.python.org/3/library/typing.html#typing.Optional)[[`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str)], [`float`](https://docs.python.org/3/builtins/functions.html#float)]]) – `principal -> USD` left ([`prepaid_balance()`](#enlace_metering.prepaid_balance)), shown by the hello
    and required to cover the most the call can cost. It, *policy* and the
    ledger’s store are called from several threads.
  * **credits_per_usd** ([`Optional`](https://docs.python.org/3/library/typing.html#typing.Optional)[[`float`](https://docs.python.org/3/builtins/functions.html#float)]) – sell in credits, so many to the dollar; `None`: in dollars.
  * **label** ([`str`](https://docs.python.org/3/builtins/stdtypes.html#str)) – how a page names this fuel.
  * **max_output_tokens** ([`int`](https://docs.python.org/3/builtins/functions.html#int)) – the longest answer; a page may ask for less.
  * **silence_s** ([`float`](https://docs.python.org/3/builtins/functions.html#float)) – how long the model may say nothing before the call is given up.
  * **at_once** ([`int`](https://docs.python.org/3/builtins/functions.html#int)) – how many calls of one person run side by side; more are refused.
  * **count_tokens** ([`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str)], [`int`](https://docs.python.org/3/builtins/functions.html#int)]) – the tokens of a text, for the most a call can cost and for what it
    used when nobody tells. The default never counts too few, and up to four
    times too many for English; your model’s own tokenizer is closer.
  * **now** ([`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[], [`datetime`](https://docs.python.org/3/library/datetime.html#datetime.datetime)]) – the clock.

### *class* enlace_metering.UsageLedger(store, remember_settled=False, keys_under=None, overall=None)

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

What [`spend_since()`](#enlace_metering.UsageLedger.spend_since) says, of everybody together. One difference: with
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

### *class* enlace_metering.UsageQuery(\*args, \*\*kwargs)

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
[`per_page()`](#enlace_metering.per_page) for more (`origin`): they need a
[`UsageLedger`](enlace_metering.ledger.html.md#enlace_metering.ledger.UsageLedger).

### enlace_metering.balance_gate(get_balance)

Deny when a principal’s prepaid balance can’t cover the call.

`get_balance(principal) -> remaining_usd` is host-supplied (a credit store).
Denies if the balance is non-positive, or (when estimable) below the call’s
`proposed_cost_usd`. This is the true prepaid-credits model — burn-down lives in
the host’s balance store; this only gates.

* **Return type:**
  [`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`GateRequest`](enlace_metering.policy.html.md#enlace_metering.policy.GateRequest)], [`Decision`](enlace_metering.policy.html.md#enlace_metering.policy.Decision)]

### enlace_metering.call_count_cap(max_calls, `*`, period='day')

Deny once the principal has made `max_calls` in the current calendar `period`.

A count-based quota (no cost model needed) — useful for free/rate-limited tools.

* **Return type:**
  [`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`GateRequest`](enlace_metering.policy.html.md#enlace_metering.policy.GateRequest)], [`Decision`](enlace_metering.policy.html.md#enlace_metering.policy.Decision)]

### enlace_metering.chat_app(\*, wire, key, ledger, policy, price, models, origins, transport=None, balance=None, max_output_tokens=4096, count_tokens=<function most_tokens>, silence_s=120.0, longest_s=600.0, at_once=4, principal_of=<function signed_in_user>, groups_of=<function signed_in_groups>, max_body=262144, body_s=30.0, now=<function <lambda>>)

The ASGI app that answers a chat on *wire*, for the pages of *origins*.

* **Parameters:**
  * **wire** ([`ChatWire`](enlace_metering.chat.html.md#enlace_metering.chat.ChatWire)) – the provider’s wire ([`GeminiWire`](enlace_metering.gemini.html.md#enlace_metering.gemini.GeminiWire)).
  * **key** ([`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[], [`str`](https://docs.python.org/3/builtins/stdtypes.html#str)]) – gives the host’s key, at each call. Without one the call is `busy`.
  * **models** ([`Sequence`](https://docs.python.org/3/library/typing.html#typing.Sequence)[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str)]) – the models that a page may name. Any other is refused, since the page
    would show an answer of another model than it asked for. Name only models that
    write text: *max_output_tokens* does not bound what a picture costs.
  * **transport** ([`Optional`](https://docs.python.org/3/library/typing.html#typing.Optional)[[`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`Outgoing`](enlace_metering.chat.html.md#enlace_metering.chat.Outgoing)], [`AsyncContextManager`](https://docs.python.org/3/library/typing.html#typing.AsyncContextManager)[[`Incoming`](enlace_metering.chat.html.md#enlace_metering.chat.Incoming)]]]) – reaches the provider (default: `httpx_transport()`, which needs
    `enlace_metering[chat]`).
  * **count_tokens** ([`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str)], [`int`](https://docs.python.org/3/builtins/functions.html#int)]) – the most tokens of a text; it is given the whole body.
  * **longest_s** ([`float`](https://docs.python.org/3/builtins/functions.html#float)) – how long an answer may take, however much it goes on saying.
  * **policy** ([`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`GateRequest`](enlace_metering.policy.html.md#enlace_metering.policy.GateRequest)], [`Decision`](enlace_metering.policy.html.md#enlace_metering.policy.Decision)]) – give a cap with `lower_bound_at_proposed=True`. A call that is stopped
    before its first event costs the person nothing, but counts in a cap over
    everybody: a *balance*, or a cap without that flag, does not hold back
    somebody who does that again and again.

The others are those of [`MeteredModel`](enlace_metering.fuel.html.md#enlace_metering.fuel.MeteredModel) and
[`fuel_app()`](enlace_metering.fuel.html.md#enlace_metering.fuel.fuel_app). A *policy* is asked for here:
[`unlimited()`](enlace_metering.policy.html.md#enlace_metering.policy.unlimited) to only record.

### enlace_metering.credit_cap(usd_per_period, `*`, period='month', lower_bound_at_proposed=False, started_at_proposed=False)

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
  [`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`GateRequest`](enlace_metering.policy.html.md#enlace_metering.policy.GateRequest)], [`Decision`](enlace_metering.policy.html.md#enlace_metering.policy.Decision)]

### enlace_metering.fuel_app(handler, \*, origins, principal_of=<function signed_in_user>, groups_of=<function signed_in_groups>, max_body=262144, body_s=30.0)

The ASGI app that speaks `fuel/1` for *handler*: `GET /hello`, `POST /complete`.

*origins* are the pages that may call (`https://apps.example.com`). `complete`
needs one of them in its `Origin` and a JSON body, so no other page can spend a
signed-in person’s credit; there is no way to allow every page. *principal_of* tells
who is calling from the ASGI scope (default: enlace_auth’s signed-in account); nobody
is a 401. *groups_of* tells the same way which groups they are in, at every call; when
it cannot, the call is refused. A body longer than *max_body* bytes, or not there
after *body_s* seconds, is refused. Whatever goes wrong inside is answered with a code of the wire, and only the
kind of the error is logged.

### enlace_metering.mk_fuel_proxy(\*, origins, principal_of=<function signed_in_user>, groups_of=<function signed_in_groups>, max_body=262144, body_s=30.0, \*\*metered)

The `fuel/1` endpoint that sells a model’s answers: [`fuel_app()`](#enlace_metering.fuel_app) over a
[`MeteredModel`](#enlace_metering.MeteredModel) (*metered*: its arguments).

### enlace_metering.only_while(is_on)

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
  [`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`GateRequest`](enlace_metering.policy.html.md#enlace_metering.policy.GateRequest)], [`Decision`](enlace_metering.policy.html.md#enlace_metering.policy.Decision)]

### enlace_metering.per_call_cap(usd)

Deny a single call whose *estimated* cost exceeds `usd`.

Needs `proposed_cost_usd` (the host must estimate); a call with no estimate is
allowed (nothing to compare). Pair with a period cap via [`require_all()`](#enlace_metering.require_all) to
bound both the per-call blast radius and the cumulative spend.

* **Return type:**
  [`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`GateRequest`](enlace_metering.policy.html.md#enlace_metering.policy.GateRequest)], [`Decision`](enlace_metering.policy.html.md#enlace_metering.policy.Decision)]

### enlace_metering.per_group(policies, `*`, default=None)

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
  [`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`GateRequest`](enlace_metering.policy.html.md#enlace_metering.policy.GateRequest)], [`Decision`](enlace_metering.policy.html.md#enlace_metering.policy.Decision)]

### enlace_metering.per_page(policy)

*policy* for each page by itself: it sees only what was used from the page’s origin.

So one site cannot use up what a person has for all of them:
`require_all(balance_gate(left), per_page(credit_cap(1, period="day")))`. A call that
comes from no page (an MCP tool) is held against all that the person used.

A balance is not usage, and is the same for every page.

* **Return type:**
  [`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`GateRequest`](enlace_metering.policy.html.md#enlace_metering.policy.GateRequest)], [`Decision`](enlace_metering.policy.html.md#enlace_metering.policy.Decision)]

### enlace_metering.per_principal(policies, `*`, default=None)

Route to a per-principal policy (tiered plans): `{email: policy, ...}`.

`default` handles principals not in the map (e.g. owner unlimited, everyone else
a cap: `per_principal({owner: unlimited()}, default=credit_cap(10))`). With no
`default`, an unlisted principal is **denied** (deny-by-default).

* **Return type:**
  [`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`GateRequest`](enlace_metering.policy.html.md#enlace_metering.policy.GateRequest)], [`Decision`](enlace_metering.policy.html.md#enlace_metering.policy.Decision)]

### enlace_metering.prepaid_balance(ledger, granted)

What is left of the USD *granted* to a principal once the ledger’s rows are paid.

The ledger is the only record of what was spent. Calls under way are included at what
they were expected to cost: a tool of `MeteringMiddleware` too, when it was given
an `estimate_cost` (without one it counts once it has ended). All of the person’s
rows are read each time: with thousands of them, give the ledger
`remember_settled=True`, which reads each settled one once.

```pycon
>>> ledger = UsageLedger({})
>>> row = {"principal": "ann", "month": "2026-01", "id": "1"}
>>> _ = ledger.record({**row, "ts": "2026-01-02T00:00:00+00:00", "cost_usd": 2.0})
>>> prepaid_balance(ledger, {"ann": 5.0}.__getitem__)("ann")
3.0
>>> _ = ledger.record({**row, "id": "2", "ts": "2026-01-02T00:00:01+00:00",
...                    "status": "started", "proposed_cost_usd": 1.0})
>>> prepaid_balance(ledger, {"ann": 5.0}.__getitem__)("ann")
2.0
```

* **Return type:**
  [`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str)], [`float`](https://docs.python.org/3/builtins/functions.html#float)]

### enlace_metering.require_all(\*policies)

Allow only if every policy allows; first denial wins (AND / most-restrictive).

E.g. `require_all(per_call_cap(2), credit_cap(20))` — bound both a single call
and the monthly total. With no policies, allows (vacuous truth).

* **Return type:**
  [`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`GateRequest`](enlace_metering.policy.html.md#enlace_metering.policy.GateRequest)], [`Decision`](enlace_metering.policy.html.md#enlace_metering.policy.Decision)]

### enlace_metering.rolling_window_calls(max_calls, `*`, window)

Deny once the principal has made `max_calls` calls in the trailing `window`.

The sliding-window cousin of [`call_count_cap()`](#enlace_metering.call_count_cap) (N checks per 10 minutes
rather than per calendar day), and the call-count cousin of
[`rolling_window_cap()`](#enlace_metering.rolling_window_cap). It counts the principal’s ledger rows, so it holds
across processes that share the ledger, needs no cost model, and suits free
tools: pair it with `metered_tools` or `is_free_call` as needed. The call
being gated is not yet in the ledger, so `max_calls` calls are allowed and
the next is refused until the oldest leaves the window.

* **Return type:**
  [`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`GateRequest`](enlace_metering.policy.html.md#enlace_metering.policy.GateRequest)], [`Decision`](enlace_metering.policy.html.md#enlace_metering.policy.Decision)]

### enlace_metering.rolling_window_cap(usd, `*`, window, lower_bound_at_proposed=False, started_at_proposed=False)

Deny once spend in the trailing `window` reaches `usd`.

A sliding window (e.g. `$5` per rolling 24h) rather than a calendar reset —
smoother rate control. Forward-looking when `proposed_cost_usd` is given.

`lower_bound_at_proposed=True` counts rows the meter flagged
`cost_is_lower_bound` (an errored or unmetered call, recorded at about 0) at
their call’s `proposed_cost_usd`, so the cap does not under-count them. Off by
default: the sum is unchanged. `started_at_proposed=True` counts the calls under
way so too, as in [`credit_cap()`](#enlace_metering.credit_cap); a call belongs to the moment it began, so let
`window` be longer than the longest call.

* **Return type:**
  [`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`GateRequest`](enlace_metering.policy.html.md#enlace_metering.policy.GateRequest)], [`Decision`](enlace_metering.policy.html.md#enlace_metering.policy.Decision)]

### enlace_metering.safe_key_component(value, `*`, what='key')

A traversal-safe key component: reject empty, separators, `.`/`..`, NUL.

The ledger key is `{principal}/{month}/{id}.json`; every component is
caller-influenced (the `id` embeds the tool name), so every component is
checked. `what` names the component in the error message.

* **Return type:**
  [`str`](https://docs.python.org/3/builtins/stdtypes.html#str)

### enlace_metering.safe_principal(principal)

A traversal-safe, lowercased key component for a principal (email / `sub`).

Rejects empty, path-separator, `.`/`..`, and NUL so a hostile identity can’t
escape its ledger prefix. Identity is case-insensitive (enlace_auth mints
`sub = email`), so this lowercases too.

* **Return type:**
  [`str`](https://docs.python.org/3/builtins/stdtypes.html#str)

### enlace_metering.settle_abandoned(ledger, \*, older_than, tools=('fuel.complete', 'chat.complete'), now=<function <lambda>>)

Settle at nothing the calls that a process left at their highest price when it was
killed, and say how many.

Nobody knows what they used, and the person did not end them. (A cap over everybody,
[`total_cap()`](enlace_metering.policy.html.md#enlace_metering.policy.total_cap), goes on counting them.) *older_than*: longer
than any call can last, or one that still runs is settled too. *tools*: whose calls,
by the `tool` of their rows, by default the fuel endpoint’s and the
chat’s ([`chat_app()`](enlace_metering.chat.html.md#enlace_metering.chat.chat_app)); name your MCP tools too when [`prepaid_balance()`](#enlace_metering.prepaid_balance)
or a cap with `started_at_proposed` counts them. Run it when the server starts, or
now and then.

```pycon
>>> ledger = UsageLedger({})
>>> row = {"principal": "ann", "month": "2026-01", "id": "1", "tool": "fuel.complete"}
>>> _ = ledger.record({**row, "ts": "2026-01-02T00:00:00+00:00", "cost_usd": 2.0,
...                    "status": "started"})
>>> settle_abandoned(ledger, older_than=timedelta(hours=1))
1
>>> [(row["status"], row["cost_usd"]) for row in ledger.store.values()]
[('error', 0.0)]
```

* **Return type:**
  [`int`](https://docs.python.org/3/builtins/functions.html#int)

### enlace_metering.total_cap(usd_per_period, `*`, period='month')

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
  [`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`GateRequest`](enlace_metering.policy.html.md#enlace_metering.policy.GateRequest)], [`Decision`](enlace_metering.policy.html.md#enlace_metering.policy.Decision)]

### enlace_metering.unlimited()

Always allow — the meter still records, but nothing is gated (e.g. the owner).

* **Return type:**
  [`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`GateRequest`](enlace_metering.policy.html.md#enlace_metering.policy.GateRequest)], [`Decision`](enlace_metering.policy.html.md#enlace_metering.policy.Decision)]

### Modules

| [`admission`](enlace_metering.admission.html.md#module-enlace_metering.admission)   | Letting a call in, and closing its row: what every route that spends has in common.   |
|-----------------------------------------------------------------------------------------------|---------------------------------------------------------------------------------------|
| [`chat`](enlace_metering.chat.html.md#module-enlace_metering.chat)             | A provider's own streaming chat, passed through to a page on the host's key.          |
| [`fuel`](enlace_metering.fuel.html.md#module-enlace_metering.fuel)             | Model calls sold as credits: the public wire `fuel/1` over the ledger and the gate.   |
| [`gemini`](enlace_metering.gemini.html.md#module-enlace_metering.gemini)         | Google's `streamGenerateContent`, as far as a page may use it on somebody else's key. |
| [`ledger`](enlace_metering.ledger.html.md#module-enlace_metering.ledger)         | Durable usage ledger — the *recording* half of metering.                              |
| [`policy`](enlace_metering.policy.html.md#module-enlace_metering.policy)         | Access-gating policies — the *enforcement* half of metering (deny before spend).      |
| [`selling`](enlace_metering.selling.html.md#module-enlace_metering.selling)       | One answer of a model, sold against the ledger, by whichever route it is asked.       |
| [`web`](enlace_metering.web.html.md#module-enlace_metering.web)               | What a route for web pages needs, whatever it says to them.                           |
