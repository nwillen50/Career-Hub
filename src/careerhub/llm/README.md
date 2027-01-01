# `careerhub.llm`

The model router. Every model call in Career Hub goes through it; nothing else may call a model.
See [ADR-0003](../../../docs/decisions/0003-router-contract.md).

| Module | What it does | Ticket | Status |
| --- | --- | --- | --- |
| `types` | `LLMRequest`, `LLMResponse`, `PrivacyTier` | CH-48 | Built |
| `provider` | The `Provider` interface and `Destination` (local or cloud) | CH-48 | Built |
| `router` | Privacy check, then the call; raises `PrivacyViolation` | CH-48 | Built |
| `fake` | Scripted provider for tests | CH-48 | Built |
| `validated` | `complete_validated`: Pydantic-checked output, one retry, then escalate | CH-49 | Built |
| `lenient` | `LenientAnswer`: repairs small flaws in an answer (null for a list, one item too many) | CH-283 | Built |
| `cache` | Response cache in the encrypted database | CH-50 | Built |
| `cost` | Cost log and the monthly budget | CH-51 | Built |
| `setup` | `build_router(settings, store, sessions)` and `routes_for` | CH-64 | Built |
| `catalog` | Built-in presets, switched on by a key; default routes | CH-99 | Built |
| `commands` | `hub models list, add, remove, add-custom, routes, check` | CH-108 | Built |
| `providers` | Anthropic, OpenAI, Google, and local adapters | CH-52 | Built |

## The privacy rule

| Tier | Local provider | Cloud provider |
| --- | --- | --- |
| Public | yes | yes |
| Personal | yes | yes, unless the provider trains on API data |
| Sensitive | yes | **never** |

- Every `LLMRequest` must state its tier; there is no default.
- `Router.complete(request, provider_name)` checks the tier *before* the provider sees the
  request, and a refusal never falls back to another provider.
- When every model for an essential task is benched for an outage, the nightly run waits for the first bench to end, at
  most 3 times a run (CH-318). A rejected key or missing credit is never waited for. Pages and `hub eval` never wait:
  only the pipeline makes its router `patient`.
- A rate-limited call (HTTP 429) waits 20 seconds and is retried once; one that failed on the provider's side (HTTP 500
  and up) waits 10. A provider that fails 3
  calls in a row is benched for 10 minutes (logged once), then gets one test call, so a big night does not wait
  out a timeout on every posting before falling back (CH-216, CH-220).
  A refusal of one request (HTTP 400, 413, 422) or a reply with no text counts apart: only 10 in a
  row, with no answer between them, bench the provider (CH-227). Providers with
  `requests_per_minute` / `requests_per_day` (the Gemini free preset has both) are paced to them.
  When Google itself says that today's requests are used up, it is not asked again until the quota resets, and
  the rest waits for tomorrow (CH-328).
  The daily count includes the calls logged earlier today (the quota day starts at midnight
  Pacific, also in the middle of a run), so a second run does not spend the quota again;
  at the cap a provider raises "the rest waits for tomorrow". Failed requests (429, timeout) are logged as zero-cost rows, because
  they used quota too (CH-222); a reply with no text is logged with the tokens it reports, which
  were billed. Hitting the cap never counts as a failure and never benches or
  un-benches a provider; if the count can't be read, a warning is logged and it is read again.
  A model skipped for the same reason (benched, capped, busy) is logged once per run, not once
  per posting; the run summary still counts every skip (CH-220).
- Tests use `FakeProvider`. No test makes a network call.

## Validated output

`complete_validated(router, request, Schema, routes=["cheap", "strong"])` returns a `Schema`
object. Each provider gets one attempt plus one retry (the retry tells the model what was wrong,
without quoting its answer); then the next route is tried. Escalation goes through the router, so
a Sensitive call can never escalate to a cloud provider. If everything fails it raises
`ValidationFailed`, whose message lists only field names and rules, never the model's text.

## Response cache

`Router(providers, cache=ResponseCache(sessions))` answers a repeated call from the encrypted
database (`llm_cache` table). The key is provider, model, and a hash of the system text, prompt,
and token limit; the prompt itself is never stored. The privacy check runs *before* the lookup,
and a hit comes back with `cached=True` so the cost log (CH-51) can count it as free. A changed prompt
or model is a different key. Entries expire `cache_ttl_days` (setting, default 30) after they were
last *used*, so a hit resets the clock; an expired entry is a miss. The nightly run prunes expired
entries and reports the count, and `hub cache clear [--expired]` deletes all entries or only the
expired ones. See
[ADR-0005](../../../docs/decisions/0005-response-cache.md).

## Cost and budget

`Router(providers, cache=..., costs=CostLog(sessions, budget, prices, run_id))` logs tokens and
estimated dollars for every call that reaches a provider (`llm_usage` table). When this month's
spend reaches `monthly_budget_usd` (a setting, default $20), non-essential cloud calls raise
`BudgetExceeded`; set `essential=True` on a request to keep it running. Local models and cache
hits are always free. See [ADR-0006](../../../docs/decisions/0006-cost-log-and-budget.md).

## Real providers

`AnthropicProvider`, `OpenAIProvider`, `GoogleProvider`, and `LocalProvider` (an OpenAI-style
server on localhost) each take a name and model; cloud ones also take an API key. Keys live in the
Keychain as `api-key-<provider name>` (for example `api-key-anthropic`); read one with
`load_api_key(store, name)`. HTTP errors say only the status code. Tests use a mock transport.
See [ADR-0007](../../../docs/decisions/0007-real-providers.md).

## Configuring models

In `settings.json` (data folder), list `providers` and map each task to an ordered list of them:

```json
{
  "monthly_budget_usd": 20,
  "providers": [
    {"name": "claude-cheap", "kind": "anthropic", "model": "<model id>",
     "input_per_mtok": 1.0, "output_per_mtok": 5.0},
    {"name": "local-llama", "kind": "local", "model": "llama3"}
  ],
  "model_routes": {"extract": ["claude-cheap", "local-llama"]}
}
```

Keys are never in this file: store each cloud provider's key in the Keychain as
`api-key-<provider name>`. `build_router(...)` leaves out cloud providers with no key and lists
them in `problems`. See [ADR-0015](../../../docs/decisions/0015-router-from-settings.md).

## Model catalog

`catalog.json` lists ready-made models (Claude Haiku and Sonnet, two OpenAI models, Gemini Flash
free and paid, and a local Ollama model). A preset is active when its API key is in the Keychain
(`api-key-<preset name>`), or for the local one when Ollama answers. `with_catalog` adds the active
presets and default routes for tasks you haven't routed: Public work goes to the cheapest model,
Personal work only to models that don't train on your data, and local is the last fallback. Your
own `providers` and `model_routes` always win; `preset_overrides` changes a preset's model, address,
or prices. Prices carry a checked-on date. See [ADR-0029](../../../docs/decisions/0029-model-catalog.md).

### `hub models`

```
hub models list                       presets, which are on, prices and the date checked
hub models add anthropic              asks for the key (hidden); one key switches on Haiku and Sonnet
hub models add gemini --tier free     the tier is required: free trains on your data
hub models remove openai              asks first, then deletes the key from the Keychain
hub models add-custom NAME KIND MODEL [--base-url U] [--input N] [--output N] [--no-training]
hub models routes                     the model each task will try, and why
hub models check                      one tiny public call per model: OK, or the short reason it failed
```

A custom cloud model is assumed to **train on your data** (so personal tasks never route to it)
until you pass `--no-training`; a provider in `settings.json` with no `trains_on_data` is treated the
same way. Cloud addresses (`base_url`, including `preset_overrides`) must be `https://` with a host;
only `local` models and local presets may use `http://localhost`. If saving settings fails, the key
just stored is removed again.

Keys go only into the Keychain: never printed, logged, or written to `settings.json`.

### Why a model failed (CH-209)

An empty account (OpenAI's 429, Anthropic's 400 about the credit balance, or a 402) is told as `(no credit)`.
It is never taken for a refused posting, so an eval stops instead of counting wrong answers (CH-328).

A failed call raises `ProviderError` with a short `reason`: `HTTP 401 (key rejected)`, `HTTP 400 (often
no credit)`, `HTTP 404 (model id unknown)`, `HTTP 429/529 (busy)`, or `request failed (ConnectError)`.
Never a key, prompt, or reply body. The nightly report ("fell back past a model") and the log
(`logs/careerhub.log` in the data folder, written by `hub nightly`, `refresh`, `--catch-up`, and `hub web`) use it.

`Router.turned_away` names the providers that refused the user (401, 404, no credit, a free quota of zero, or 403 for two different requests). Only the user can put that
right, so a night in which they stopped all reading or all scoring is a failed one, and a question says to run `hub models check`
(CH-353). A local model whose `preset_overrides` give a `base_url` is looked for there, by its `/models` list.
