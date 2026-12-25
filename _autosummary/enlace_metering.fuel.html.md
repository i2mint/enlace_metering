# enlace_metering.fuel

Model calls sold as credits: the public wire `fuel/1` over the ledger and the gate.

A web page can take AI “fuel” from an endpoint that holds the credential itself, so the
page sends no key. The wire is `fuel/1` (its contract: `docs/endpoint.md` of
[https://github.com/addaix/byok](https://github.com/addaix/byok)): `GET hello` says a label, a unit and a balance;
`POST complete` takes a prompt and streams the answer. This module is the server side,
in two parts that know nothing of each other’s business:

- [`fuel_app()`](#enlace_metering.fuel.fuel_app), the wire: an ASGI app with the two routes. It checks the page’s
  `Origin` and the body, asks *principal_of* who is calling, and turns what a
  [`FuelHandler`](#enlace_metering.fuel.FuelHandler) yields into the stream. It counts nothing.
- [`MeteredModel`](#enlace_metering.fuel.MeteredModel), a handler: it prices a call, asks the policy, writes the call in
  the [`UsageLedger`](enlace_metering.ledger.html.md#enlace_metering.ledger.UsageLedger) before it runs, streams the model’s
  answer and settles the row with what was really used.

[`mk_fuel_proxy()`](#enlace_metering.fuel.mk_fuel_proxy) puts the second behind the first:

```default
ledger = UsageLedger(store)
app = mk_fuel_proxy(
    ledger=ledger,
    call_model=my_provider,                # async generator: text, then Usage
    price=my_price,                        # (model, Usage) -> USD
    models=["m-1"],
    origins=["https://apps.example.com"],
    balance=prepaid_balance(ledger, granted=credit_bought),
    credits_per_usd=100,
)
platform.mount("/api/fuel", app)
```

**What a call costs while nobody knows yet.** The row written before the call carries the
most the call can cost (every byte of the prompt as a token, and the whole output cap), so
calls that run side by side cannot together pass a cap or a balance that each would pass
alone. The row is then rewritten with the real cost. If the process dies in between, or
the ledger cannot be written then, the row stays at that highest figure: never free, until
[`settle_abandoned()`](#enlace_metering.fuel.settle_abandoned) is run.

**What a page that closes early pays.** What the model told of its usage, and the most
that what it said since can have been (*count_tokens*), or closing before the last word
would be a way to pay less. A provider that tells what it read before it answers, as some
do, makes that exact for the prompt. What a model did and nobody told, thinking before its
first word say, is not seen and not paid.

**Limits.** The check and the first row are one step for each person within a process (a
lock), and for everybody together when the ledger has an `overall` policy; several
processes sharing a store can each let one call through at the same moment. The store must replace a row in one step: a row half written, and left so, refuses that
person’s later calls. Pictures, tools and history are not part of `fuel/1`.

Dependency-free: plain ASGI, for any server that runs asyncio.

### Module Attributes

| [`FUEL_WIRE`](#enlace_metering.fuel.FUEL_WIRE)   | The wire version spoken here.                                                                                |
|--------------------------------------------------------------|--------------------------------------------------------------------------------------------------------------|
| [`REFUSALS`](#enlace_metering.fuel.REFUSALS)    | What each refusal code is as an HTTP status, before a stream starts, and the one sentence that goes with it. |
| [`PrincipalOf`](#enlace_metering.fuel.PrincipalOf) | `None` when nobody is signed in.                                                                             |
| [`GroupsOf`](#enlace_metering.fuel.GroupsOf)    | The groups that the request's account is in, given its ASGI scope.                                           |
| [`CallModel`](#enlace_metering.fuel.CallModel)   | pieces of text, and [`Usage`](#enlace_metering.fuel.Usage) whenever it is known.             |
| [`Price`](#enlace_metering.fuel.Price)       | What a call costs, in USD, given the model and what was used.                                                |

### Functions

| [`fuel_app`](#enlace_metering.fuel.fuel_app)(handler, \*, origins[, ...])           | The ASGI app that speaks `fuel/1` for *handler*: `GET /hello`, `POST /complete`.                                                                                                                                 |
|--------------------------------------------------------------------------------------------------|------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| [`mk_fuel_proxy`](#enlace_metering.fuel.mk_fuel_proxy)(\*, origins[, principal_of, ...]) | The `fuel/1` endpoint that sells a model's answers: [`fuel_app()`](#enlace_metering.fuel.fuel_app) over a [`MeteredModel`](#enlace_metering.fuel.MeteredModel) (*metered*: its arguments). |
| [`most_tokens`](#enlace_metering.fuel.most_tokens)(text)                               | More tokens than *text* can be: a token is at least one byte.                                                                                                                                                    |
| [`parse_ask`](#enlace_metering.fuel.parse_ask)(body)                                 | The `complete` body as an [`Ask`](#enlace_metering.fuel.Ask); a [`ValueError`](https://docs.python.org/3/builtins/exceptions.html#ValueError) says what is wrong.                              |
| [`prepaid_balance`](#enlace_metering.fuel.prepaid_balance)(ledger, granted)                | What is left of the USD *granted* to a principal once the ledger's rows are paid.                                                                                                                                |
| [`settle_abandoned`](#enlace_metering.fuel.settle_abandoned)(ledger, \*, older_than[, ...]) | Settle at nothing the calls that a process left at their highest price when it was killed, and say how many.                                                                                                     |
| [`signed_in_groups`](#enlace_metering.fuel.signed_in_groups)(scope)                         | The groups that enlace_auth's gate put beside the account (`request.state.user_groups`), for [`per_group()`](enlace_metering.policy.html.md#enlace_metering.policy.per_group).                      |
| [`signed_in_user`](#enlace_metering.fuel.signed_in_user)(scope)                           | The account enlace_auth's gate found for this request (`request.state.user_id`).                                                                                                                                 |

### Classes

| [`Ask`](#enlace_metering.fuel.Ask)(prompt[, system, model, max_output_tokens])   | One `complete` request, its fields checked.                                                                          |
|----------------------------------------------------------------------------------------------------|----------------------------------------------------------------------------------------------------------------------|
| [`Caller`](#enlace_metering.fuel.Caller)(principal[, origin, groups])               | Who is asking: the signed-in *principal*, on a page of *origin*, in *groups*.                                        |
| [`Finish`](#enlace_metering.fuel.Finish)([reason, metadata])                        | The end of an answer: what the wire's `finish` event says.                                                           |
| [`FuelHandler`](#enlace_metering.fuel.FuelHandler)(\*args, \*\*kwargs)                   | What [`fuel_app()`](#enlace_metering.fuel.fuel_app) needs behind it.                                    |
| [`MeteredModel`](#enlace_metering.fuel.MeteredModel)(\*, ledger, call_model, price, ...)  | A [`FuelHandler`](#enlace_metering.fuel.FuelHandler) that sells *call_model*'s answers against the ledger. |
| [`Usage`](#enlace_metering.fuel.Usage)([input_tokens, output_tokens, ...])         | What a call used so far, in tokens.                                                                                  |

### Exceptions

| [`FuelRefused`](#enlace_metering.fuel.FuelRefused)(code, \*[, status, sentence])   | A call that is not answered, with the wire's *code* (one of [`REFUSALS`](#enlace_metering.fuel.REFUSALS)).   |
|----------------------------------------------------------------------------------------------|---------------------------------------------------------------------------------------------------------------------------|

### *class* enlace_metering.fuel.Ask(prompt, system=None, model=None, max_output_tokens=None)

Bases: [`object`](https://docs.python.org/3/builtins/functions.html#object)

One `complete` request, its fields checked. *model* is only a wish.

### enlace_metering.fuel.CallModel

pieces of text, and [`Usage`](#enlace_metering.fuel.Usage) whenever it is known.

* **Type:**
  Runs a model

alias of `Callable`[[[`Ask`](#enlace_metering.fuel.Ask)], [`AsyncIterator`](https://docs.python.org/3/library/typing.html#typing.AsyncIterator)[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str) | [`Usage`](#enlace_metering.fuel.Usage)]]

### *class* enlace_metering.fuel.Caller(principal, origin=None, groups=frozenset({}))

Bases: [`object`](https://docs.python.org/3/builtins/functions.html#object)

Who is asking: the signed-in *principal*, on a page of *origin*, in *groups*.

### enlace_metering.fuel.FUEL_WIRE *= 'fuel/1'*

The wire version spoken here.

### *class* enlace_metering.fuel.Finish(reason='stop', metadata=None)

Bases: [`object`](https://docs.python.org/3/builtins/functions.html#object)

The end of an answer: what the wire’s `finish` event says.

### *class* enlace_metering.fuel.FuelHandler(\*args, \*\*kwargs)

Bases: [`Protocol`](https://docs.python.org/3/library/typing.html#typing.Protocol)

What [`fuel_app()`](#enlace_metering.fuel.fuel_app) needs behind it. Both refuse with [`FuelRefused`](#enlace_metering.fuel.FuelRefused).

#### complete(caller, ask)

The pieces of the answer, then a [`Finish`](#enlace_metering.fuel.Finish). Closed early on a cancel.

* **Return type:**
  [`AsyncIterator`](https://docs.python.org/3/library/typing.html#typing.AsyncIterator)[[`Union`](https://docs.python.org/3/library/typing.html#typing.Union)[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str), [`Finish`](#enlace_metering.fuel.Finish)]]

#### *async* hello(caller)

The `fuel` object without its `wire`: `label`, `unit`, `balance`…

* **Return type:**
  [`Mapping`](https://docs.python.org/3/library/typing.html#typing.Mapping)[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str), [`Any`](https://docs.python.org/3/library/typing.html#typing.Any)]

### *exception* enlace_metering.fuel.FuelRefused(code, `*`, status=None, sentence=None)

Bases: [`Exception`](https://docs.python.org/3/builtins/exceptions.html#Exception)

A call that is not answered, with the wire’s *code* (one of [`REFUSALS`](#enlace_metering.fuel.REFUSALS)).
*sentence*, if given, is what the page is told.

```pycon
>>> FuelRefused("no_credit").status, FuelRefused("what?").code
(402, 'failed')
```

### enlace_metering.fuel.GroupsOf

The groups that the request’s account is in, given its ASGI scope.

alias of `Callable`[[[`Mapping`](https://docs.python.org/3/library/typing.html#typing.Mapping)[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str), [`Any`](https://docs.python.org/3/library/typing.html#typing.Any)]], [`Iterable`](https://docs.python.org/3/library/typing.html#typing.Iterable)[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str)] | [`None`](https://docs.python.org/3/builtins/constants.html#None) | [`Awaitable`](https://docs.python.org/3/library/typing.html#typing.Awaitable)[[`Iterable`](https://docs.python.org/3/library/typing.html#typing.Iterable)[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str)] | [`None`](https://docs.python.org/3/builtins/constants.html#None)]]

### *class* enlace_metering.fuel.MeteredModel(\*, ledger, call_model, price, models, policy=None, balance=None, credits_per_usd=None, label='Credits', max_output_tokens=1024, silence_s=120.0, at_once=4, count_tokens=<function most_tokens>, now=<function MeteredModel.<lambda>>)

Bases: [`object`](https://docs.python.org/3/builtins/functions.html#object)

A [`FuelHandler`](#enlace_metering.fuel.FuelHandler) that sells *call_model*’s answers against the ledger.

* **Parameters:**
  * **ledger** ([`UsageLedger`](enlace_metering.ledger.html.md#enlace_metering.ledger.UsageLedger)) – where every call is written, before it runs and once it ended.
  * **call_model** ([`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`Ask`](#enlace_metering.fuel.Ask)], [`AsyncIterator`](https://docs.python.org/3/library/typing.html#typing.AsyncIterator)[[`Union`](https://docs.python.org/3/library/typing.html#typing.Union)[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str), [`Usage`](#enlace_metering.fuel.Usage)]]]) – runs a model on an [`Ask`](#enlace_metering.fuel.Ask) whose `model` and
    `max_output_tokens` are set by this class: an async generator of text, and
    of [`Usage`](#enlace_metering.fuel.Usage) whenever the provider tells it. It must keep to that
    `max_output_tokens`, which the credit was checked for. It refuses with
    [`FuelRefused`](#enlace_metering.fuel.FuelRefused); any other error is `failed`, its words kept here. An
    error before any text or `Usage` costs the person nothing: if your provider
    bills you for such a call, yield its `Usage` before you raise. A cap over
    what may have been spent ([`total_cap()`](enlace_metering.policy.html.md#enlace_metering.policy.total_cap)) counts
    such an error at the most the call can cost, but one that says the provider
    did no work at nothing: raise `FuelRefused("busy")` or `"rate_limit"`
    then. One request for each call: an SDK that tries again by itself is billed
    for each, so turn that off.
  * **price** ([`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str), [`Usage`](#enlace_metering.fuel.Usage)], [`float`](https://docs.python.org/3/builtins/functions.html#float)]) – `(model, Usage) -> USD`. It must not fall when either count grows.
  * **models** ([`Sequence`](https://docs.python.org/3/library/typing.html#typing.Sequence)[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str)]) – the models a page may name; the first is used for any other name.
  * **policy** ([`Optional`](https://docs.python.org/3/library/typing.html#typing.Optional)[[`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`GateRequest`](enlace_metering.policy.html.md#enlace_metering.policy.GateRequest)], [`Decision`](enlace_metering.policy.html.md#enlace_metering.policy.Decision)]]) – a [`GatePolicy`](enlace_metering.policy.html.md#enlace_metering.policy.GatePolicy) over the most the call can
    cost (default: none but the balance).
  * **balance** ([`Optional`](https://docs.python.org/3/library/typing.html#typing.Optional)[[`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str)], [`float`](https://docs.python.org/3/builtins/functions.html#float)]]) – `principal -> USD` left ([`prepaid_balance()`](#enlace_metering.fuel.prepaid_balance)), shown by the hello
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

### enlace_metering.fuel.Price

What a call costs, in USD, given the model and what was used.

alias of `Callable`[[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str), [`Usage`](#enlace_metering.fuel.Usage)], [`float`](https://docs.python.org/3/builtins/functions.html#float)]

### enlace_metering.fuel.PrincipalOf

`None` when nobody is signed in.

* **Type:**
  Who the request is from, given its ASGI scope

alias of `Callable`[[[`Mapping`](https://docs.python.org/3/library/typing.html#typing.Mapping)[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str), [`Any`](https://docs.python.org/3/library/typing.html#typing.Any)]], [`str`](https://docs.python.org/3/builtins/stdtypes.html#str) | [`None`](https://docs.python.org/3/builtins/constants.html#None) | [`Awaitable`](https://docs.python.org/3/library/typing.html#typing.Awaitable)[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str) | [`None`](https://docs.python.org/3/builtins/constants.html#None)]]

### enlace_metering.fuel.REFUSALS *: [Mapping](https://docs.python.org/3/library/typing.html#typing.Mapping)[[str](https://docs.python.org/3/builtins/stdtypes.html#str), [tuple](https://docs.python.org/3/builtins/stdtypes.html#tuple)[[int](https://docs.python.org/3/builtins/functions.html#int), [str](https://docs.python.org/3/builtins/stdtypes.html#str)]]* *= {'busy': (503, 'The service cannot answer now.'), 'declined': (422, 'The model declined to answer.'), 'failed': (502, 'The call failed.'), 'model': (400, 'This model cannot be used.'), 'no_credit': (402, 'There is not enough credit left for this call.'), 'no_source': (403, 'This page may not use this endpoint.'), 'rate_limit': (429, 'The limit for now is reached.')}*

What each refusal code is as an HTTP status, before a stream starts, and the one
sentence that goes with it. A provider’s own words are never sent.

### *class* enlace_metering.fuel.Usage(input_tokens=0, output_tokens=0, finish_reason='stop')

Bases: [`object`](https://docs.python.org/3/builtins/functions.html#object)

What a call used so far, in tokens. A model may say it several times: the last
one counts, and a text that comes after it is counted on top. *finish_reason* is `stop`, `length` or `content-filter`.

One that thinks before it speaks should say it as it goes: nothing else tells what a
call that is given up had used by then.

### enlace_metering.fuel.fuel_app(handler, \*, origins, principal_of=<function signed_in_user>, groups_of=<function signed_in_groups>, max_body=262144, body_s=30.0)

The ASGI app that speaks `fuel/1` for *handler*: `GET /hello`, `POST /complete`.

*origins* are the pages that may call (`https://apps.example.com`). `complete`
needs one of them in its `Origin` and a JSON body, so no other page can spend a
signed-in person’s credit; there is no way to allow every page. *principal_of* tells
who is calling from the ASGI scope (default: enlace_auth’s signed-in account); nobody
is a 401. *groups_of* tells the same way which groups they are in, at every call; when
it cannot, the call is refused. A body longer than *max_body* bytes, or not there
after *body_s* seconds, is refused. Whatever goes wrong inside is answered with a code of the wire, and only the
kind of the error is logged.

### enlace_metering.fuel.mk_fuel_proxy(\*, origins, principal_of=<function signed_in_user>, groups_of=<function signed_in_groups>, max_body=262144, body_s=30.0, \*\*metered)

The `fuel/1` endpoint that sells a model’s answers: [`fuel_app()`](#enlace_metering.fuel.fuel_app) over a
[`MeteredModel`](#enlace_metering.fuel.MeteredModel) (*metered*: its arguments).

### enlace_metering.fuel.most_tokens(text)

More tokens than *text* can be: a token is at least one byte.

```pycon
>>> most_tokens("héllo")
6
```

* **Return type:**
  [`int`](https://docs.python.org/3/builtins/functions.html#int)

### enlace_metering.fuel.parse_ask(body)

The `complete` body as an [`Ask`](#enlace_metering.fuel.Ask); a [`ValueError`](https://docs.python.org/3/builtins/exceptions.html#ValueError) says what is wrong.

```pycon
>>> parse_ask(b'{"wire": "fuel/1", "prompt": "Hi", "maxOutputTokens": 9}')
Ask(prompt='Hi', system=None, model=None, max_output_tokens=9)
>>> parse_ask(b'{"prompt": "Hi"}')
Traceback (most recent call last):
  ...
ValueError: the body must say "wire": "fuel/1"
```

* **Return type:**
  [`Ask`](#enlace_metering.fuel.Ask)

### enlace_metering.fuel.prepaid_balance(ledger, granted)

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

### enlace_metering.fuel.settle_abandoned(ledger, \*, older_than, tools=('fuel.complete', ), now=<function <lambda>>)

Settle at nothing the calls that a process left at their highest price when it was
killed, and say how many.

Nobody knows what they used, and the person did not end them. (A cap over everybody,
[`total_cap()`](enlace_metering.policy.html.md#enlace_metering.policy.total_cap), goes on counting them.) *older_than*: longer
than any call can last, or one that still runs is settled too. *tools*: whose calls,
by the `tool` of their rows; name your MCP tools too when [`prepaid_balance()`](#enlace_metering.fuel.prepaid_balance)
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

### enlace_metering.fuel.signed_in_groups(scope)

The groups that enlace_auth’s gate put beside the account
(`request.state.user_groups`), for [`per_group()`](enlace_metering.policy.html.md#enlace_metering.policy.per_group).

```pycon
>>> signed_in_groups({"state": {"user_groups": {"staff"}}}), signed_in_groups({})
({'staff'}, ())
```

* **Return type:**
  [`Iterable`](https://docs.python.org/3/library/typing.html#typing.Iterable)[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str)]

### enlace_metering.fuel.signed_in_user(scope)

The account enlace_auth’s gate found for this request (`request.state.user_id`).

The visitors of an app behind a shared password are one account, `shared`, which
has no credit of its own: nobody.

```pycon
>>> signed_in_user({"state": {"user_id": "ann@example.com"}})
'ann@example.com'
>>> signed_in_user({"state": {"user_id": "shared"}}), signed_in_user({})
(None, None)
```

* **Return type:**
  [`Optional`](https://docs.python.org/3/library/typing.html#typing.Optional)[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str)]
