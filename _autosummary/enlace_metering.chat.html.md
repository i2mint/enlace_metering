# enlace_metering.chat

A provider’s own streaming chat, passed through to a page on the host’s key.

`fuel/1` ([`fuel`](enlace_metering.fuel.html.md#module-enlace_metering.fuel)) carries one prompt and a text. A chat that calls
tools needs its history, its tools and the provider’s own events, so this route speaks the
provider’s wire: a page keeps the SDK it has and changes its base URL:

```default
ledger = UsageLedger(store, overall=total_cap(50))
app = chat_app(
    wire=GeminiWire(),
    key=lambda: os.environ["AI_KEY"],      # read at each call, never sent to a page
    ledger=ledger,
    policy=per_group({"staff": credit_cap(20, lower_bound_at_proposed=True)}),
    price=my_price,                        # (model, Usage) -> USD
    models=["m-1"],                        # and no other
    origins=["https://apps.example.com"],
)
platform.mount("/api/ai/google", app)
```

It is no open proxy. A [`ChatWire`](#enlace_metering.chat.ChatWire) says which one address is answered, refuses every
field of a request it does not know, writes the body anew, and passes on only the fields
of an answer that it knows. No header of the page reaches the provider and none of the
provider’s reaches the page. An error is told in the wire’s own shape, in our words.

A call is let in, counted and settled as in `fuel/1` ([`selling`](enlace_metering.selling.html.md#module-enlace_metering.selling)).
An answer that stops before the provider says that it has ended is one that broke off.

The key goes into one header of one request. It is not logged, and an event of an answer
in which it stands is not passed on; a provider that sent it letter by letter would not be
noticed before the last one.

### Module Attributes

| [`CHAT_TOOL`](#enlace_metering.chat.CHAT_TOOL)   | What a call is in the ledger.                                      |
|--------------------------------------------------------------|--------------------------------------------------------------------|
| [`Transport`](#enlace_metering.chat.Transport)   | Sends a request and gives the answer while the `async with` lasts. |

### Functions

| [`chat_app`](#enlace_metering.chat.chat_app)(\*, wire, key, ledger, policy, ...)   | The ASGI app that answers a chat on *wire*, for the pages of *origins*.   |
|-------------------------------------------------------------------------------------------------|---------------------------------------------------------------------------|
| [`httpx_transport`](#enlace_metering.chat.httpx_transport)(request)                       | The default [`Transport`](#enlace_metering.chat.Transport).   |
| [`sse_data`](#enlace_metering.chat.sse_data)(chunks)                               | The `data` of each server-sent event.                                     |

### Classes

| [`ChatAsk`](#enlace_metering.chat.ChatAsk)(model, body, max_output_tokens)   | What a page asks: a listed *model*, and a *body* that the wire wrote itself.                            |
|--------------------------------------------------------------------------------------------|---------------------------------------------------------------------------------------------------------|
| [`ChatWire`](#enlace_metering.chat.ChatWire)(\*args, \*\*kwargs)              | One provider's streaming chat.                                                                          |
| [`Incoming`](#enlace_metering.chat.Incoming)(status, kind, chunks)            | The provider's answer: its *status*, its content type, and its bytes as they come.                      |
| [`Outgoing`](#enlace_metering.chat.Outgoing)(url, headers, body)              | One request to the provider.                                                                            |
| [`Piece`](#enlace_metering.chat.Piece)(frame, said)                        | One event of the answer: the *frame* that the page gets (empty: none), and what it *said* for the bill. |

### enlace_metering.chat.CHAT_TOOL *= 'chat.complete'*

What a call is in the ledger.

### *class* enlace_metering.chat.ChatAsk(model, body, max_output_tokens)

Bases: [`object`](https://docs.python.org/3/builtins/functions.html#object)

What a page asks: a listed *model*, and a *body* that the wire wrote itself.

### *class* enlace_metering.chat.ChatWire(\*args, \*\*kwargs)

Bases: [`Protocol`](https://docs.python.org/3/library/typing.html#typing.Protocol)

One provider’s streaming chat. It knows no key, no money and no connection.

#### allow_headers *: [str](https://docs.python.org/3/builtins/stdtypes.html#str)*

The headers that a page’s SDK adds, for a page of another site.

#### asked(path, query, body, `*`, models, max_output_tokens)

What the page asks. Refuse whatever is not known to be safe to pay for.

* **Return type:**
  [`ChatAsk`](#enlace_metering.chat.ChatAsk)

#### broken(refused)

The same as the last event of an answer that has begun.

* **Return type:**
  [`bytes`](https://docs.python.org/3/builtins/stdtypes.html#bytes)

#### error(refused)

A refusal, in the shape that the page’s SDK reads.

* **Return type:**
  [`dict`](https://docs.python.org/3/builtins/stdtypes.html#dict)

#### free_until_first *: [bool](https://docs.python.org/3/builtins/functions.html#bool)*

Whether the provider bills nothing for a call that is stopped before its first
event.

#### read(answer)

The pieces of an answer with status 200. It raises when the provider says that
the answer broke, or stops before it said that it has ended.

* **Return type:**
  [`AsyncIterator`](https://docs.python.org/3/library/typing.html#typing.AsyncIterator)[[`Piece`](#enlace_metering.chat.Piece)]

#### refusal(status)

What the page is told when the provider answers with *status*, not 200.

* **Return type:**
  [`FuelRefused`](enlace_metering.selling.html.md#enlace_metering.selling.FuelRefused)

#### request(ask, key)

The request to the provider, with the host’s *key*.

* **Return type:**
  [`Outgoing`](#enlace_metering.chat.Outgoing)

#### serves(path)

Whether *path* is the one that is answered.

* **Return type:**
  [`bool`](https://docs.python.org/3/builtins/functions.html#bool)

### *class* enlace_metering.chat.Incoming(status, kind, chunks)

Bases: [`object`](https://docs.python.org/3/builtins/functions.html#object)

The provider’s answer: its *status*, its content type, and its bytes as they come.

### *class* enlace_metering.chat.Outgoing(url, headers, body)

Bases: [`object`](https://docs.python.org/3/builtins/functions.html#object)

One request to the provider. Its headers hold the key: they are not shown.

### *class* enlace_metering.chat.Piece(frame, said)

Bases: [`object`](https://docs.python.org/3/builtins/functions.html#object)

One event of the answer: the *frame* that the page gets (empty: none), and what it
*said* for the bill.

### enlace_metering.chat.Transport

Sends a request and gives the answer while the `async with` lasts. It follows no
redirect, which would carry the key elsewhere, and does not try again by itself. When
the provider cannot be reached it raises `FuelRefused("busy")`: for any other error the
call counts at the most it can cost, since nobody knows what was done.

alias of `Callable`[[[`Outgoing`](#enlace_metering.chat.Outgoing)], [`AsyncContextManager`](https://docs.python.org/3/library/typing.html#typing.AsyncContextManager)[[`Incoming`](#enlace_metering.chat.Incoming)]]

### enlace_metering.chat.chat_app(\*, wire, key, ledger, policy, price, models, origins, transport=None, balance=None, max_output_tokens=4096, count_tokens=<function most_tokens>, silence_s=120.0, longest_s=600.0, at_once=4, principal_of=<function signed_in_user>, groups_of=<function signed_in_groups>, max_body=262144, body_s=30.0, now=<function <lambda>>)

The ASGI app that answers a chat on *wire*, for the pages of *origins*.

* **Parameters:**
  * **wire** ([`ChatWire`](#enlace_metering.chat.ChatWire)) – the provider’s wire ([`GeminiWire`](enlace_metering.gemini.html.md#enlace_metering.gemini.GeminiWire)).
  * **key** ([`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[], [`str`](https://docs.python.org/3/builtins/stdtypes.html#str)]) – gives the host’s key, at each call. Without one the call is `busy`.
  * **models** ([`Sequence`](https://docs.python.org/3/library/typing.html#typing.Sequence)[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str)]) – the models that a page may name. Any other is refused, since the page
    would show an answer of another model than it asked for. Name only models that
    write text: *max_output_tokens* does not bound what a picture costs.
  * **transport** ([`Optional`](https://docs.python.org/3/library/typing.html#typing.Optional)[[`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`Outgoing`](#enlace_metering.chat.Outgoing)], [`AsyncContextManager`](https://docs.python.org/3/library/typing.html#typing.AsyncContextManager)[[`Incoming`](#enlace_metering.chat.Incoming)]]]) – reaches the provider (default: [`httpx_transport()`](#enlace_metering.chat.httpx_transport), which needs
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

### enlace_metering.chat.httpx_transport(request)

The default [`Transport`](#enlace_metering.chat.Transport). It reads no proxy or password from the host’s
environment, logs nothing, and has no limit of its own on silence: the route has one.
A provider that cannot be reached is `busy`, and has done no work.

* **Return type:**
  [`AsyncIterator`](https://docs.python.org/3/library/typing.html#typing.AsyncIterator)[[`Incoming`](#enlace_metering.chat.Incoming)]

### *async* enlace_metering.chat.sse_data(chunks)

The `data` of each server-sent event. What comes after the last blank line is no
whole event, and is left.

* **Return type:**
  [`AsyncIterator`](https://docs.python.org/3/library/typing.html#typing.AsyncIterator)[[`bytes`](https://docs.python.org/3/builtins/stdtypes.html#bytes)]
