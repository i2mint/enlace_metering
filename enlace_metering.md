> built 2026-12-25 22:19 UTC from 76a9ee9 (main) · enlace_metering 0.0.1. Details: build_info.json

# index.html.md

# enlace_metering

Usage tracking **and** credit/quota access-gating for [enlace](https://github.com/i2mint/enlace) MCP connectors — the platform’s “usage & access-policy” layer, sibling to `enlace_auth` (identity) and `enlace_connector` (deploy).

Whether a principal may use a resource is a **strategy** (a pure function), and *recording* what they spent is a **separate** concern from *deciding* whether to let them. That separation is the core design principle (see Research below).

```python
import enlace_metering as em

# 1. record (the meter) — a durable ledger over any MutableMapping (dict here; a
#    dol file store in prod, growing to s3dol/sqldol untouched).
ledger = em.UsageLedger(store={})

# 2. gate (the strategy) — parameterized credit formulas, composable.
policy = em.per_principal(
    {"owner@example.com": em.unlimited()},          # owner: no cap
    default=em.require_all(                          # everyone else:
        em.per_call_cap(2.00),                       #   ≤ $2 per call, AND
        em.credit_cap(                               #   ≤ $20 / calendar month,
            20.00, period="month", started_at_proposed=True,  # calls under way included
        ),
    ),
)

# 3. enforce (the glue) — one FastMCP middleware over EVERY tool call, fail-closed.
#    (needs `pip install enlace_metering[mcp]`)
from enlace_metering import MeteringMiddleware
mw = MeteringMiddleware(
    ledger, policy=policy, allowed={"owner@example.com"},
    estimate_cost=lambda tool, args: 0.50,           # what a call may cost: both caps need it
)
# app = py2mcp.http.mk_http_app(refs, auth=AUTH, middleware=[mw], stateless_http=True)
```

## Why (the three concerns)

| Concern                                  | Where                  | Shape                                         |
|------------------------------------------|------------------------|-----------------------------------------------|
| **Enforce** — may this call proceed?     | `policy`               | pure `GatePolicy = (GateRequest) -> Decision` |
| **Record** — what did it cost?           | `ledger`               | `UsageLedger` over a `MutableMapping`         |
| **Glue** — identity + gate + write-ahead | `middleware` (`[mcp]`) | a FastMCP `Middleware`                        |

A route of your own that spends uses the same two steps as these: `admission.admit` (ask, then write the row) and `admission.settle`.

The gate runs **before** the ledger sees the event — enforcement is a distinct layer from billing. The core (`policy` + `ledger`) is **dependency-free** and unit-testable against a `dict`; only the middleware needs `fastmcp`.

## Policies (the strategy library)

All are constructors returning a `GatePolicy`; compose with `require_all` / `per_principal`.

- `unlimited()` — always allow (record only).
- `credit_cap(usd_per_period, period="month")` — prepaid/metered cap per calendar period (resets on the boundary). `lower_bound_at_proposed=True` (here and on `rolling_window_cap`) counts rows flagged `cost_is_lower_bound` at their call’s `proposed_cost_usd` instead of the recorded ~0 (a call that fails without telling a cost is not flagged: see [Ledger layout]()); `started_at_proposed=True` (on both too) counts the calls under way at their `proposed_cost_usd`: without it, calls sent side by side are each checked against the same sum and can pass the cap together ([more]()). Both are off by default.
- `rolling_window_cap(usd, window=timedelta(days=1))` — sliding-window cap (rate control).
- `per_call_cap(usd)` — reject a single call whose *estimated* cost exceeds `usd`.
- `call_count_cap(n, period="day")` — count-based quota (no cost model needed).
- `rolling_window_calls(n, window=timedelta(minutes=10))` — N calls per sliding window per principal, counted in the shared ledger so it holds across processes (rate limit for free tools).
- `balance_gate(get_balance)` — true prepaid credits: deny when a host-managed balance can’t cover the call.
- `per_principal({email: policy}, default=…)` — tiered plans (owner unlimited, others capped).
- `per_group({"staff": policy, "friends": policy}, default=…)` — by the groups that the host’s login puts a person in. The first one named that they are in decides, so write the most generous first; each person is held to it alone. In none, and no `default`: refused.
- `total_cap(usd, period="month")` and `only_while(is_on)` — over everybody, given to the ledger: see [One limit over everybody]().
- `per_page(policy)` — *policy* for each page’s origin by itself, so that one site cannot use up what a person has for all of them: `require_all(balance_gate(left), per_page(credit_cap(1, period="day")))`.
- `require_all(*policies)` — AND / most-restrictive (first denial wins).

Forward-looking gating (deny a call that *would* cross a cap) needs a proposed-cost estimate — pass `estimate_cost=(tool, args) -> usd|None` to the middleware. Without one, caps block on already-accumulated usage (“you’ve hit your limit”). Pass `is_free_call=(tool, args) -> bool` to keep a capped caller’s free forms (dry-run previews, zero-cost paths): a call it marks free is recorded (`free_call: true`) but skips every policy (cap, call count, tiers). The predicate sees the raw client arguments before the tool’s own coercion, so accept only strict values (`args.get("dry_run") is True`, never truthiness: `"false"` is truthy until the tool coerces it); a free call that then reports a cost is flagged `free_call_spent` and logged. It fails closed (an exception or any non-`True` answer gates the call), and any schema it needs must be looked up server-side, never taken from the client.

### Calls under way

A tool that runs has no cost yet, and an agent sends calls in parallel: thirty calls of $2 at one time all pass `credit_cap(20)`. With `credit_cap(20, started_at_proposed=True)` ten do. What to know:

- **It goes by your estimate.** Give `estimate_cost` the most a call can cost: when the real cost is higher, the cap is passed by the difference, for each call under way. The estimator sees the raw arguments, before the tool’s own coercion. A call without an estimate (`None`; one that fails or is below 0 too, with a warning in the log) or outside `metered_tools` counts once it has ended; one whose estimate is no number is refused.
- **It holds within one process**, for all that share one store object. Several processes on one ledger can each let a call through at the same moment.
- A tool that calls another metered tool needs room for both estimates.
- A killed server leaves its calls under way. `settle_abandoned(ledger, older_than=timedelta(hours=1), tools=["render"])` at start, and now and then, writes them off, at nothing, though the provider may have billed them; `older_than` must be longer than any call can last, and only the `tools` you name are looked at.

### One limit over everybody, and a switch

A key that many people use needs a cap over all of them. It is given to the ledger, once, and holds for every call that is let in through that ledger object:

```python
from pathlib import Path

serving = Path("/srv/ai/serving")                    # serve while this file is there
ledger = em.UsageLedger(
    store,
    remember_settled=True,
    overall=em.require_all(em.only_while(serving.exists), em.total_cap(50, period="month")),
)
limits = em.per_group({
    "staff": em.credit_cap(20, lower_bound_at_proposed=True),
    "friends": em.credit_cap(2, lower_bound_at_proposed=True),    # see "one person" below
})
# em.mk_fuel_proxy(ledger=ledger, policy=limits, …)
```

| Question                                      | Answer                                                                                                                                                                                                                                                                                                                        |
|-----------------------------------------------|-------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| What does `total_cap` count?                  | what everybody spent, calls under way at the most they can cost, and a call whose usage was not told to the end at the most it *can have* cost, though the person pays only for what was seen. So let `call_model` yield its `Usage` last                                                                                     |
| Can one person use it up for everybody?       | yes, up to their own cap, so give each one. With `lower_bound_at_proposed=True` that cap counts broken-off calls as the common one does; without it, somebody who keeps closing answers early pays little, and closes the service. A provider that keeps failing uses it up too: a [`rolling_window_calls`]() slows that down |
| And a call that the provider refused?         | nothing, when `call_model` raises `FuelRefused("busy")`, `"rate_limit"` or another that says no work was done. Any other error before the first word, `declined` too, counts at the most, since nobody knows                                                                                                                  |
| And calls that a killed server left?          | the person no longer pays for them after `settle_abandoned`; the common cap goes on counting them                                                                                                                                                                                                                             |
| Can the calls of two people pass it together? | not within one process: the check and the first record are one step for the whole store                                                                                                                                                                                                                                       |
| When is the switch off?                       | whenever `is_on()` gives anything but `True`, an error too. Then no call starts and a page is told `busy`; calls under way go on to their end. Restart the server to cut them                                                                                                                                                 |
| What if one row cannot be read?               | nobody is served until it is mended: a sum that skips a row is no cap. The log names the row                                                                                                                                                                                                                                  |
| How long does it take?                        | it lists all rows for each call and each hello: with 10,000 of them in files, 0.04 s, and 0.3 s the first time after a start (with `remember_settled=True`)                                                                                                                                                                   |
| MCP tools?                                    | `MeteringMiddleware` refuses such a ledger, since it would not ask it. Tools that spend on the same key are outside this cap and this switch: give them a store, a cap and a switch of their own, and leave them room in the budget                                                                                           |
| May rows be removed?                          | not those of the current period: the sum falls by them                                                                                                                                                                                                                                                                        |
| Is it the most I can be billed?               | it is the most that is let in, by your `price` and your estimates, by months of UTC, in one process. Set a limit at the provider too                                                                                                                                                                                          |

A person’s own cap is one sum over all pages they use; `per_page` is the exception. The groups are those of `groups_of(scope)`, by default the ones enlace_auth found; when they cannot be told, the call is refused.

## Sell model calls to a web page: a `fuel/1` endpoint

A page that uses [byok](https://github.com/addaix/byok) can take its AI from an endpoint that holds the provider’s key, so the page has none. `mk_fuel_proxy` is that endpoint: an ASGI app that speaks byok’s [`fuel/1`](https://github.com/addaix/byok/blob/main/docs/endpoint.md), asks who is signed in, checks what they have left, streams the model’s answer and records what it cost.

```python
from enlace_metering import UsageLedger, mk_fuel_proxy, prepaid_balance
from enlace_metering.fuel import Usage

async def call_model(ask):            # your provider, with your key: ask.model, ask.prompt,
    yield "Hello "                    # ask.system, and ask.max_output_tokens to keep to
    yield "there"
    yield Usage(input_tokens=12, output_tokens=2)

ledger = UsageLedger(store={})
fuel = mk_fuel_proxy(
    ledger=ledger,
    call_model=call_model,
    price=lambda model, used: (used.input_tokens * 1 + used.output_tokens * 5) / 1e6,  # USD
    models=["small-model"],                      # what a page may ask for; the first is the default
    origins=["https://apps.example.com"],        # the pages that may call
    balance=prepaid_balance(ledger, granted=lambda who: 5.00),   # USD bought, less what was spent
    credits_per_usd=100,                         # shown and sold in credits
)
app.mount("/api/fuel", fuel)                     # any ASGI host
```

| Question                                                       | Answer                                                                                                                                                                                                                                                                                                                                                                                                                  |
|----------------------------------------------------------------|-------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| Who pays?                                                      | the account that `principal_of(scope)` names; by default the one enlace_auth signed in. Nobody signed in, or a shared password: 401                                                                                                                                                                                                                                                                                     |
| Which pages?                                                   | those in `origins` only, checked on every call; there is no “any”. With an account from a cookie, pages of the endpoint’s own site: byok sends no cookie to another one                                                                                                                                                                                                                                                 |
| What if calls run side by side?                                | each is recorded at the most it can cost before it runs, so together they cannot pass the balance; the real cost replaces it at the end                                                                                                                                                                                                                                                                                 |
| What if a page closes, or the provider fails half-way?         | the model is stopped. What it told of its usage is counted, and the most that the text since then can have been (`cost_is_lower_bound`), so closing early is no way to pay less. That is too much for English: yield a `Usage` early (many providers tell what they read first) and one at the end, or give your tokenizer as `count_tokens`                                                                            |
| What if the provider refuses the call?                         | an error before any text or `Usage` costs the person nothing, however often a page asks. If your provider bills you for it, yield its `Usage` before you raise, or set a [policy]() on the number of calls                                                                                                                                                                                                              |
| What if the same ledger meters MCP tools?                      | `prepaid_balance` counts a tool under way at its `estimate_cost`; without an estimate, only once it has ended. One that is cancelled counts at the cost it told, or else at its estimate. A tool that calls another metered tool needs credit for both estimates. A killed server leaves its row `started`, at the estimate: name the tool in `settle_abandoned(…, tools=["fuel.complete", "chat.complete", "render"])` |
| What if a model thinks before it speaks?                       | nobody sees that, so a call closed before the first word pays for the prompt only, unless `call_model` yields a `Usage` as it goes                                                                                                                                                                                                                                                                                      |
| How many at once?                                              | four calls of one person (`at_once`); one more is told `rate_limit`                                                                                                                                                                                                                                                                                                                                                     |
| What if the server is killed, or stopped with calls under way? | they may stay at the most they can cost, until `settle_abandoned(ledger, older_than=timedelta(hours=1))` settles them at nothing: run it at start                                                                                                                                                                                                                                                                       |
| What if the ledger, the price or the balance cannot be told?   | no call runs                                                                                                                                                                                                                                                                                                                                                                                                            |
| What does an error say?                                        | one of the wire’s codes. A provider’s own words are neither sent, nor logged, nor recorded                                                                                                                                                                                                                                                                                                                              |

Any [policy]() can stand beside the balance or in its place (`policy=rolling_window_calls(20, window=timedelta(hours=1))`); a full one is told `rate_limit`, and only a balance `no_credit`. A handler of your own can stand behind the wire (`fuel_app(handler, origins=…)`), and the metering can be used without it (`MeteredModel`).

Behind [enlace_auth](https://github.com/i2mint/enlace_auth), a `POST` outside `/api/` needs its `X-CSRF-Token` header (and one under `/api/` too, for an app that says `csrf = true`): give byok’s `endpointSource` a `fetch` that adds it. The balance, the policy and the store are called from several threads. The check and the first record are one step for each person within a process, for endpoints and MCP tools that share one store object; with several worker processes on one ledger, calls in different ones can pass a balance together, by at most what they cost. The store must replace a file in one step (write another, then rename it): a row left half written refuses that person’s later calls. `prepaid_balance` reads all of a person’s rows for each call: past some thousands, use `UsageLedger(store, remember_settled=True)`, which reads each settled row once for as long as that object lives: make one, and share it. (Then a settled row that you correct in place is seen by a running server only when it starts again.)

No provider and no price list ship here: `call_model` and `price` are yours.

## Sell a chat that calls tools: the provider’s own wire

`fuel/1` carries one prompt and a text. A chat with a history and tools can go through `chat_app` instead: the page keeps the SDK it has, takes this route as its base URL and has no key. Google’s `streamGenerateContent` is the wire that ships. It needs `httpx`, the `[chat]` extra: until the first release, `pip install 'enlace_metering[chat] @ git+https://github.com/i2mint/enlace_metering'`.

```python
import os
from pathlib import Path
import enlace_metering as em

serving = Path("/srv/ai/serving")                # serve while this file is there
ledger = em.UsageLedger(
    store,                                       # a durable one: with a dict, a restart forgets every cap
    remember_settled=True,
    overall=em.require_all(em.only_while(serving.exists), em.total_cap(50)),
)

def price(model, used):                          # USD, from your provider's list; thinking is output
    dear = used.input_tokens > 200_000           # if it asks more for a long prompt
    read = (used.input_tokens - used.cached_tokens * 0.75) * (2 if dear else 1)
    return (read + used.output_tokens * 5) / 1e6

chat = em.chat_app(
    wire=em.GeminiWire(),
    key=lambda: os.environ["AI_KEY"],            # read at each call, for one header
    ledger=ledger,                               # give it to the fuel endpoint too: one cap, one switch
    policy=em.credit_cap(2, lower_bound_at_proposed=True),
    price=price,                                 # (model, Usage) -> USD
    models=["small-model"],                      # any other is refused; name only models that write text
    origins=["https://apps.example.com"],
    max_output_tokens=4096,                      # what the model thinks is part of it
)
app.mount("/api/ai/google", chat)
```

```js
const google = createGoogleGenerativeAI({ baseURL: "/api/ai/google", apiKey: "none" }); // @ai-sdk/google
streamText({ model: google("small-model"), tools, messages, maxRetries: 0 });
```

| Question                                            | Answer                                                                                                                                                                                                                                                 |
|-----------------------------------------------------|--------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| Is it an open proxy?                                | no. One address is answered, `POST /models/{model}:streamGenerateContent?alt=sse`, and every field of the request must be on a list. The body is written anew; no header of the page goes on                                                           |
| What goes through?                                  | texts, thoughts, the page’s own tools and their answers, a system text, a JSON schema, the usual settings                                                                                                                                              |
| What does not?                                      | what has another price than tokens of text, or that nobody here can count: pictures, sound and files, search and code tools, caches, service tiers, several answers. The refusal (400) names the field                                                 |
| What does a call cost before it runs?               | each byte of the body as a token, and the whole `max_output_tokens`. Give your tokenizer as `count_tokens` to come closer                                                                                                                              |
| And at the end?                                     | what the provider says was used, thinking included, at your `price`; `used.cached_tokens` are those of the input that it had in a cache                                                                                                                |
| What does a chat with tools cost?                   | each step is a call of its own, and sends the whole history again                                                                                                                                                                                      |
| What if the answer breaks off?                      | the page gets an error event. The person pays what the provider told so far and the text since then, and nothing if it ended before the first event, [as Google bills it](https://ai.google.dev/gemini-api/docs/billing); a common cap counts the most |
| What if an answer does not end?                     | it is stopped after `longest_s` (ten minutes) or 8 MB, or after `silence_s` without a word                                                                                                                                                             |
| What bounds the bill?                               | `total_cap`, for all calls on this ledger. Without it, it is the number of accounts times the cap of each. Set a limit at the provider too                                                                                                             |
| What if the provider says no, or is not there?      | nothing is paid or counted, and the page is told in our words: `rate_limit`, `model`, `failed` for a request it does not take, `busy` for the rest, a key that it does not accept too                                                                  |
| Why `maxRetries: 0`?                                | each try is a call of its own: it counts in the caps, and is paid once the first event has come                                                                                                                                                        |
| Can one person use up the common cap?               | up to their own cap, so give each one with `lower_bound_at_proposed=True`. A call stopped before its first event costs the person nothing but counts at the most in a common cap; a `balance` alone does not hold that back                            |
| Another provider, or another way to reach this one? | write a `ChatWire`; give a `transport` (it must not follow redirects, nor try again)                                                                                                                                                                   |

A [policy]() must be given: `unlimited()` to only record. Who may call, from which pages, how many at once (counted together with the fuel endpoint’s) and what a killed server leaves are as for `fuel/1`, and so is the `X-CSRF-Token` that [enlace_auth](https://github.com/i2mint/enlace_auth) may ask for: give the SDK a `fetch` that adds it.

## Ledger layout

Keyed `{principal}/{YYYY-MM}/{id}.json` so “what did X spend this month” is a cheap subtree scan. The middleware writes **write-ahead** (`started` → `done`/`error` under one id): a costed call never spends on a shared key without a recoverable trace. A call that spends and *then* fails still counts: the `error` row’s `cost_usd` is read off the exception (`partial_spend`: the exception, or a `spend_receipt`/`weave_receipt` it carries (an object or a mapping), anywhere on its cause chain, with a `cost_usd_actual`/`cost_usd` attribute), and `cost_is_lower_bound` marks a row that may undercount. A *done* row is flagged the same way when its result reports `has_unknown_costs: true` (with or without a figure: `cost_usd_actual: null` is recorded as `0.0` and flagged, never read as free; a negative or non-finite figure is skipped and flags the row); an `extract_cost=` override may return a float, `None` or a `PartialSpend`. Override with `extract_partial_spend=`. The store is injected, so it grows from a local `dol.Files` to `s3dol`/`sqldol` without touching callers.

## Caller secrets in error text

A failed call’s error is recorded in the ledger and re-raised to the client, and a provider can quote a key back in it (ElevenLabs does on a 401): the caller’s bring-your-own key, or the connector’s own key. So the middleware passes that text through a **redactor** first, and re-raises a scrubbed stand-in (same type where it can be rebuilt, else `ToolError`) with no chain back to the dirty original.

The default, `redact_secrets`, replaces in one pass, longest first:

- the value of every in-flight request header named like a credential (`Authorization`, `X-<Provider>-Key`, `-Token`, `-Secret`) with `<redacted:{header}>`;
- the value of every environment variable named like one (a `_`-separated `KEY`, `API_KEY`, `TOKEN`, `SECRET`, `PASSWORD` or `PW` segment: `ELEVENLABS_API_KEY`, `FAL_KEY`, `SHARED_PW_X`) with `<redacted:env:{NAME}>`.

So a new BYO-key header or a new provider key in the environment is covered without configuration. For a secret named otherwise, `MeteringMiddleware(ledger, redact=secret_redactor(env_names=["MY_URL_WITH_TOKEN"]))`; any `redact(text) -> text` works. If the redactor raises, the error text is withheld rather than recorded unredacted.

Each secret is also matched URL-encoded and per `:`-separated part (fal keys are `id:secret`), and any env var whose value is a URL with a password in it is redacted whatever its name. Names that describe a credential rather than hold one (`S3_KEY_PREFIX`, `SSH_KEY_PATH`, `TOKEN_URL`, `AWS_ACCESS_KEY_ID`) are left alone. A provider that quotes only a truncated prefix is out of reach.

fastmcp logs a failing tool’s traceback *before* the middleware sees the exception, so the middleware also redacts log records, with the in-flight call’s redactor (`install_log_redaction()`, a chained `LogRecordFactory`, so loggers created later are covered too). By default (`redact_logs="*"`, i.e. `ALL_LOGGERS`) that is **every** record in the process: provider SDKs (`httpx`, `fal_client`, ElevenLabs’ `fern`), the root logger, `uvicorn.error`, `asyncio`, plus what `warnings.warn` shows (`warnings.showwarning` is wrapped, so a warning still goes where it went before), the traceback an uncaught exception prints in any thread, and what an exception ignored in `__del__` prints (`sys.unraisablehook`). A dirty uncaught exception still reaches the previous hook (a crash reporter, say), as a stand-in that prints redacted. A dirty log argument is redacted in place, so formatters that unpack `record.args` (uvicorn’s access log) keep working. To cover records logged at import time too, call `install_log_redaction(namespaces="*")` as the first statement of `server.py`. `redact_logs=("mypkg",)` limits it to fastmcp plus those namespaces, `redact_logs=True` to fastmcp alone, and `redact_logs=False` opts out. The install also wraps `logging.Logger.handle`, so every record routed through any logger is redacted, `extra=` fields included, whichever handler emits it: handlers configured later (uvicorn’s `dictConfig` at `mcp.run()`), `logging.lastResort`, and records that never went through the factory (`logging.makeLogRecord`, a logger class with its own `makeRecord`). `RedactingLogFilter` does the same job for any logger or handler you choose. A caller’s bring-your-own header key is known process-wide while their call is in flight and for a while after (the last `RECENT_CALLS_KEPT` = 64 calls, at most `RECENT_CALLS_SECONDS` = 300 s), so a record logged or an exception raised from a raw `threading.Thread` (which does not inherit the request’s context), even one that outlives the call, is redacted of it too; past those bounds it is not. Out of reach, like a truncated prefix: a key that a formatter shortened before it was logged, such as asyncio’s default exception handler, whose `Handle` repr `reprlib`-truncates a callback’s arguments to head and tail (`'sk-abcde...vwxyz'`), and text a program writes to stderr itself (`print(..., file=sys.stderr)`).

## Install

```bash
pip install enlace_metering           # core: policy + ledger (no deps)
pip install 'enlace_metering[mcp]'    # + the FastMCP middleware
pip install 'enlace_metering[chat]'   # + reaching a provider from chat_app (httpx)
```

## Research — how usage-based metering / quotas are built

The design follows the settled industry pattern: **entitlement/quota enforcement is a
separate layer from the billing meter** — enforcement decides *before* usage is
recorded [1][2]. Common formulas this package parameterizes:

- **Prepaid credits / credit blocks** — buy a bundle, burn down; blocks carry their own
  amount + expiry with priority burn-down [3][4]. → `credit_cap`, `balance_gate`.
- **Metered caps + real-time balance / grace** — per-feature quotas with live balance
  tracking [1][5]. → `credit_cap`, `call_count_cap`.
- **Token-bucket rate limiting** — tokens replenish at a rate; a request costs N; deny
  if insufficient [2]. → `rolling_window_cap` (the sliding-window cousin).

Keeping the decision a pure strategy (not baked into the middleware) is what lets a host
swap “owner unlimited” for “prepaid credits” or “monthly cap” without touching the
connector — the open-closed shape the enlace family favors.

### References

1. Lago. *How to architect billing systems to power usage-based pricing.* [getlago.com/blog/architect-billing-systems](https://getlago.com/blog/architect-billing-systems)
2. OpenMeter. *Metering and billing for AI, API and DevOps.* [github.com/openmeterio/openmeter](https://github.com/openmeterio/openmeter)
3. Kong. *Stop AI token overspend: prepaid credits in Konnect.* [konghq.com/blog/product-releases/metering-billing-prepaid-credits](https://konghq.com/blog/product-releases/metering-billing-prepaid-credits)
4. Solvimon. *AI billing software built for tokens, credits, and inference pricing.* [solvimon.com/blog/6-ai-billing-software-platforms-built-for-credits](https://www.solvimon.com/blog/6-ai-billing-software-platforms-built-for-credits)
5. Zuora. *Metered billing: architecture, metrics, and monetization models.* [zuora.com/glossary/metered-billing](https://www.zuora.com/glossary/metered-billing/)


# api.html.md

# API reference

| [`enlace_metering`](_autosummary/enlace_metering.html.md#module-enlace_metering)   | enlace_metering — usage tracking + credit/quota access-gating for enlace connectors.   |
|-------------------------------------------------------------------------------------------|----------------------------------------------------------------------------------------|


# _autosummary/enlace_metering.html.md

# enlace_metering

enlace_metering — usage tracking + credit/quota access-gating for enlace connectors.

The enlace platform’s “usage & access-policy” layer — the sibling of `enlace_auth`
(identity) and `enlace_connector` (deploy). Three cleanly separated concerns (the
research + sources are in the README):

- [`policy`](_autosummary/enlace_metering.policy.html.md#module-enlace_metering.policy) — the **gate** (strategy): pure `GatePolicy` formulas
  ([`unlimited()`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.unlimited), [`credit_cap()`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.credit_cap),
  [`rolling_window_cap()`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.rolling_window_cap), …) that decide allow/deny *before*
  > a call runs. Enforcement is a distinct layer from recording.
- [`ledger`](_autosummary/enlace_metering.ledger.html.md#module-enlace_metering.ledger) — the **meter** (record): [`UsageLedger`](_autosummary/enlace_metering.ledger.html.md#enlace_metering.ledger.UsageLedger)
  over any `MutableMapping` (a `dol` store in prod → grows to blob storage untouched).
- `middleware` — the FastMCP glue (needs the `[mcp]` extra) tying
  identity → gate → write-ahead ledger, fail-closed.
- [`admission`](_autosummary/enlace_metering.admission.html.md#module-enlace_metering.admission) — the two steps of any route that spends: let a call
  in, and close its row.
- [`fuel`](_autosummary/enlace_metering.fuel.html.md#module-enlace_metering.fuel) — model calls sold as credits: an ASGI endpoint speaking
  the public wire `fuel/1`, gated and recorded by the two above. No dependency.
- [`chat`](_autosummary/enlace_metering.chat.html.md#module-enlace_metering.chat) and [`gemini`](_autosummary/enlace_metering.gemini.html.md#module-enlace_metering.gemini) — a provider’s own
  streaming chat, tools included, passed through on the host’s key (`[chat]` extra).
- [`selling`](_autosummary/enlace_metering.selling.html.md#module-enlace_metering.selling) and [`web`](_autosummary/enlace_metering.web.html.md#module-enlace_metering.web) — what those two routes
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
one that refuses everybody ([`only_while()`](_autosummary/enlace_metering.html.md#enlace_metering.only_while)).

### *class* enlace_metering.GateRequest(principal, ledger, now, proposed_cost_usd=None, tool=None, origin=None, groups=frozenset({}))

Bases: [`object`](https://docs.python.org/3/builtins/functions.html#object)

Everything a policy needs to decide one call.

`ledger` is the usage read-side ([`UsageQuery`](_autosummary/enlace_metering.html.md#enlace_metering.UsageQuery)); `now` is injected
(timezone-aware UTC) so policies are deterministic + testable; `proposed_cost_usd`
is this call’s *estimated* cost when the host can estimate it (else `None` — the
gate then blocks on already-accumulated usage, the “you’ve hit your limit” model);
`tool` is the operation name (for logging / per-tool policies); `origin` is the
page the call comes from, where there is one ([`per_page()`](_autosummary/enlace_metering.html.md#enlace_metering.per_page)); `groups` are the
names of the groups that the host puts this person in ([`per_group()`](_autosummary/enlace_metering.html.md#enlace_metering.per_group)).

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
  [`ChatAsk`](_autosummary/enlace_metering.chat.html.md#enlace_metering.chat.ChatAsk)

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
  [`AsyncIterator`](https://docs.python.org/3/library/typing.html#typing.AsyncIterator)[[`Piece`](_autosummary/enlace_metering.chat.html.md#enlace_metering.chat.Piece)]

#### refusal(status)

What the page is told of the provider’s no.

Google bills no call that it answers with an error, nor one whose prompt it
blocks ([https://ai.google.dev/gemini-api/docs/billing](https://ai.google.dev/gemini-api/docs/billing), seen in December 2026).
For other unusual ends it may bill less than the usage it tells, never more.

* **Return type:**
  [`FuelRefused`](_autosummary/enlace_metering.selling.html.md#enlace_metering.selling.FuelRefused)

### *class* enlace_metering.MeteredModel(\*, ledger, call_model, price, models, policy=None, balance=None, credits_per_usd=None, label='Credits', max_output_tokens=1024, silence_s=120.0, at_once=4, count_tokens=<function most_tokens>, now=<function MeteredModel.<lambda>>)

Bases: [`object`](https://docs.python.org/3/builtins/functions.html#object)

A `FuelHandler` that sells *call_model*’s answers against the ledger.

* **Parameters:**
  * **ledger** ([`UsageLedger`](_autosummary/enlace_metering.ledger.html.md#enlace_metering.ledger.UsageLedger)) – where every call is written, before it runs and once it ended.
  * **call_model** ([`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`Ask`](_autosummary/enlace_metering.fuel.html.md#enlace_metering.fuel.Ask)], [`AsyncIterator`](https://docs.python.org/3/library/typing.html#typing.AsyncIterator)[[`Union`](https://docs.python.org/3/library/typing.html#typing.Union)[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str), [`Usage`](_autosummary/enlace_metering.selling.html.md#enlace_metering.selling.Usage)]]]) – runs a model on an `Ask` whose `model` and
    `max_output_tokens` are set by this class: an async generator of text, and
    of `Usage` whenever the provider tells it. It must keep to that
    `max_output_tokens`, which the credit was checked for. It refuses with
    `FuelRefused`; any other error is `failed`, its words kept here. An
    error before any text or `Usage` costs the person nothing: if your provider
    bills you for such a call, yield its `Usage` before you raise. A cap over
    what may have been spent ([`total_cap()`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.total_cap)) counts
    such an error at the most the call can cost, but one that says the provider
    did no work at nothing: raise `FuelRefused("busy")` or `"rate_limit"`
    then. One request for each call: an SDK that tries again by itself is billed
    for each, so turn that off.
  * **price** ([`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str), [`Usage`](_autosummary/enlace_metering.selling.html.md#enlace_metering.selling.Usage)], [`float`](https://docs.python.org/3/builtins/functions.html#float)]) – `(model, Usage) -> USD`. It must not fall when either count grows.
  * **models** ([`Sequence`](https://docs.python.org/3/library/typing.html#typing.Sequence)[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str)]) – the models a page may name; the first is used for any other name.
  * **policy** ([`Optional`](https://docs.python.org/3/library/typing.html#typing.Optional)[[`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`GateRequest`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.GateRequest)], [`Decision`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.Decision)]]) – a [`GatePolicy`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.GatePolicy) over the most the call can
    cost (default: none but the balance).
  * **balance** ([`Optional`](https://docs.python.org/3/library/typing.html#typing.Optional)[[`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str)], [`float`](https://docs.python.org/3/builtins/functions.html#float)]]) – `principal -> USD` left ([`prepaid_balance()`](_autosummary/enlace_metering.html.md#enlace_metering.prepaid_balance)), shown by the hello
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
route can forget it. [`admission`](_autosummary/enlace_metering.admission.html.md#module-enlace_metering.admission) asks it, for the calls that
come through this object: another ledger over the same store has none unless you
give it one, and two store objects over the same files do not wait for each other.
It is asked with the whole store held, so it must not wait for a person’s rows
([`settle_abandoned`](_autosummary/enlace_metering.fuel.html.md#enlace_metering.fuel.settle_abandoned) does), nor hang.

#### count_since(principal, since, `*`, origin=None)

Number of the principal’s entries at/after `since` (from `origin`).

* **Return type:**
  [`int`](https://docs.python.org/3/builtins/functions.html#int)

#### spend_of_all_since(since, `*`, lower_bound_at_proposed=False, started_at_proposed=False)

What [`spend_since()`](_autosummary/enlace_metering.html.md#enlace_metering.UsageLedger.spend_since) says, of everybody together. One difference: with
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
([`settle_abandoned()`](_autosummary/enlace_metering.fuel.html.md#enlace_metering.fuel.settle_abandoned)). With `started_at_proposed=True` so does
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

[`UsageLedger`](_autosummary/enlace_metering.ledger.html.md#enlace_metering.ledger.UsageLedger) implements this; a test can pass any
object with these two methods. `since` is timezone-aware UTC.

`lower_bound_at_proposed` asks `spend_since` to count rows flagged
`cost_is_lower_bound` at their call’s `proposed_cost_usd` instead of their
recorded figure; `started_at_proposed` asks the same for calls under way, whose
rows have no cost yet. Policies pass each **only when opted in**, so a query object
that knows neither (two positional arguments) keeps working.
[`prepaid_balance()`](_autosummary/enlace_metering.fuel.html.md#enlace_metering.fuel.prepaid_balance) always asks for the second, and
[`per_page()`](_autosummary/enlace_metering.html.md#enlace_metering.per_page) for more (`origin`): they need a
[`UsageLedger`](_autosummary/enlace_metering.ledger.html.md#enlace_metering.ledger.UsageLedger).

### enlace_metering.balance_gate(get_balance)

Deny when a principal’s prepaid balance can’t cover the call.

`get_balance(principal) -> remaining_usd` is host-supplied (a credit store).
Denies if the balance is non-positive, or (when estimable) below the call’s
`proposed_cost_usd`. This is the true prepaid-credits model — burn-down lives in
the host’s balance store; this only gates.

* **Return type:**
  [`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`GateRequest`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.GateRequest)], [`Decision`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.Decision)]

### enlace_metering.call_count_cap(max_calls, `*`, period='day')

Deny once the principal has made `max_calls` in the current calendar `period`.

A count-based quota (no cost model needed) — useful for free/rate-limited tools.

* **Return type:**
  [`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`GateRequest`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.GateRequest)], [`Decision`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.Decision)]

### enlace_metering.chat_app(\*, wire, key, ledger, policy, price, models, origins, transport=None, balance=None, max_output_tokens=4096, count_tokens=<function most_tokens>, silence_s=120.0, longest_s=600.0, at_once=4, principal_of=<function signed_in_user>, groups_of=<function signed_in_groups>, max_body=262144, body_s=30.0, now=<function <lambda>>)

The ASGI app that answers a chat on *wire*, for the pages of *origins*.

* **Parameters:**
  * **wire** ([`ChatWire`](_autosummary/enlace_metering.chat.html.md#enlace_metering.chat.ChatWire)) – the provider’s wire ([`GeminiWire`](_autosummary/enlace_metering.gemini.html.md#enlace_metering.gemini.GeminiWire)).
  * **key** ([`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[], [`str`](https://docs.python.org/3/builtins/stdtypes.html#str)]) – gives the host’s key, at each call. Without one the call is `busy`.
  * **models** ([`Sequence`](https://docs.python.org/3/library/typing.html#typing.Sequence)[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str)]) – the models that a page may name. Any other is refused, since the page
    would show an answer of another model than it asked for. Name only models that
    write text: *max_output_tokens* does not bound what a picture costs.
  * **transport** ([`Optional`](https://docs.python.org/3/library/typing.html#typing.Optional)[[`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`Outgoing`](_autosummary/enlace_metering.chat.html.md#enlace_metering.chat.Outgoing)], [`AsyncContextManager`](https://docs.python.org/3/library/typing.html#typing.AsyncContextManager)[[`Incoming`](_autosummary/enlace_metering.chat.html.md#enlace_metering.chat.Incoming)]]]) – reaches the provider (default: `httpx_transport()`, which needs
    `enlace_metering[chat]`).
  * **count_tokens** ([`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str)], [`int`](https://docs.python.org/3/builtins/functions.html#int)]) – the most tokens of a text; it is given the whole body.
  * **longest_s** ([`float`](https://docs.python.org/3/builtins/functions.html#float)) – how long an answer may take, however much it goes on saying.
  * **policy** ([`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`GateRequest`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.GateRequest)], [`Decision`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.Decision)]) – give a cap with `lower_bound_at_proposed=True`. A call that is stopped
    before its first event costs the person nothing, but counts in a cap over
    everybody: a *balance*, or a cap without that flag, does not hold back
    somebody who does that again and again.

The others are those of [`MeteredModel`](_autosummary/enlace_metering.fuel.html.md#enlace_metering.fuel.MeteredModel) and
[`fuel_app()`](_autosummary/enlace_metering.fuel.html.md#enlace_metering.fuel.fuel_app). A *policy* is asked for here:
[`unlimited()`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.unlimited) to only record.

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
[`settle_abandoned()`](_autosummary/enlace_metering.fuel.html.md#enlace_metering.fuel.settle_abandoned) writes it off. Off by default.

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
  [`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`GateRequest`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.GateRequest)], [`Decision`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.Decision)]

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

The `fuel/1` endpoint that sells a model’s answers: [`fuel_app()`](_autosummary/enlace_metering.html.md#enlace_metering.fuel_app) over a
[`MeteredModel`](_autosummary/enlace_metering.html.md#enlace_metering.MeteredModel) (*metered*: its arguments).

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
  [`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`GateRequest`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.GateRequest)], [`Decision`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.Decision)]

### enlace_metering.per_call_cap(usd)

Deny a single call whose *estimated* cost exceeds `usd`.

Needs `proposed_cost_usd` (the host must estimate); a call with no estimate is
allowed (nothing to compare). Pair with a period cap via [`require_all()`](_autosummary/enlace_metering.html.md#enlace_metering.require_all) to
bound both the per-call blast radius and the cumulative spend.

* **Return type:**
  [`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`GateRequest`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.GateRequest)], [`Decision`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.Decision)]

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
  [`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`GateRequest`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.GateRequest)], [`Decision`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.Decision)]

### enlace_metering.per_page(policy)

*policy* for each page by itself: it sees only what was used from the page’s origin.

So one site cannot use up what a person has for all of them:
`require_all(balance_gate(left), per_page(credit_cap(1, period="day")))`. A call that
comes from no page (an MCP tool) is held against all that the person used.

A balance is not usage, and is the same for every page.

* **Return type:**
  [`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`GateRequest`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.GateRequest)], [`Decision`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.Decision)]

### enlace_metering.per_principal(policies, `*`, default=None)

Route to a per-principal policy (tiered plans): `{email: policy, ...}`.

`default` handles principals not in the map (e.g. owner unlimited, everyone else
a cap: `per_principal({owner: unlimited()}, default=credit_cap(10))`). With no
`default`, an unlisted principal is **denied** (deny-by-default).

* **Return type:**
  [`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`GateRequest`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.GateRequest)], [`Decision`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.Decision)]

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
  [`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`GateRequest`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.GateRequest)], [`Decision`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.Decision)]

### enlace_metering.rolling_window_calls(max_calls, `*`, window)

Deny once the principal has made `max_calls` calls in the trailing `window`.

The sliding-window cousin of [`call_count_cap()`](_autosummary/enlace_metering.html.md#enlace_metering.call_count_cap) (N checks per 10 minutes
rather than per calendar day), and the call-count cousin of
[`rolling_window_cap()`](_autosummary/enlace_metering.html.md#enlace_metering.rolling_window_cap). It counts the principal’s ledger rows, so it holds
across processes that share the ledger, needs no cost model, and suits free
tools: pair it with `metered_tools` or `is_free_call` as needed. The call
being gated is not yet in the ledger, so `max_calls` calls are allowed and
the next is refused until the oldest leaves the window.

* **Return type:**
  [`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`GateRequest`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.GateRequest)], [`Decision`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.Decision)]

### enlace_metering.rolling_window_cap(usd, `*`, window, lower_bound_at_proposed=False, started_at_proposed=False)

Deny once spend in the trailing `window` reaches `usd`.

A sliding window (e.g. `$5` per rolling 24h) rather than a calendar reset —
smoother rate control. Forward-looking when `proposed_cost_usd` is given.

`lower_bound_at_proposed=True` counts rows the meter flagged
`cost_is_lower_bound` (an errored or unmetered call, recorded at about 0) at
their call’s `proposed_cost_usd`, so the cap does not under-count them. Off by
default: the sum is unchanged. `started_at_proposed=True` counts the calls under
way so too, as in [`credit_cap()`](_autosummary/enlace_metering.html.md#enlace_metering.credit_cap); a call belongs to the moment it began, so let
`window` be longer than the longest call.

* **Return type:**
  [`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`GateRequest`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.GateRequest)], [`Decision`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.Decision)]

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
[`total_cap()`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.total_cap), goes on counting them.) *older_than*: longer
than any call can last, or one that still runs is settled too. *tools*: whose calls,
by the `tool` of their rows, by default the fuel endpoint’s and the
chat’s ([`chat_app()`](_autosummary/enlace_metering.chat.html.md#enlace_metering.chat.chat_app)); name your MCP tools too when [`prepaid_balance()`](_autosummary/enlace_metering.html.md#enlace_metering.prepaid_balance)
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

It needs a [`UsageLedger`](_autosummary/enlace_metering.ledger.html.md#enlace_metering.ledger.UsageLedger), which lists all its rows for
each call: give it `remember_settled=True`.

* **Return type:**
  [`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`GateRequest`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.GateRequest)], [`Decision`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.Decision)]

### enlace_metering.unlimited()

Always allow — the meter still records, but nothing is gated (e.g. the owner).

* **Return type:**
  [`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`GateRequest`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.GateRequest)], [`Decision`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.Decision)]

### Modules

| [`admission`](_autosummary/enlace_metering.admission.html.md#module-enlace_metering.admission)   | Letting a call in, and closing its row: what every route that spends has in common.   |
|-----------------------------------------------------------------------------------------------|---------------------------------------------------------------------------------------|
| [`chat`](_autosummary/enlace_metering.chat.html.md#module-enlace_metering.chat)             | A provider's own streaming chat, passed through to a page on the host's key.          |
| [`fuel`](_autosummary/enlace_metering.fuel.html.md#module-enlace_metering.fuel)             | Model calls sold as credits: the public wire `fuel/1` over the ledger and the gate.   |
| [`gemini`](_autosummary/enlace_metering.gemini.html.md#module-enlace_metering.gemini)         | Google's `streamGenerateContent`, as far as a page may use it on somebody else's key. |
| [`ledger`](_autosummary/enlace_metering.ledger.html.md#module-enlace_metering.ledger)         | Durable usage ledger — the *recording* half of metering.                              |
| [`policy`](_autosummary/enlace_metering.policy.html.md#module-enlace_metering.policy)         | Access-gating policies — the *enforcement* half of metering (deny before spend).      |
| [`selling`](_autosummary/enlace_metering.selling.html.md#module-enlace_metering.selling)       | One answer of a model, sold against the ledger, by whichever route it is asked.       |
| [`web`](_autosummary/enlace_metering.web.html.md#module-enlace_metering.web)               | What a route for web pages needs, whatever it says to them.                           |


# _autosummary/enlace_metering.admission.html.md

# enlace_metering.admission

Letting a call in, and closing its row: what every route that spends has in common.

[`admit()`](_autosummary/enlace_metering.admission.html.md#enlace_metering.admission.admit) asks the policy and writes the call’s row, at the most it can cost, as one
step; [`settle()`](_autosummary/enlace_metering.admission.html.md#enlace_metering.admission.settle) replaces that row with what became of the call. Neither knows what
the call is: a prompt, a chat, or a slice of time. They speak of rows and dollars.

Two locks, always in this order: the one on the person’s rows, for what the policy asks
about that person; then, when the ledger has an `overall` policy, the one on the whole
store, for that policy and the writing. So the calls of two people cannot pass a cap over
everybody together, and nobody waits for the balance of somebody else.

Both wait for their locks: from a worker thread only, never on an event loop.

### Functions

| [`admit`](_autosummary/enlace_metering.admission.html.md#enlace_metering.admission.admit)(ledger, policy, row, \*, now[, groups])   | Write *row* as a call that starts, if *policy* and the ledger's `overall` allow it, and give it back as written; else raise [`NotAdmitted`](_autosummary/enlace_metering.admission.html.md#enlace_metering.admission.NotAdmitted).   |
|--------------------------------------------------------------------------------------------------|---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| [`settle`](_autosummary/enlace_metering.admission.html.md#enlace_metering.admission.settle)(ledger, row, fields)                     | Replace *row* by itself with *fields*: how the call ended, and its `cost_usd`.                                                                                                              |

### Exceptions

| [`NotAdmitted`](_autosummary/enlace_metering.admission.html.md#enlace_metering.admission.NotAdmitted)(decision)   | A call that a policy refused, with its *decision*.   |
|--------------------------------------------------------------------------|------------------------------------------------------|

### *exception* enlace_metering.admission.NotAdmitted(decision)

Bases: [`Exception`](https://docs.python.org/3/builtins/exceptions.html#Exception)

A call that a policy refused, with its *decision*.

### enlace_metering.admission.admit(ledger, policy, row, `*`, now, groups=frozenset({}))

Write *row* as a call that starts, if *policy* and the ledger’s `overall` allow
it, and give it back as written; else raise [`NotAdmitted`](_autosummary/enlace_metering.admission.html.md#enlace_metering.admission.NotAdmitted).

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


# _autosummary/enlace_metering.chat.html.md

# enlace_metering.chat

A provider’s own streaming chat, passed through to a page on the host’s key.

`fuel/1` ([`fuel`](_autosummary/enlace_metering.fuel.html.md#module-enlace_metering.fuel)) carries one prompt and a text. A chat that calls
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

It is no open proxy. A [`ChatWire`](_autosummary/enlace_metering.chat.html.md#enlace_metering.chat.ChatWire) says which one address is answered, refuses every
field of a request it does not know, writes the body anew, and passes on only the fields
of an answer that it knows. No header of the page reaches the provider and none of the
provider’s reaches the page. An error is told in the wire’s own shape, in our words.

A call is let in, counted and settled as in `fuel/1` ([`selling`](_autosummary/enlace_metering.selling.html.md#module-enlace_metering.selling)).
An answer that stops before the provider says that it has ended is one that broke off.

The key goes into one header of one request. It is not logged, and an event of an answer
in which it stands is not passed on; a provider that sent it letter by letter would not be
noticed before the last one.

### Module Attributes

| [`CHAT_TOOL`](_autosummary/enlace_metering.chat.html.md#enlace_metering.chat.CHAT_TOOL)   | What a call is in the ledger.                                      |
|--------------------------------------------------------------|--------------------------------------------------------------------|
| [`Transport`](_autosummary/enlace_metering.chat.html.md#enlace_metering.chat.Transport)   | Sends a request and gives the answer while the `async with` lasts. |

### Functions

| [`chat_app`](_autosummary/enlace_metering.chat.html.md#enlace_metering.chat.chat_app)(\*, wire, key, ledger, policy, ...)   | The ASGI app that answers a chat on *wire*, for the pages of *origins*.   |
|-------------------------------------------------------------------------------------------------|---------------------------------------------------------------------------|
| [`httpx_transport`](_autosummary/enlace_metering.chat.html.md#enlace_metering.chat.httpx_transport)(request)                       | The default [`Transport`](_autosummary/enlace_metering.chat.html.md#enlace_metering.chat.Transport).   |
| [`sse_data`](_autosummary/enlace_metering.chat.html.md#enlace_metering.chat.sse_data)(chunks)                               | The `data` of each server-sent event.                                     |

### Classes

| [`ChatAsk`](_autosummary/enlace_metering.chat.html.md#enlace_metering.chat.ChatAsk)(model, body, max_output_tokens)   | What a page asks: a listed *model*, and a *body* that the wire wrote itself.                            |
|--------------------------------------------------------------------------------------------|---------------------------------------------------------------------------------------------------------|
| [`ChatWire`](_autosummary/enlace_metering.chat.html.md#enlace_metering.chat.ChatWire)(\*args, \*\*kwargs)              | One provider's streaming chat.                                                                          |
| [`Incoming`](_autosummary/enlace_metering.chat.html.md#enlace_metering.chat.Incoming)(status, kind, chunks)            | The provider's answer: its *status*, its content type, and its bytes as they come.                      |
| [`Outgoing`](_autosummary/enlace_metering.chat.html.md#enlace_metering.chat.Outgoing)(url, headers, body)              | One request to the provider.                                                                            |
| [`Piece`](_autosummary/enlace_metering.chat.html.md#enlace_metering.chat.Piece)(frame, said)                        | One event of the answer: the *frame* that the page gets (empty: none), and what it *said* for the bill. |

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
  [`ChatAsk`](_autosummary/enlace_metering.chat.html.md#enlace_metering.chat.ChatAsk)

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
  [`AsyncIterator`](https://docs.python.org/3/library/typing.html#typing.AsyncIterator)[[`Piece`](_autosummary/enlace_metering.chat.html.md#enlace_metering.chat.Piece)]

#### refusal(status)

What the page is told when the provider answers with *status*, not 200.

* **Return type:**
  [`FuelRefused`](_autosummary/enlace_metering.selling.html.md#enlace_metering.selling.FuelRefused)

#### request(ask, key)

The request to the provider, with the host’s *key*.

* **Return type:**
  [`Outgoing`](_autosummary/enlace_metering.chat.html.md#enlace_metering.chat.Outgoing)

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

alias of `Callable`[[[`Outgoing`](_autosummary/enlace_metering.chat.html.md#enlace_metering.chat.Outgoing)], [`AsyncContextManager`](https://docs.python.org/3/library/typing.html#typing.AsyncContextManager)[[`Incoming`](_autosummary/enlace_metering.chat.html.md#enlace_metering.chat.Incoming)]]

### enlace_metering.chat.chat_app(\*, wire, key, ledger, policy, price, models, origins, transport=None, balance=None, max_output_tokens=4096, count_tokens=<function most_tokens>, silence_s=120.0, longest_s=600.0, at_once=4, principal_of=<function signed_in_user>, groups_of=<function signed_in_groups>, max_body=262144, body_s=30.0, now=<function <lambda>>)

The ASGI app that answers a chat on *wire*, for the pages of *origins*.

* **Parameters:**
  * **wire** ([`ChatWire`](_autosummary/enlace_metering.chat.html.md#enlace_metering.chat.ChatWire)) – the provider’s wire ([`GeminiWire`](_autosummary/enlace_metering.gemini.html.md#enlace_metering.gemini.GeminiWire)).
  * **key** ([`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[], [`str`](https://docs.python.org/3/builtins/stdtypes.html#str)]) – gives the host’s key, at each call. Without one the call is `busy`.
  * **models** ([`Sequence`](https://docs.python.org/3/library/typing.html#typing.Sequence)[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str)]) – the models that a page may name. Any other is refused, since the page
    would show an answer of another model than it asked for. Name only models that
    write text: *max_output_tokens* does not bound what a picture costs.
  * **transport** ([`Optional`](https://docs.python.org/3/library/typing.html#typing.Optional)[[`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`Outgoing`](_autosummary/enlace_metering.chat.html.md#enlace_metering.chat.Outgoing)], [`AsyncContextManager`](https://docs.python.org/3/library/typing.html#typing.AsyncContextManager)[[`Incoming`](_autosummary/enlace_metering.chat.html.md#enlace_metering.chat.Incoming)]]]) – reaches the provider (default: [`httpx_transport()`](_autosummary/enlace_metering.chat.html.md#enlace_metering.chat.httpx_transport), which needs
    `enlace_metering[chat]`).
  * **count_tokens** ([`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str)], [`int`](https://docs.python.org/3/builtins/functions.html#int)]) – the most tokens of a text; it is given the whole body.
  * **longest_s** ([`float`](https://docs.python.org/3/builtins/functions.html#float)) – how long an answer may take, however much it goes on saying.
  * **policy** ([`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`GateRequest`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.GateRequest)], [`Decision`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.Decision)]) – give a cap with `lower_bound_at_proposed=True`. A call that is stopped
    before its first event costs the person nothing, but counts in a cap over
    everybody: a *balance*, or a cap without that flag, does not hold back
    somebody who does that again and again.

The others are those of [`MeteredModel`](_autosummary/enlace_metering.fuel.html.md#enlace_metering.fuel.MeteredModel) and
[`fuel_app()`](_autosummary/enlace_metering.fuel.html.md#enlace_metering.fuel.fuel_app). A *policy* is asked for here:
[`unlimited()`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.unlimited) to only record.

### enlace_metering.chat.httpx_transport(request)

The default [`Transport`](_autosummary/enlace_metering.chat.html.md#enlace_metering.chat.Transport). It reads no proxy or password from the host’s
environment, logs nothing, and has no limit of its own on silence: the route has one.
A provider that cannot be reached is `busy`, and has done no work.

* **Return type:**
  [`AsyncIterator`](https://docs.python.org/3/library/typing.html#typing.AsyncIterator)[[`Incoming`](_autosummary/enlace_metering.chat.html.md#enlace_metering.chat.Incoming)]

### *async* enlace_metering.chat.sse_data(chunks)

The `data` of each server-sent event. What comes after the last blank line is no
whole event, and is left.

* **Return type:**
  [`AsyncIterator`](https://docs.python.org/3/library/typing.html#typing.AsyncIterator)[[`bytes`](https://docs.python.org/3/builtins/stdtypes.html#bytes)]


# _autosummary/enlace_metering.fuel.html.md

# enlace_metering.fuel

Model calls sold as credits: the public wire `fuel/1` over the ledger and the gate.

A web page can take AI “fuel” from an endpoint that holds the credential itself, so the
page sends no key. The wire is `fuel/1` (its contract: `docs/endpoint.md` of
[https://github.com/addaix/byok](https://github.com/addaix/byok)): `GET hello` says a label, a unit and a balance;
`POST complete` takes a prompt and streams the answer. This module is the server side,
in two parts that know nothing of each other’s business:

- [`fuel_app()`](_autosummary/enlace_metering.fuel.html.md#enlace_metering.fuel.fuel_app), the wire: an ASGI app with the two routes. It checks the page’s
  `Origin` and the body, asks *principal_of* who is calling, and turns what a
  [`FuelHandler`](_autosummary/enlace_metering.fuel.html.md#enlace_metering.fuel.FuelHandler) yields into the stream. It counts nothing.
- [`MeteredModel`](_autosummary/enlace_metering.fuel.html.md#enlace_metering.fuel.MeteredModel), a handler: it prices a call, asks the policy, writes the call in
  the [`UsageLedger`](_autosummary/enlace_metering.ledger.html.md#enlace_metering.ledger.UsageLedger) before it runs, streams the model’s
  answer and settles the row with what was really used.

[`mk_fuel_proxy()`](_autosummary/enlace_metering.fuel.html.md#enlace_metering.fuel.mk_fuel_proxy) puts the second behind the first:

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
[`settle_abandoned()`](_autosummary/enlace_metering.fuel.html.md#enlace_metering.fuel.settle_abandoned) is run.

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

| [`FUEL_WIRE`](_autosummary/enlace_metering.fuel.html.md#enlace_metering.fuel.FUEL_WIRE)   | The wire version spoken here.                                                                    |
|--------------------------------------------------------------|--------------------------------------------------------------------------------------------------|
| [`CallModel`](_autosummary/enlace_metering.fuel.html.md#enlace_metering.fuel.CallModel)   | pieces of text, and [`Usage`](_autosummary/enlace_metering.fuel.html.md#enlace_metering.fuel.Usage) whenever it is known. |

### Functions

| [`fuel_app`](_autosummary/enlace_metering.fuel.html.md#enlace_metering.fuel.fuel_app)(handler, \*, origins[, ...])           | The ASGI app that speaks `fuel/1` for *handler*: `GET /hello`, `POST /complete`.                                                                                                                                 |
|--------------------------------------------------------------------------------------------------|------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| [`mk_fuel_proxy`](_autosummary/enlace_metering.fuel.html.md#enlace_metering.fuel.mk_fuel_proxy)(\*, origins[, principal_of, ...]) | The `fuel/1` endpoint that sells a model's answers: [`fuel_app()`](_autosummary/enlace_metering.fuel.html.md#enlace_metering.fuel.fuel_app) over a [`MeteredModel`](_autosummary/enlace_metering.fuel.html.md#enlace_metering.fuel.MeteredModel) (*metered*: its arguments). |
| [`most_tokens`](_autosummary/enlace_metering.fuel.html.md#enlace_metering.fuel.most_tokens)(text)                               | More tokens than *text* can be: a token is at least one byte.                                                                                                                                                    |
| [`parse_ask`](_autosummary/enlace_metering.fuel.html.md#enlace_metering.fuel.parse_ask)(body)                                 | The `complete` body as an [`Ask`](_autosummary/enlace_metering.fuel.html.md#enlace_metering.fuel.Ask); a [`ValueError`](https://docs.python.org/3/builtins/exceptions.html#ValueError) says what is wrong.                              |
| [`prepaid_balance`](_autosummary/enlace_metering.fuel.html.md#enlace_metering.fuel.prepaid_balance)(ledger, granted)                | What is left of the USD *granted* to a principal once the ledger's rows are paid.                                                                                                                                |
| [`settle_abandoned`](_autosummary/enlace_metering.fuel.html.md#enlace_metering.fuel.settle_abandoned)(ledger, \*, older_than[, ...]) | Settle at nothing the calls that a process left at their highest price when it was killed, and say how many.                                                                                                     |
| [`signed_in_groups`](_autosummary/enlace_metering.fuel.html.md#enlace_metering.fuel.signed_in_groups)(scope)                         | The groups that enlace_auth's gate put beside the account (`request.state.user_groups`), for [`per_group()`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.per_group).                      |
| [`signed_in_user`](_autosummary/enlace_metering.fuel.html.md#enlace_metering.fuel.signed_in_user)(scope)                           | The account enlace_auth's gate found for this request (`request.state.user_id`).                                                                                                                                 |

### Classes

| [`Ask`](_autosummary/enlace_metering.fuel.html.md#enlace_metering.fuel.Ask)(prompt[, system, model, max_output_tokens])   | One `complete` request, its fields checked.                                                                          |
|----------------------------------------------------------------------------------------------------|----------------------------------------------------------------------------------------------------------------------|
| [`Caller`](_autosummary/enlace_metering.fuel.html.md#enlace_metering.fuel.Caller)(principal[, origin, groups])               | Who is asking: the signed-in *principal*, on a page of *origin*, in *groups*.                                        |
| [`Finish`](_autosummary/enlace_metering.fuel.html.md#enlace_metering.fuel.Finish)([reason, metadata])                        | The end of an answer: what the wire's `finish` event says.                                                           |
| [`FuelHandler`](_autosummary/enlace_metering.fuel.html.md#enlace_metering.fuel.FuelHandler)(\*args, \*\*kwargs)                   | What [`fuel_app()`](_autosummary/enlace_metering.fuel.html.md#enlace_metering.fuel.fuel_app) needs behind it.                                    |
| [`MeteredModel`](_autosummary/enlace_metering.fuel.html.md#enlace_metering.fuel.MeteredModel)(\*, ledger, call_model, price, ...)  | A [`FuelHandler`](_autosummary/enlace_metering.fuel.html.md#enlace_metering.fuel.FuelHandler) that sells *call_model*'s answers against the ledger. |
| [`Usage`](_autosummary/enlace_metering.fuel.html.md#enlace_metering.fuel.Usage)([input_tokens, output_tokens, ...])         | What a call used so far, in tokens.                                                                                  |

### Exceptions

| [`FuelRefused`](_autosummary/enlace_metering.fuel.html.md#enlace_metering.fuel.FuelRefused)(code, \*[, status, sentence, no_work])   | A call that is not answered, with the wire's *code* (one of `REFUSALS`).   |
|-------------------------------------------------------------------------------------------------------|----------------------------------------------------------------------------|

### *class* enlace_metering.fuel.Ask(prompt, system=None, model=None, max_output_tokens=None)

Bases: [`object`](https://docs.python.org/3/builtins/functions.html#object)

One `complete` request, its fields checked. *model* is only a wish.

### enlace_metering.fuel.CallModel

pieces of text, and [`Usage`](_autosummary/enlace_metering.fuel.html.md#enlace_metering.fuel.Usage) whenever it is known.

* **Type:**
  Runs a model

alias of `Callable`[[[`Ask`](_autosummary/enlace_metering.fuel.html.md#enlace_metering.fuel.Ask)], [`AsyncIterator`](https://docs.python.org/3/library/typing.html#typing.AsyncIterator)[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str) | [`Usage`](_autosummary/enlace_metering.selling.html.md#enlace_metering.selling.Usage)]]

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

What [`fuel_app()`](_autosummary/enlace_metering.fuel.html.md#enlace_metering.fuel.fuel_app) needs behind it. Both refuse with [`FuelRefused`](_autosummary/enlace_metering.fuel.html.md#enlace_metering.fuel.FuelRefused).

#### complete(caller, ask)

The pieces of the answer, then a [`Finish`](_autosummary/enlace_metering.fuel.html.md#enlace_metering.fuel.Finish). Closed early on a cancel.

* **Return type:**
  [`AsyncIterator`](https://docs.python.org/3/library/typing.html#typing.AsyncIterator)[[`Union`](https://docs.python.org/3/library/typing.html#typing.Union)[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str), [`Finish`](_autosummary/enlace_metering.selling.html.md#enlace_metering.selling.Finish)]]

#### *async* hello(caller)

The `fuel` object without its `wire`: `label`, `unit`, `balance`…

* **Return type:**
  [`Mapping`](https://docs.python.org/3/library/typing.html#typing.Mapping)[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str), [`Any`](https://docs.python.org/3/library/typing.html#typing.Any)]

### *exception* enlace_metering.fuel.FuelRefused(code, `*`, status=None, sentence=None, no_work=None)

Bases: [`Exception`](https://docs.python.org/3/builtins/exceptions.html#Exception)

A call that is not answered, with the wire’s *code* (one of `REFUSALS`).
*sentence*, if given, is what the page is told. *no_work*: whether it says that the
provider did nothing that it bills; by default its code tells.

```pycon
>>> FuelRefused("no_credit").status, FuelRefused("what?").code
(402, 'failed')
```

### *class* enlace_metering.fuel.MeteredModel(\*, ledger, call_model, price, models, policy=None, balance=None, credits_per_usd=None, label='Credits', max_output_tokens=1024, silence_s=120.0, at_once=4, count_tokens=<function most_tokens>, now=<function MeteredModel.<lambda>>)

Bases: [`object`](https://docs.python.org/3/builtins/functions.html#object)

A [`FuelHandler`](_autosummary/enlace_metering.fuel.html.md#enlace_metering.fuel.FuelHandler) that sells *call_model*’s answers against the ledger.

* **Parameters:**
  * **ledger** ([`UsageLedger`](_autosummary/enlace_metering.ledger.html.md#enlace_metering.ledger.UsageLedger)) – where every call is written, before it runs and once it ended.
  * **call_model** ([`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`Ask`](_autosummary/enlace_metering.fuel.html.md#enlace_metering.fuel.Ask)], [`AsyncIterator`](https://docs.python.org/3/library/typing.html#typing.AsyncIterator)[[`Union`](https://docs.python.org/3/library/typing.html#typing.Union)[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str), [`Usage`](_autosummary/enlace_metering.selling.html.md#enlace_metering.selling.Usage)]]]) – runs a model on an [`Ask`](_autosummary/enlace_metering.fuel.html.md#enlace_metering.fuel.Ask) whose `model` and
    `max_output_tokens` are set by this class: an async generator of text, and
    of [`Usage`](_autosummary/enlace_metering.fuel.html.md#enlace_metering.fuel.Usage) whenever the provider tells it. It must keep to that
    `max_output_tokens`, which the credit was checked for. It refuses with
    [`FuelRefused`](_autosummary/enlace_metering.fuel.html.md#enlace_metering.fuel.FuelRefused); any other error is `failed`, its words kept here. An
    error before any text or `Usage` costs the person nothing: if your provider
    bills you for such a call, yield its `Usage` before you raise. A cap over
    what may have been spent ([`total_cap()`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.total_cap)) counts
    such an error at the most the call can cost, but one that says the provider
    did no work at nothing: raise `FuelRefused("busy")` or `"rate_limit"`
    then. One request for each call: an SDK that tries again by itself is billed
    for each, so turn that off.
  * **price** ([`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str), [`Usage`](_autosummary/enlace_metering.selling.html.md#enlace_metering.selling.Usage)], [`float`](https://docs.python.org/3/builtins/functions.html#float)]) – `(model, Usage) -> USD`. It must not fall when either count grows.
  * **models** ([`Sequence`](https://docs.python.org/3/library/typing.html#typing.Sequence)[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str)]) – the models a page may name; the first is used for any other name.
  * **policy** ([`Optional`](https://docs.python.org/3/library/typing.html#typing.Optional)[[`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`GateRequest`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.GateRequest)], [`Decision`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.Decision)]]) – a [`GatePolicy`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.GatePolicy) over the most the call can
    cost (default: none but the balance).
  * **balance** ([`Optional`](https://docs.python.org/3/library/typing.html#typing.Optional)[[`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str)], [`float`](https://docs.python.org/3/builtins/functions.html#float)]]) – `principal -> USD` left ([`prepaid_balance()`](_autosummary/enlace_metering.fuel.html.md#enlace_metering.fuel.prepaid_balance)), shown by the hello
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

### *class* enlace_metering.fuel.Usage(input_tokens=0, output_tokens=0, finish_reason='stop', cached_tokens=0)

Bases: [`object`](https://docs.python.org/3/builtins/functions.html#object)

What a call used so far, in tokens. A model may say it several times: the last
one counts, and a text that comes after it is counted on top. *finish_reason* is `stop`, `length` or `content-filter`.

One that thinks before it speaks should say it as it goes: nothing else tells what a
call that is given up had used by then.

#### cached_tokens *: [int](https://docs.python.org/3/builtins/functions.html#int)* *= 0*

How many of the input tokens the provider had in a cache, if it bills them less.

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

The `fuel/1` endpoint that sells a model’s answers: [`fuel_app()`](_autosummary/enlace_metering.fuel.html.md#enlace_metering.fuel.fuel_app) over a
[`MeteredModel`](_autosummary/enlace_metering.fuel.html.md#enlace_metering.fuel.MeteredModel) (*metered*: its arguments).

### enlace_metering.fuel.most_tokens(text)

More tokens than *text* can be: a token is at least one byte.

```pycon
>>> most_tokens("héllo")
6
```

* **Return type:**
  [`int`](https://docs.python.org/3/builtins/functions.html#int)

### enlace_metering.fuel.parse_ask(body)

The `complete` body as an [`Ask`](_autosummary/enlace_metering.fuel.html.md#enlace_metering.fuel.Ask); a [`ValueError`](https://docs.python.org/3/builtins/exceptions.html#ValueError) says what is wrong.

```pycon
>>> parse_ask(b'{"wire": "fuel/1", "prompt": "Hi", "maxOutputTokens": 9}')
Ask(prompt='Hi', system=None, model=None, max_output_tokens=9)
>>> parse_ask(b'{"prompt": "Hi"}')
Traceback (most recent call last):
  ...
ValueError: the body must say "wire": "fuel/1"
```

* **Return type:**
  [`Ask`](_autosummary/enlace_metering.fuel.html.md#enlace_metering.fuel.Ask)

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

### enlace_metering.fuel.settle_abandoned(ledger, \*, older_than, tools=('fuel.complete', 'chat.complete'), now=<function <lambda>>)

Settle at nothing the calls that a process left at their highest price when it was
killed, and say how many.

Nobody knows what they used, and the person did not end them. (A cap over everybody,
[`total_cap()`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.total_cap), goes on counting them.) *older_than*: longer
than any call can last, or one that still runs is settled too. *tools*: whose calls,
by the `tool` of their rows, by default the fuel endpoint’s and the
chat’s ([`chat_app()`](_autosummary/enlace_metering.chat.html.md#enlace_metering.chat.chat_app)); name your MCP tools too when [`prepaid_balance()`](_autosummary/enlace_metering.fuel.html.md#enlace_metering.fuel.prepaid_balance)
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
(`request.state.user_groups`), for [`per_group()`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.per_group).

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


# _autosummary/enlace_metering.gemini.html.md

# enlace_metering.gemini

Google’s `streamGenerateContent`, as far as a page may use it on somebody else’s key.

[`GeminiWire`](_autosummary/enlace_metering.gemini.html.md#enlace_metering.gemini.GeminiWire) is a [`ChatWire`](_autosummary/enlace_metering.chat.html.md#enlace_metering.chat.ChatWire): it reads what a page
asks, reads what the provider answers, and says what was used. It knows nothing of keys,
money or connections.

**What a page may send is an allow list, at every level** ([`REQUEST`](_autosummary/enlace_metering.gemini.html.md#enlace_metering.gemini.REQUEST)). Whatever is
not on it refuses the call, since it may have another price than a token of text: pictures
and files (also inside a tool’s answer), search and code tools, a cache, a service tier,
other modalities. The body that goes on is written anew from what was read, so the page’s
own spelling of anything never reaches the provider.

What comes back is written anew too, from the fields of [`ANSWER`](_autosummary/enlace_metering.gemini.html.md#enlace_metering.gemini.ANSWER); the rest of an
event is dropped.

### Module Attributes

| [`REQUEST`](_autosummary/enlace_metering.gemini.html.md#enlace_metering.gemini.REQUEST)(value, where, strict)   | What a page may send.          |
|----------------------------------------------------------------------------------|--------------------------------|
| [`ANSWER`](_autosummary/enlace_metering.gemini.html.md#enlace_metering.gemini.ANSWER)(value, where, strict)    | What of an event is passed on. |

### Functions

| [`ANSWER`](_autosummary/enlace_metering.gemini.html.md#enlace_metering.gemini.ANSWER)(value, where, strict)   | What of an event is passed on.   |
|---------------------------------------------------------------------------------|----------------------------------|
| [`REQUEST`](_autosummary/enlace_metering.gemini.html.md#enlace_metering.gemini.REQUEST)(value, where, strict)  | What a page may send.            |

### Classes

| [`GeminiWire`](_autosummary/enlace_metering.gemini.html.md#enlace_metering.gemini.GeminiWire)(\*[, base_url])   | `POST /models/{model}:streamGenerateContent?alt=sse`, and nothing else of it.   |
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
  [`ChatAsk`](_autosummary/enlace_metering.chat.html.md#enlace_metering.chat.ChatAsk)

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
  [`AsyncIterator`](https://docs.python.org/3/library/typing.html#typing.AsyncIterator)[[`Piece`](_autosummary/enlace_metering.chat.html.md#enlace_metering.chat.Piece)]

#### refusal(status)

What the page is told of the provider’s no.

Google bills no call that it answers with an error, nor one whose prompt it
blocks ([https://ai.google.dev/gemini-api/docs/billing](https://ai.google.dev/gemini-api/docs/billing), seen in December 2026).
For other unusual ends it may bill less than the usage it tells, never more.

* **Return type:**
  [`FuelRefused`](_autosummary/enlace_metering.selling.html.md#enlace_metering.selling.FuelRefused)

### enlace_metering.gemini.REQUEST(value, where, strict)

What a page may send.


# _autosummary/enlace_metering.ledger.html.md

# enlace_metering.ledger

Durable usage ledger — the *recording* half of metering.

Records one entry per metered call into an injected `MutableMapping` (a `dol`
file store in prod — which grows to `s3dol` / `sqldol` untouched; a plain
`dict` in tests), keyed `{principal}/{YYYY-MM}/{id}.json` so “what did X spend
this month” is a cheap subtree scan. Implements
[`enlace_metering.policy.UsageQuery`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.UsageQuery) (`spend_since` / `count_since`) so
policies gate on real accumulated usage.

**Storage-agnostic** — any `MutableMapping`; there is no `dol` dependency (the
store is dependency-injected). *Every* key component is traversal-checked, so neither
a hostile identity nor a hostile operation name can escape the ledger prefix.

### Functions

| [`safe_principal`](_autosummary/enlace_metering.ledger.html.md#enlace_metering.ledger.safe_principal)(principal)             | A traversal-safe, lowercased key component for a principal (email / `sub`).   |
|----------------------------------------------------------------------------------------|-------------------------------------------------------------------------------|
| [`safe_key_component`](_autosummary/enlace_metering.ledger.html.md#enlace_metering.ledger.safe_key_component)(value, \*[, what]) | A traversal-safe key component: reject empty, separators, `.`/`..`, NUL.      |

### Classes

| [`UsageLedger`](_autosummary/enlace_metering.ledger.html.md#enlace_metering.ledger.UsageLedger)(store[, remember_settled, ...])   | Append/overwrite usage ledger over an injected `MutableMapping`.   |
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
route can forget it. [`admission`](_autosummary/enlace_metering.admission.html.md#module-enlace_metering.admission) asks it, for the calls that
come through this object: another ledger over the same store has none unless you
give it one, and two store objects over the same files do not wait for each other.
It is asked with the whole store held, so it must not wait for a person’s rows
([`settle_abandoned`](_autosummary/enlace_metering.fuel.html.md#enlace_metering.fuel.settle_abandoned) does), nor hang.

#### count_since(principal, since, `*`, origin=None)

Number of the principal’s entries at/after `since` (from `origin`).

* **Return type:**
  [`int`](https://docs.python.org/3/builtins/functions.html#int)

#### spend_of_all_since(since, `*`, lower_bound_at_proposed=False, started_at_proposed=False)

What [`spend_since()`](_autosummary/enlace_metering.ledger.html.md#enlace_metering.ledger.UsageLedger.spend_since) says, of everybody together. One difference: with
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
([`settle_abandoned()`](_autosummary/enlace_metering.fuel.html.md#enlace_metering.fuel.settle_abandoned)). With `started_at_proposed=True` so does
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


# _autosummary/enlace_metering.policy.html.md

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
policy reads usage through the small [`UsageQuery`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.UsageQuery) protocol (which
[`UsageLedger`](_autosummary/enlace_metering.ledger.html.md#enlace_metering.ledger.UsageLedger) implements) and returns a
[`Decision`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.Decision). That keeps the formulas unit-testable against a dict and reusable
outside any connector.

Progressive disclosure: default to [`unlimited()`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.unlimited) or a single
[`credit_cap()`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.credit_cap); compose with [`require_all()`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.require_all) / [`per_principal()`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.per_principal) for
tiered plans (e.g. the owner unlimited, everyone else a monthly cap).

### Module Attributes

| [`GatePolicy`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.GatePolicy)   | decide whether `request` may proceed.   |
|---------------------------------------------------------------|-----------------------------------------|

### Functions

| [`unlimited`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.unlimited)()                                   | Always allow — the meter still records, but nothing is gated (e.g. the owner).                                                                                                      |
|------------------------------------------------------------------------------------------------|-------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| [`credit_cap`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.credit_cap)(usd_per_period, \*[, period, ...]) | Deny once spend in the current calendar `period` reaches `usd_per_period`.                                                                                                          |
| [`rolling_window_cap`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.rolling_window_cap)(usd, \*, window[, ...])    | Deny once spend in the trailing `window` reaches `usd`.                                                                                                                             |
| [`per_call_cap`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.per_call_cap)(usd)                             | Deny a single call whose *estimated* cost exceeds `usd`.                                                                                                                            |
| [`call_count_cap`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.call_count_cap)(max_calls, \*[, period])       | Deny once the principal has made `max_calls` in the current calendar `period`.                                                                                                      |
| [`rolling_window_calls`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.rolling_window_calls)(max_calls, \*, window)   | Deny once the principal has made `max_calls` calls in the trailing `window`.                                                                                                        |
| [`balance_gate`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.balance_gate)(get_balance)                     | Deny when a principal's prepaid balance can't cover the call.                                                                                                                       |
| [`per_principal`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.per_principal)(policies, \*[, default])        | Route to a per-principal policy (tiered plans): `{email: policy, ...}`.                                                                                                             |
| [`per_group`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.per_group)(policies, \*[, default])            | Route by the groups that the host puts a person in: `{group: policy, ...}`.                                                                                                         |
| [`total_cap`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.total_cap)(usd_per_period, \*[, period])       | Deny everybody once all that everybody spent in the current calendar `period` reaches `usd_per_period`: the most that this ledger lets in, by the prices and estimates it is given. |
| [`only_while`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.only_while)(is_on)                             | A switch: allow only while `is_on()` answers exactly `True`.                                                                                                                        |
| [`per_page`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.per_page)(policy)                              | *policy* for each page by itself: it sees only what was used from the page's origin.                                                                                                |
| [`require_all`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.require_all)(\*policies)                       | Allow only if every policy allows; first denial wins (AND / most-restrictive).                                                                                                      |

### Classes

| [`UsageQuery`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.UsageQuery)(\*args, \*\*kwargs)                | The read side a policy needs: a principal's spend / call-count since a time.   |
|------------------------------------------------------------------------------------------------|--------------------------------------------------------------------------------|
| [`Decision`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.Decision)(allow[, reason, remaining_usd, ...]) | A gate outcome.                                                                |
| [`GateRequest`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.GateRequest)(principal, ledger, now[, ...])    | Everything a policy needs to decide one call.                                  |

### *class* enlace_metering.policy.Decision(allow, reason='', remaining_usd=None, call_too_large=False, no_credit=False, closed=False)

Bases: [`object`](https://docs.python.org/3/builtins/functions.html#object)

A gate outcome. `allow` is the verdict; `reason` is a human-facing
explanation (surfaced to the caller on denial, and useful as a remaining-budget
note on approval). `remaining_usd` is set by cap policies when meaningful,
`call_too_large` by one that will refuse this call whenever it is made,
`no_credit` by one that will refuse it until credit is bought, and `closed` by
one that refuses everybody ([`only_while()`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.only_while)).

### enlace_metering.policy.GatePolicy

decide whether `request` may proceed. Pure — no I/O beyond
the injected [`UsageQuery`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.UsageQuery). Host apps register one per connector (or per
principal via [`per_principal()`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.per_principal)).

* **Type:**
  A gating strategy

alias of `Callable`[[[`GateRequest`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.GateRequest)], [`Decision`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.Decision)]

### *class* enlace_metering.policy.GateRequest(principal, ledger, now, proposed_cost_usd=None, tool=None, origin=None, groups=frozenset({}))

Bases: [`object`](https://docs.python.org/3/builtins/functions.html#object)

Everything a policy needs to decide one call.

`ledger` is the usage read-side ([`UsageQuery`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.UsageQuery)); `now` is injected
(timezone-aware UTC) so policies are deterministic + testable; `proposed_cost_usd`
is this call’s *estimated* cost when the host can estimate it (else `None` — the
gate then blocks on already-accumulated usage, the “you’ve hit your limit” model);
`tool` is the operation name (for logging / per-tool policies); `origin` is the
page the call comes from, where there is one ([`per_page()`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.per_page)); `groups` are the
names of the groups that the host puts this person in ([`per_group()`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.per_group)).

### *class* enlace_metering.policy.UsageQuery(\*args, \*\*kwargs)

Bases: [`Protocol`](https://docs.python.org/3/library/typing.html#typing.Protocol)

The read side a policy needs: a principal’s spend / call-count since a time.

[`UsageLedger`](_autosummary/enlace_metering.ledger.html.md#enlace_metering.ledger.UsageLedger) implements this; a test can pass any
object with these two methods. `since` is timezone-aware UTC.

`lower_bound_at_proposed` asks `spend_since` to count rows flagged
`cost_is_lower_bound` at their call’s `proposed_cost_usd` instead of their
recorded figure; `started_at_proposed` asks the same for calls under way, whose
rows have no cost yet. Policies pass each **only when opted in**, so a query object
that knows neither (two positional arguments) keeps working.
[`prepaid_balance()`](_autosummary/enlace_metering.fuel.html.md#enlace_metering.fuel.prepaid_balance) always asks for the second, and
[`per_page()`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.per_page) for more (`origin`): they need a
[`UsageLedger`](_autosummary/enlace_metering.ledger.html.md#enlace_metering.ledger.UsageLedger).

### enlace_metering.policy.balance_gate(get_balance)

Deny when a principal’s prepaid balance can’t cover the call.

`get_balance(principal) -> remaining_usd` is host-supplied (a credit store).
Denies if the balance is non-positive, or (when estimable) below the call’s
`proposed_cost_usd`. This is the true prepaid-credits model — burn-down lives in
the host’s balance store; this only gates.

* **Return type:**
  [`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`GateRequest`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.GateRequest)], [`Decision`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.Decision)]

### enlace_metering.policy.call_count_cap(max_calls, `*`, period='day')

Deny once the principal has made `max_calls` in the current calendar `period`.

A count-based quota (no cost model needed) — useful for free/rate-limited tools.

* **Return type:**
  [`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`GateRequest`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.GateRequest)], [`Decision`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.Decision)]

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
[`settle_abandoned()`](_autosummary/enlace_metering.fuel.html.md#enlace_metering.fuel.settle_abandoned) writes it off. Off by default.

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
  [`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`GateRequest`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.GateRequest)], [`Decision`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.Decision)]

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
  [`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`GateRequest`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.GateRequest)], [`Decision`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.Decision)]

### enlace_metering.policy.per_call_cap(usd)

Deny a single call whose *estimated* cost exceeds `usd`.

Needs `proposed_cost_usd` (the host must estimate); a call with no estimate is
allowed (nothing to compare). Pair with a period cap via [`require_all()`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.require_all) to
bound both the per-call blast radius and the cumulative spend.

* **Return type:**
  [`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`GateRequest`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.GateRequest)], [`Decision`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.Decision)]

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
  [`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`GateRequest`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.GateRequest)], [`Decision`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.Decision)]

### enlace_metering.policy.per_page(policy)

*policy* for each page by itself: it sees only what was used from the page’s origin.

So one site cannot use up what a person has for all of them:
`require_all(balance_gate(left), per_page(credit_cap(1, period="day")))`. A call that
comes from no page (an MCP tool) is held against all that the person used.

A balance is not usage, and is the same for every page.

* **Return type:**
  [`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`GateRequest`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.GateRequest)], [`Decision`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.Decision)]

### enlace_metering.policy.per_principal(policies, `*`, default=None)

Route to a per-principal policy (tiered plans): `{email: policy, ...}`.

`default` handles principals not in the map (e.g. owner unlimited, everyone else
a cap: `per_principal({owner: unlimited()}, default=credit_cap(10))`). With no
`default`, an unlisted principal is **denied** (deny-by-default).

* **Return type:**
  [`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`GateRequest`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.GateRequest)], [`Decision`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.Decision)]

### enlace_metering.policy.require_all(\*policies)

Allow only if every policy allows; first denial wins (AND / most-restrictive).

E.g. `require_all(per_call_cap(2), credit_cap(20))` — bound both a single call
and the monthly total. With no policies, allows (vacuous truth).

* **Return type:**
  [`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`GateRequest`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.GateRequest)], [`Decision`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.Decision)]

### enlace_metering.policy.rolling_window_calls(max_calls, `*`, window)

Deny once the principal has made `max_calls` calls in the trailing `window`.

The sliding-window cousin of [`call_count_cap()`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.call_count_cap) (N checks per 10 minutes
rather than per calendar day), and the call-count cousin of
[`rolling_window_cap()`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.rolling_window_cap). It counts the principal’s ledger rows, so it holds
across processes that share the ledger, needs no cost model, and suits free
tools: pair it with `metered_tools` or `is_free_call` as needed. The call
being gated is not yet in the ledger, so `max_calls` calls are allowed and
the next is refused until the oldest leaves the window.

* **Return type:**
  [`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`GateRequest`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.GateRequest)], [`Decision`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.Decision)]

### enlace_metering.policy.rolling_window_cap(usd, `*`, window, lower_bound_at_proposed=False, started_at_proposed=False)

Deny once spend in the trailing `window` reaches `usd`.

A sliding window (e.g. `$5` per rolling 24h) rather than a calendar reset —
smoother rate control. Forward-looking when `proposed_cost_usd` is given.

`lower_bound_at_proposed=True` counts rows the meter flagged
`cost_is_lower_bound` (an errored or unmetered call, recorded at about 0) at
their call’s `proposed_cost_usd`, so the cap does not under-count them. Off by
default: the sum is unchanged. `started_at_proposed=True` counts the calls under
way so too, as in [`credit_cap()`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.credit_cap); a call belongs to the moment it began, so let
`window` be longer than the longest call.

* **Return type:**
  [`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`GateRequest`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.GateRequest)], [`Decision`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.Decision)]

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

It needs a [`UsageLedger`](_autosummary/enlace_metering.ledger.html.md#enlace_metering.ledger.UsageLedger), which lists all its rows for
each call: give it `remember_settled=True`.

* **Return type:**
  [`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`GateRequest`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.GateRequest)], [`Decision`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.Decision)]

### enlace_metering.policy.unlimited()

Always allow — the meter still records, but nothing is gated (e.g. the owner).

* **Return type:**
  [`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`GateRequest`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.GateRequest)], [`Decision`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.Decision)]


# _autosummary/enlace_metering.selling.html.md

# enlace_metering.selling

One answer of a model, sold against the ledger, by whichever route it is asked.

[`Till`](_autosummary/enlace_metering.selling.html.md#enlace_metering.selling.Till) lets a call in ([`admission`](_autosummary/enlace_metering.admission.html.md#module-enlace_metering.admission)), passes the pieces of the
answer on while it counts them, and settles the call’s row with what was used, however the
answer ends. It knows no wire: a route tells it in a [`Sale`](_autosummary/enlace_metering.selling.html.md#enlace_metering.selling.Sale) how to start the answer
and what each piece says ([`Said`](_autosummary/enlace_metering.selling.html.md#enlace_metering.selling.Said)). [`fuel`](_autosummary/enlace_metering.fuel.html.md#module-enlace_metering.fuel) and
[`chat`](_autosummary/enlace_metering.chat.html.md#module-enlace_metering.chat) are two such routes.

Also here is what a route needs to run a provider safely inside a web request: time limits
and cancels that a provider cannot hide, and refusals that carry none of its words.

### Module Attributes

| [`DFLT_SILENCE_S`](_autosummary/enlace_metering.selling.html.md#enlace_metering.selling.DFLT_SILENCE_S)       | How long a model may stay silent before the call is given up, in seconds.                                                      |
|-----------------------------------------------------------------------|--------------------------------------------------------------------------------------------------------------------------------|
| [`DFLT_AT_ONCE`](_autosummary/enlace_metering.selling.html.md#enlace_metering.selling.DFLT_AT_ONCE)         | How many calls of one person run side by side.                                                                                 |
| [`FRAMING_TOKENS`](_autosummary/enlace_metering.selling.html.md#enlace_metering.selling.FRAMING_TOKENS)       | Tokens that a provider may add around the texts it is given.                                                                   |
| [`MOST_CHARS_PER_TOKEN`](_autosummary/enlace_metering.selling.html.md#enlace_metering.selling.MOST_CHARS_PER_TOKEN) | An answer with more characters than this for each token it was allowed is not keeping to `max_output_tokens`: it is cut there. |
| [`REFUSALS`](_autosummary/enlace_metering.selling.html.md#enlace_metering.selling.REFUSALS)             | What each refusal code is as an HTTP status, before a stream starts, and the one sentence that goes with it.                   |
| [`Price`](_autosummary/enlace_metering.selling.html.md#enlace_metering.selling.Price)                | What a call costs, in USD, given the model and what was used.                                                                  |

### Functions

| [`most_tokens`](_autosummary/enlace_metering.selling.html.md#enlace_metering.selling.most_tokens)(text)   | More tokens than *text* can be: a token is at least one byte.   |
|----------------------------------------------------------------------|-----------------------------------------------------------------|

### Classes

| [`Caller`](_autosummary/enlace_metering.selling.html.md#enlace_metering.selling.Caller)(principal[, origin, groups])             | Who is asking: the signed-in *principal*, on a page of *origin*, in *groups*.                                              |
|--------------------------------------------------------------------------------------------------|----------------------------------------------------------------------------------------------------------------------------|
| [`Finish`](_autosummary/enlace_metering.selling.html.md#enlace_metering.selling.Finish)([reason, metadata])                      | The end of an answer: what the wire's `finish` event says.                                                                 |
| [`Said`](_autosummary/enlace_metering.selling.html.md#enlace_metering.selling.Said)([text, usage, covers])                     | What one piece of an answer says: the *text* it holds, if it holds any of the answer, and the *usage* so far, if it tells. |
| [`Sale`](_autosummary/enlace_metering.selling.html.md#enlace_metering.selling.Sale)(tool, model, max_output_tokens, read, ...) | One answer to be sold: what it can use at the most, and how to run it.                                                     |
| [`Till`](_autosummary/enlace_metering.selling.html.md#enlace_metering.selling.Till)(\*, ledger, price[, policy, balance, ...]) | Sells answers against one ledger, to whom *policy* and *balance* let in.                                                   |
| [`Usage`](_autosummary/enlace_metering.selling.html.md#enlace_metering.selling.Usage)([input_tokens, output_tokens, ...])       | What a call used so far, in tokens.                                                                                        |

### Exceptions

| [`FuelRefused`](_autosummary/enlace_metering.selling.html.md#enlace_metering.selling.FuelRefused)(code, \*[, status, sentence, no_work])   | A call that is not answered, with the wire's *code* (one of [`REFUSALS`](_autosummary/enlace_metering.selling.html.md#enlace_metering.selling.REFUSALS)).   |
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

A call that is not answered, with the wire’s *code* (one of [`REFUSALS`](_autosummary/enlace_metering.selling.html.md#enlace_metering.selling.REFUSALS)).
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

alias of `Callable`[[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str), [`Usage`](_autosummary/enlace_metering.selling.html.md#enlace_metering.selling.Usage)], [`float`](https://docs.python.org/3/builtins/functions.html#float)]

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
  * **said** ([`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`Any`](https://docs.python.org/3/library/typing.html#typing.Any)], [`Said`](_autosummary/enlace_metering.selling.html.md#enlace_metering.selling.Said)]) – what a piece says; it raises for one that is no piece.
  * **passed** ([`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`Any`](https://docs.python.org/3/library/typing.html#typing.Any)], [`bool`](https://docs.python.org/3/builtins/functions.html#bool)]) – whether a piece goes on to whoever listens.
  * **end** ([`Callable`](https://docs.python.org/3/library/typing.html#typing.Callable)[[[`Finish`](_autosummary/enlace_metering.selling.html.md#enlace_metering.selling.Finish)], [`Any`](https://docs.python.org/3/library/typing.html#typing.Any)]) – makes the last piece out of the [`Finish`](_autosummary/enlace_metering.selling.html.md#enlace_metering.selling.Finish).
  * **free_until_first** ([`bool`](https://docs.python.org/3/builtins/functions.html#bool)) – the provider bills nothing for a call that is stopped before
    its first piece. The person then pays nothing; a cap that counts the most a
    call can have cost still does.

### *class* enlace_metering.selling.Till(\*, ledger, price, policy=None, balance=None, silence_s=120.0, at_once=4, count_tokens=<function most_tokens>, now=<function Till.<lambda>>)

Bases: [`object`](https://docs.python.org/3/builtins/functions.html#object)

Sells answers against one ledger, to whom *policy* and *balance* let in.

[`MeteredModel`](_autosummary/enlace_metering.fuel.html.md#enlace_metering.fuel.MeteredModel) says what the arguments are.

#### *async* check_open(caller)

Refuse while the ledger’s `overall` policy lets no call of *caller* in.

* **Return type:**
  [`None`](https://docs.python.org/3/builtins/constants.html#None)

#### *async* left(caller)

The balance of *caller*.

* **Return type:**
  [`float`](https://docs.python.org/3/builtins/functions.html#float)

#### *async* sell(caller, sale)

The pieces of the answer, then a [`Finish`](_autosummary/enlace_metering.selling.html.md#enlace_metering.selling.Finish): its metadata say the `cost`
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


# _autosummary/enlace_metering.web.html.md

# enlace_metering.web

What a route for web pages needs, whatever it says to them.

[`page_app()`](_autosummary/enlace_metering.web.html.md#enlace_metering.web.page_app) is an ASGI app without a framework: it knows the pages that may call by
their `Origin`, asks who is signed in and in which groups, answers a browser’s preflight,
and turns whatever goes wrong into an answer that quotes nobody. `_stream()` sends an
answer as server-sent events and stops it when the page has gone. What the events and the
errors look like is the route’s own ([`AnswerWire`](_autosummary/enlace_metering.web.html.md#enlace_metering.web.AnswerWire)).

### Module Attributes

| [`MAX_BODY`](_autosummary/enlace_metering.web.html.md#enlace_metering.web.MAX_BODY)    | The longest `complete` body read, in bytes.                            |
|--------------------------------------------------------------|------------------------------------------------------------------------|
| [`DFLT_BODY_S`](_autosummary/enlace_metering.web.html.md#enlace_metering.web.DFLT_BODY_S) | How long a page may take to send its request, in seconds.              |
| [`PAGE_S`](_autosummary/enlace_metering.web.html.md#enlace_metering.web.PAGE_S)      | How long a page may take to receive one part of an answer, in seconds. |
| [`PrincipalOf`](_autosummary/enlace_metering.web.html.md#enlace_metering.web.PrincipalOf) | `None` when nobody is signed in.                                       |
| [`GroupsOf`](_autosummary/enlace_metering.web.html.md#enlace_metering.web.GroupsOf)    | The groups that the request's account is in, given its ASGI scope.     |

### Functions

| `event`(data)                                                                                     |                                                                                                                                                                                             |
|---------------------------------------------------------------------------------------------------|---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| [`page_app`](_autosummary/enlace_metering.web.html.md#enlace_metering.web.page_app)(\*, origins, routes, error_body[, ...]) | The ASGI app that answers pages of *origins*.                                                                                                                                               |
| [`read_json`](_autosummary/enlace_metering.web.html.md#enlace_metering.web.read_json)(text)                                  | Its value; a [`ValueError`](https://docs.python.org/3/builtins/exceptions.html#ValueError) for what is no JSON, `NaN` too.                                                                  |
| [`signed_in_groups`](_autosummary/enlace_metering.web.html.md#enlace_metering.web.signed_in_groups)(scope)                          | The groups that enlace_auth's gate put beside the account (`request.state.user_groups`), for [`per_group()`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.per_group). |
| [`signed_in_user`](_autosummary/enlace_metering.web.html.md#enlace_metering.web.signed_in_user)(scope)                            | The account enlace_auth's gate found for this request (`request.state.user_id`).                                                                                                            |

### Classes

| [`AnswerWire`](_autosummary/enlace_metering.web.html.md#enlace_metering.web.AnswerWire)(\*args, \*\*kwargs)                    | How an answer is written, as server-sent events (`event()`).            |
|----------------------------------------------------------------------------------------------------|-------------------------------------------------------------------------|
| [`Desk`](_autosummary/enlace_metering.web.html.md#enlace_metering.web.Desk)(\*, origins[, principal_of, groups_of, ...]) | Who may ask, and what they ask: the checks before anything is answered. |
| [`Request`](_autosummary/enlace_metering.web.html.md#enlace_metering.web.Request)(scope, receive, send, path, headers, ...) | One request of a page.                                                  |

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
[`fuel_app()`](_autosummary/enlace_metering.fuel.html.md#enlace_metering.fuel.fuel_app).

#### *async* asked(request, parse)

Who asks to spend, and what: from a page that may, with a JSON body that
*parse* can read (a [`ValueError`](https://docs.python.org/3/builtins/exceptions.html#ValueError) says it cannot).

* **Return type:**
  [`tuple`](https://docs.python.org/3/builtins/stdtypes.html#tuple)[[`Caller`](_autosummary/enlace_metering.selling.html.md#enlace_metering.selling.Caller), [`Any`](https://docs.python.org/3/library/typing.html#typing.Any)]

#### *async* caller(request)

Who is signed in; nobody is a 401.

* **Return type:**
  [`Caller`](_autosummary/enlace_metering.selling.html.md#enlace_metering.selling.Caller)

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
(`request.state.user_groups`), for [`per_group()`](_autosummary/enlace_metering.policy.html.md#enlace_metering.policy.per_group).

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


# about-this-build.html.md

# About this build

This documentation was built on **2026-12-25 22:19 UTC** from commit 76a9ee9 on branch main, for **enlace_metering 0.0.1** (from pyproject.toml).

#### NOTE
Nothing suggests a mismatch: the tree was clean at the commit above, and the documented version is the one on PyPI.

## Source

|                     |                                           |
|---------------------|-------------------------------------------|
| Commit              | 76a9ee916d16b0e4040b561c4102e2de0ec3dc2f  |
| Branch              | main                                      |
| Tags at this commit | none                                      |
| Working tree        | clean                                     |
| Remote              | https://github.com/i2mint/enlace_metering |

## Continuous integration

|              |                                                                               |
|--------------|-------------------------------------------------------------------------------|
| Repository   | i2mint/enlace_metering                                                        |
| Run          | 51856228290                                                                   |
| Ref          | refs/heads/main                                                               |
| Event commit | 76a9ee916d16b0e4040b561c4102e2de0ec3dc2f (in the history of the built commit) |

## Tools

|          |         |
|----------|---------|
| epythet  | 0.2.32  |
| Sphinx   | 9.1.1   |
| docutils | 0.22.4  |
| Python   | 3.12.16 |

## Configuration as resolved

|               |                                         |
|---------------|-----------------------------------------|
| theme         | auto (Sphinx theme pydata_sphinx_theme) |
| accent        | #604597                                 |
| api_generator | autosummary                             |
| ignore        | tests/, scrap/, examples/               |
| agent_outputs | true                                    |
| aggregates    | md                                      |
| ai_artifacts  | true                                    |

## Package on PyPI

enlace_metering is not on PyPI.

## Reproduce

```bash
git clone https://github.com/i2mint/enlace_metering && cd enlace_metering
git checkout 76a9ee916d16b0e4040b561c4102e2de0ec3dc2f
pip install "epythet==0.2.32"
epythet quickstart . --ignore tests/ scrap/ examples/
```

The same data, for machines: build_info.json (schema version 1).


