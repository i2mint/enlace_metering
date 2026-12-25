# enlace_metering.web

What a route for web pages needs, whatever it says to them.

[`page_app()`](#enlace_metering.web.page_app) is an ASGI app without a framework: it knows the pages that may call by
their `Origin`, asks who is signed in and in which groups, answers a browser’s preflight,
and turns whatever goes wrong into an answer that quotes nobody. `_stream()` sends an
answer as server-sent events and stops it when the page has gone. What the events and the
errors look like is the route’s own ([`AnswerWire`](#enlace_metering.web.AnswerWire)).

### Module Attributes

| [`MAX_BODY`](#enlace_metering.web.MAX_BODY)    | The longest `complete` body read, in bytes.                            |
|--------------------------------------------------------------|------------------------------------------------------------------------|
| [`DFLT_BODY_S`](#enlace_metering.web.DFLT_BODY_S) | How long a page may take to send its request, in seconds.              |
| [`PAGE_S`](#enlace_metering.web.PAGE_S)      | How long a page may take to receive one part of an answer, in seconds. |
| [`PrincipalOf`](#enlace_metering.web.PrincipalOf) | `None` when nobody is signed in.                                       |
| [`GroupsOf`](#enlace_metering.web.GroupsOf)    | The groups that the request's account is in, given its ASGI scope.     |

### Functions

| `event`(data)                                                                                     |                                                                                                                                                                                             |
|---------------------------------------------------------------------------------------------------|---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| [`page_app`](#enlace_metering.web.page_app)(\*, origins, routes, error_body[, ...]) | The ASGI app that answers pages of *origins*.                                                                                                                                               |
| [`read_json`](#enlace_metering.web.read_json)(text)                                  | Its value; a [`ValueError`](https://docs.python.org/3/builtins/exceptions.html#ValueError) for what is no JSON, `NaN` too.                                                                  |
| [`signed_in_groups`](#enlace_metering.web.signed_in_groups)(scope)                          | The groups that enlace_auth's gate put beside the account (`request.state.user_groups`), for [`per_group()`](enlace_metering.policy.html.md#enlace_metering.policy.per_group). |
| [`signed_in_user`](#enlace_metering.web.signed_in_user)(scope)                            | The account enlace_auth's gate found for this request (`request.state.user_id`).                                                                                                            |

### Classes

| [`AnswerWire`](#enlace_metering.web.AnswerWire)(\*args, \*\*kwargs)                    | How an answer is written, as server-sent events (`event()`).            |
|----------------------------------------------------------------------------------------------------|-------------------------------------------------------------------------|
| [`Desk`](#enlace_metering.web.Desk)(\*, origins[, principal_of, groups_of, ...]) | Who may ask, and what they ask: the checks before anything is answered. |
| [`Request`](#enlace_metering.web.Request)(scope, receive, send, path, headers, ...) | One request of a page.                                                  |

### *class* enlace_metering.web.AnswerWire(\*args, \*\*kwargs)

Bases: [`Protocol`](https://docs.python.org/3/library/typing.html#typing.Protocol)

How an answer is written, as server-sent events (`event()`).

#### begin()

What comes before the first piece.

* **Return type:**
  [`bytes`](https://docs.python.org/3/builtins/stdtypes.html#bytes)

#### end(finish)

The end of an answer that came to its end.

* **Return type:**
  [`bytes`](https://docs.python.org/3/builtins/stdtypes.html#bytes)

#### error(refused)

The end of one that did not.

* **Return type:**
  [`bytes`](https://docs.python.org/3/builtins/stdtypes.html#bytes)

#### piece(piece)

One piece; nothing is sent for an empty one. It raises for what is no piece.

* **Return type:**
  [`bytes`](https://docs.python.org/3/builtins/stdtypes.html#bytes)

### enlace_metering.web.DFLT_BODY_S *= 30.0*

How long a page may take to send its request, in seconds.

### *class* enlace_metering.web.Desk(\*, origins, principal_of=<function signed_in_user>, groups_of=<function signed_in_groups>, max_body=262144, body_s=30.0)

Bases: [`object`](https://docs.python.org/3/builtins/functions.html#object)

Who may ask, and what they ask: the checks before anything is answered.

*origins*, *principal_of*, *groups_of*, *max_body* and *body_s* are those of
[`fuel_app()`](enlace_metering.fuel.html.md#enlace_metering.fuel.fuel_app).

#### *async* asked(request, parse)

Who asks to spend, and what: from a page that may, with a JSON body that
*parse* can read (a [`ValueError`](https://docs.python.org/3/builtins/exceptions.html#ValueError) says it cannot).

* **Return type:**
  [`tuple`](https://docs.python.org/3/builtins/stdtypes.html#tuple)[[`Caller`](enlace_metering.selling.html.md#enlace_metering.selling.Caller), [`Any`](https://docs.python.org/3/library/typing.html#typing.Any)]

#### *async* caller(request)

Who is signed in; nobody is a 401.

* **Return type:**
  [`Caller`](enlace_metering.selling.html.md#enlace_metering.selling.Caller)

### enlace_metering.web.GroupsOf

The groups that the request’s account is in, given its ASGI scope.

alias of `Callable`[[[`Mapping`](https://docs.python.org/3/library/typing.html#typing.Mapping)[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str), [`Any`](https://docs.python.org/3/library/typing.html#typing.Any)]], [`Iterable`](https://docs.python.org/3/library/typing.html#typing.Iterable)[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str)] | [`None`](https://docs.python.org/3/builtins/constants.html#None) | [`Awaitable`](https://docs.python.org/3/library/typing.html#typing.Awaitable)[[`Iterable`](https://docs.python.org/3/library/typing.html#typing.Iterable)[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str)] | [`None`](https://docs.python.org/3/builtins/constants.html#None)]]

### enlace_metering.web.MAX_BODY *= 262144*

The longest `complete` body read, in bytes.

### enlace_metering.web.PAGE_S *= 120.0*

How long a page may take to receive one part of an answer, in seconds. One that reads
nothing for so long is gone.

### enlace_metering.web.PrincipalOf

`None` when nobody is signed in.

* **Type:**
  Who the request is from, given its ASGI scope

alias of `Callable`[[[`Mapping`](https://docs.python.org/3/library/typing.html#typing.Mapping)[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str), [`Any`](https://docs.python.org/3/library/typing.html#typing.Any)]], [`str`](https://docs.python.org/3/builtins/stdtypes.html#str) | [`None`](https://docs.python.org/3/builtins/constants.html#None) | [`Awaitable`](https://docs.python.org/3/library/typing.html#typing.Awaitable)[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str) | [`None`](https://docs.python.org/3/builtins/constants.html#None)]]

### *class* enlace_metering.web.Request(scope, receive, send, path, headers, origin, cors=list())

Bases: [`object`](https://docs.python.org/3/builtins/functions.html#object)

One request of a page. *path* is the one under the app’s own place.

### enlace_metering.web.page_app(`*`, origins, routes, error_body, allow_headers='content-type')

The ASGI app that answers pages of *origins*. *routes* gives the handlers of a path
by their methods, none for a path that is not there; *error_body* is what a refusal
says in JSON.

### enlace_metering.web.read_json(text)

Its value; a [`ValueError`](https://docs.python.org/3/builtins/exceptions.html#ValueError) for what is no JSON, `NaN` too.

```pycon
>>> read_json(b'{"a": 1}')
{'a': 1}
```

* **Return type:**
  [`Any`](https://docs.python.org/3/library/typing.html#typing.Any)

### enlace_metering.web.signed_in_groups(scope)

The groups that enlace_auth’s gate put beside the account
(`request.state.user_groups`), for [`per_group()`](enlace_metering.policy.html.md#enlace_metering.policy.per_group).

```pycon
>>> signed_in_groups({"state": {"user_groups": {"staff"}}}), signed_in_groups({})
({'staff'}, ())
```

* **Return type:**
  [`Iterable`](https://docs.python.org/3/library/typing.html#typing.Iterable)[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str)]

### enlace_metering.web.signed_in_user(scope)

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
