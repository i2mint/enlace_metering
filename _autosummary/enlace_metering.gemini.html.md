# enlace_metering.gemini

Google’s `streamGenerateContent`, as far as a page may use it on somebody else’s key.

[`GeminiWire`](#enlace_metering.gemini.GeminiWire) is a [`ChatWire`](enlace_metering.chat.html.md#enlace_metering.chat.ChatWire): it reads what a page
asks, reads what the provider answers, and says what was used. It knows nothing of keys,
money or connections.

**What a page may send is an allow list, at every level** ([`REQUEST`](#enlace_metering.gemini.REQUEST)). Whatever is
not on it refuses the call, since it may have another price than a token of text: pictures
and files (also inside a tool’s answer), search and code tools, a cache, a service tier,
other modalities. The body that goes on is written anew from what was read, so the page’s
own spelling of anything never reaches the provider.

What comes back is written anew too, from the fields of [`ANSWER`](#enlace_metering.gemini.ANSWER); the rest of an
event is dropped.

### Module Attributes

| [`REQUEST`](#enlace_metering.gemini.REQUEST)(value, where, strict)   | What a page may send.          |
|----------------------------------------------------------------------------------|--------------------------------|
| [`ANSWER`](#enlace_metering.gemini.ANSWER)(value, where, strict)    | What of an event is passed on. |

### Functions

| [`ANSWER`](#enlace_metering.gemini.ANSWER)(value, where, strict)   | What of an event is passed on.   |
|---------------------------------------------------------------------------------|----------------------------------|
| [`REQUEST`](#enlace_metering.gemini.REQUEST)(value, where, strict)  | What a page may send.            |

### Classes

| [`GeminiWire`](#enlace_metering.gemini.GeminiWire)(\*[, base_url])   | `POST /models/{model}:streamGenerateContent?alt=sse`, and nothing else of it.   |
|-------------------------------------------------------------------------------|---------------------------------------------------------------------------------|

### enlace_metering.gemini.ANSWER(value, where, strict)

What of an event is passed on.

### *class* enlace_metering.gemini.GeminiWire(`*`, base_url='https://generativelanguage.googleapis.com/v1beta')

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

### enlace_metering.gemini.REQUEST(value, where, strict)

What a page may send.
