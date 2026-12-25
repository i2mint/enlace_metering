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
