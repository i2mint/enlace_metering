# enlace_metering.selling

One answer of a model, sold against the ledger, by whichever route it is asked.

[`Till`](#enlace_metering.selling.Till) lets a call in ([`admission`](enlace_metering.admission.html.md#module-enlace_metering.admission)), passes the pieces of the
answer on while it counts them, and settles the call’s row with what was used, however the
answer ends. It knows no wire: a route tells it in a [`Sale`](#enlace_metering.selling.Sale) how to start the answer
and what each piece says ([`Said`](#enlace_metering.selling.Said)). [`fuel`](enlace_metering.fuel.html.md#module-enlace_metering.fuel) and
[`chat`](enlace_metering.chat.html.md#module-enlace_metering.chat) are two such routes.

Also here is what a route needs to run a provider safely inside a web request: time limits
and cancels that a provider cannot hide, and refusals that carry none of its words.

### Module Attributes

| [`DFLT_SILENCE_S`](#enlace_metering.selling.DFLT_SILENCE_S)       | How long a model may stay silent before the call is given up, in seconds.                                                      |
|-----------------------------------------------------------------------|--------------------------------------------------------------------------------------------------------------------------------|
| [`DFLT_AT_ONCE`](#enlace_metering.selling.DFLT_AT_ONCE)         | How many calls of one person run side by side.                                                                                 |
| [`FRAMING_TOKENS`](#enlace_metering.selling.FRAMING_TOKENS)       | Tokens that a provider may add around the texts it is given.                                                                   |
| [`MOST_CHARS_PER_TOKEN`](#enlace_metering.selling.MOST_CHARS_PER_TOKEN) | An answer with more characters than this for each token it was allowed is not keeping to `max_output_tokens`: it is cut there. |
| [`REFUSALS`](#enlace_metering.selling.REFUSALS)             | What each refusal code is as an HTTP status, before a stream starts, and the one sentence that goes with it.                   |
| [`Price`](#enlace_metering.selling.Price)                | What a call costs, in USD, given the model and what was used.                                                                  |

### Functions

| [`most_tokens`](#enlace_metering.selling.most_tokens)(text)   | More tokens than *text* can be: a token is at least one byte.   |
|----------------------------------------------------------------------|-----------------------------------------------------------------|

### Classes

| [`Caller`](#enlace_metering.selling.Caller)(principal[, origin, groups])             | Who is asking: the signed-in *principal*, on a page of *origin*, in *groups*.                                              |
|--------------------------------------------------------------------------------------------------|----------------------------------------------------------------------------------------------------------------------------|
| [`Finish`](#enlace_metering.selling.Finish)([reason, metadata])                      | The end of an answer: what the wire's `finish` event says.                                                                 |
| [`Said`](#enlace_metering.selling.Said)([text, usage, covers])                     | What one piece of an answer says: the *text* it holds, if it holds any of the answer, and the *usage* so far, if it tells. |
| [`Sale`](#enlace_metering.selling.Sale)(tool, model, max_output_tokens, read, ...) | One answer to be sold: what it can use at the most, and how to run it.                                                     |
| [`Till`](#enlace_metering.selling.Till)(\*, ledger, price[, policy, balance, ...]) | Sells answers against one ledger, to whom *policy* and *balance* let in.                                                   |
| [`Usage`](#enlace_metering.selling.Usage)([input_tokens, output_tokens, ...])       | What a call used so far, in tokens.                                                                                        |

### Exceptions

| [`FuelRefused`](#enlace_metering.selling.FuelRefused)(code, \*[, status, sentence, no_work])   | A call that is not answered, with the wire's *code* (one of [`REFUSALS`](#enlace_metering.selling.REFUSALS)).   |
|-------------------------------------------------------------------------------------------------------|---------------------------------------------------------------------------------------------------------------------------|

### *class* enlace_metering.selling.Caller(principal, origin=None, groups=frozenset({}))

Bases: [`object`](https://docs.python.org/3/builtins/functions.html#object)

Who is asking: the signed-in *principal*, on a page of *origin*, in *groups*.

### enlace_metering.selling.DFLT_AT_ONCE *= 4*

How many calls of one person run side by side.

### enlace_metering.selling.DFLT_SILENCE_S *= 120.0*

How long a model may stay silent before the call is given up, in seconds.

### enlace_metering.selling.FRAMING_TOKENS *= 64*

Tokens that a provider may add around the texts it is given.

### *class* enlace_metering.selling.Finish(reason='stop', metadata=None)

Bases: [`object`](https://docs.python.org/3/builtins/functions.html#object)

The end of an answer: what the wire’s `finish` event says.

### *exception* enlace_metering.selling.FuelRefused(code, `*`, status=None, sentence=None, no_work=None)

Bases: [`Exception`](https://docs.python.org/3/builtins/exceptions.html#Exception)

A call that is not answered, with the wire’s *code* (one of [`REFUSALS`](#enlace_metering.selling.REFUSALS)).
*sentence*, if given, is what the page is told. *no_work*: whether it says that the
provider did nothing that it bills; by default its code tells.

```pycon
>>> FuelRefused("no_credit").status, FuelRefused("what?").code
(402, 'failed')
```

### enlace_metering.selling.MOST_CHARS_PER_TOKEN *= 64*

An answer with more characters than this for each token it was allowed is not keeping
to `max_output_tokens`: it is cut there.

### enlace_metering.selling.Price

What a call costs, in USD, given the model and what was used.

alias of `Callable`[[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str), [`Usage`](#enlace_metering.selling.Usage)], [`float`](https://docs.python.org/3/builtins/functions.html#float)]

### enlace_metering.selling.REFUSALS *: [Mapping](https://docs.python.org/3/library/typing.html#typing.Mapping)[[str](https://docs.python.org/3/builtins/stdtypes.html#str), [tuple](https://docs.python.org/3/builtins/stdtypes.html#tuple)[[int](https://docs.python.org/3/builtins/functions.html#int), [str](https://docs.python.org/3/builtins/stdtypes.html#str)]]* *= {'busy': (503, 'The service cannot answer now.'), 'declined': (422, 'The model declined to answer.'), 'failed': (502, 'The call failed.'), 'model': (400, 'This model cannot be used.'), 'no_credit': (402, 'There is not enough credit left for this call.'), 'no_source': (403, 'This page may not use this endpoint.'), 'rate_limit': (429, 'The limit for now is reached.')}*

What each refusal code is as an HTTP status, before a stream starts, and the one
sentence that goes with it. A provider’s own words are never sent.

### *class* enlace_metering.selling.Said(text=None, usage=None, covers=True)

Bases: [`object`](https://docs.python.org/3/builtins/functions.html#object)

What one piece of an answer says: the *text* it holds, if it holds any of the
answer, and the *usage* so far, if it tells. *covers*: the usage counts all that was
said until now, this text too.

### *class* enlace_metering.selling.Sale(tool, model, max_output_tokens, read, pieces, said, passed=<function Sale.<lambda>>, end=<function Sale.<lambda>>, free_until_first=False)

Bases: [`object`](https://docs.python.org/3/builtins/functions.html#object)

One answer to be sold: what it can use at the most, and how to run it.

* **Parameters:**
  * **tool** ([`str`](https://docs.python.org/3/builtins/stdtypes.html#str)) – what the call is in the ledger.
  * **model** ([`str`](https://docs.python.org/3/builtins/stdtypes.html#str)) – the model, as *price* knows it.
  * **max_output_tokens** ([`int`](https://docs.python.org/3/builtins/functions.html#int)) – the most it may write; the provider must be told the same.
  * **read** ([`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[], [`int`](https://docs.python.org/3/builtins/functions.html#int)]) – the most tokens that it reads. Called in a thread, before anything runs.
  * **pieces** ([`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[], [`AsyncIterator`](https://docs.python.org/3/library/typing.html#typing.AsyncIterator)[[`Any`](https://docs.python.org/3/library/typing.html#typing.Any)]]) – starts the answer. Closed when nobody listens any more.
  * **said** ([`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`Any`](https://docs.python.org/3/library/typing.html#typing.Any)], [`Said`](#enlace_metering.selling.Said)]) – what a piece says; it raises for one that is no piece.
  * **passed** ([`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`Any`](https://docs.python.org/3/library/typing.html#typing.Any)], [`bool`](https://docs.python.org/3/builtins/functions.html#bool)]) – whether a piece goes on to whoever listens.
  * **end** ([`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`Finish`](#enlace_metering.selling.Finish)], [`Any`](https://docs.python.org/3/library/typing.html#typing.Any)]) – makes the last piece out of the [`Finish`](#enlace_metering.selling.Finish).
  * **free_until_first** ([`bool`](https://docs.python.org/3/builtins/functions.html#bool)) – the provider bills nothing for a call that is stopped before
    its first piece. The person then pays nothing; a cap that counts the most a
    call can have cost still does.

### *class* enlace_metering.selling.Till(\*, ledger, price, policy=None, balance=None, silence_s=120.0, at_once=4, count_tokens=<function most_tokens>, now=<function Till.<lambda>>)

Bases: [`object`](https://docs.python.org/3/builtins/functions.html#object)

Sells answers against one ledger, to whom *policy* and *balance* let in.

[`MeteredModel`](enlace_metering.fuel.html.md#enlace_metering.fuel.MeteredModel) says what the arguments are.

#### *async* check_open(caller)

Refuse while the ledger’s `overall` policy lets no call of *caller* in.

* **Return type:**
  [`None`](https://docs.python.org/3/builtins/constants.html#None)

#### *async* left(caller)

The balance of *caller*.

* **Return type:**
  [`float`](https://docs.python.org/3/builtins/functions.html#float)

#### *async* sell(caller, sale)

The pieces of the answer, then a [`Finish`](#enlace_metering.selling.Finish): its metadata say the `cost`
in USD and, when it was told to the last word, the `usage`.

### *class* enlace_metering.selling.Usage(input_tokens=0, output_tokens=0, finish_reason='stop', cached_tokens=0)

Bases: [`object`](https://docs.python.org/3/builtins/functions.html#object)

What a call used so far, in tokens. A model may say it several times: the last
one counts, and a text that comes after it is counted on top. *finish_reason* is `stop`, `length` or `content-filter`.

One that thinks before it speaks should say it as it goes: nothing else tells what a
call that is given up had used by then.

#### cached_tokens *: [int](https://docs.python.org/3/builtins/functions.html#int)* *= 0*

How many of the input tokens the provider had in a cache, if it bills them less.

### enlace_metering.selling.most_tokens(text)

More tokens than *text* can be: a token is at least one byte.

```pycon
>>> most_tokens("héllo")
6
```

* **Return type:**
  [`int`](https://docs.python.org/3/builtins/functions.html#int)
