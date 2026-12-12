# Pricing: how cost is computed

The capture logs token counts, not money. The dashboard prices them when it reads the logs, with the rate that applied at the time of each call.

## Three kinds of cost

Every call gets one label. Totals keep the split (`actual_cost`, `estimated_cost`, `actual_calls`, `estimated_calls`, `unpriced_calls` in the API).

| Label | When | Meaning |
|---|---|---|
| actual | OpenRouter calls whose response reports its charge | The provider's number, as is. Zero is a real zero |
| estimated | Everything with a known rate | Tokens times the rate in force at the call's time. Includes Anthropic and subscription traffic |
| unpriced | No rate for that provider and model | Counted as $0, flagged, listed on `/pricing`. The header shows "N unpriced" and links there |

Estimated cost is not a bill: a flat-fee subscription shows what the same tokens would cost at API rates.

## Why a cost can be wrong

Treat every number except `actual` as an indication.

| Cause | Effect |
|---|---|
| Stale or wrong rate in the source (catalog, price cache, built-in table) | Wrong estimate. Fix it with a [manual override](#manual-overrides) |
| Promotions, volume discounts, negotiated deals, free credits (taxes, fees and currency exchange are never counted) | Cost too high |
| Subscriptions (flat-fee plans) | Shows the API price of the same tokens, not what you pay |
| Time-of-day prices: DeepSeek peak hours and Chinese holidays (known for 2026 only); Nous time-of-day billing is undocumented, none applied | Off for the calls concerned |
| Prompt-size tiers; assumed cache write rate (1.25x input for Anthropic, input rate for others) | Off when the provider bills differently |
| Streamed reply without its usage chunk | Counted at $0 ("no usage") |
| Model with no known rate | Counted at $0, flagged `unpriced` |
| Call never logged: cut off midway (Esc, client closed), app that ignores `HTTPS_PROXY`, new provider IP in transparent mode | Its cost is missing |

`/pricing` compares, per model, what OpenRouter reported with what our rates give for the same tokens (`pricing_status.rate_gaps`, alert above 10%).

## Where the rates come from

Rates are USD per 1M tokens: input, output, cache read, cache write. First match wins:

1. **A reported OpenRouter charge**, always kept.
2. **Your manual overrides** ([below](#manual-overrides)), over every price source.
3. **The dated price cache** `mitm_pricing.json` (data dir), refreshed from one source. It keeps price history: an old call gets the rate of its day, and a price change does not rewrite the past.
4. **The built-in static table** (`monitok/pricing.py`), when the cache has nothing for a model (offline fallback, providers without a price feed).

Direct Anthropic and OpenAI calls follow the same order. Neither publishes a price API, so their cache entries come from the third-party list [models.dev](https://models.dev) and stay `estimated`. A new model the static table does not know is priced at the next refresh, with no code edit.

- Entries are per provider (`anthropic:<model>`, `openai:<model>`), read only for direct calls of that provider. The same model through OpenRouter or Nous keeps those catalogs' rates.
- A dated id (`claude-haiku-4-5-20251002`) or a `-latest` id also matches the undated entry.
- Prompt-size tiers come from models.dev (`tiers`, above N tokens). With none listed, the tier hand-coded in `pricing.py` (OpenAI above 272K, Haiku 5.5 above 100K) is kept.
- The first fetch for a model also applies to calls older than the fetch; later changes are dated. models.dev unreachable: static table.
- Cache read defaults to free; cache write to the input rate (1.25x for Anthropic). OpenCode is priced only from its own catalog.

### Choosing the price source

`MONITOK_PRICING_SOURCE` picks the single source for refreshes, with no fallback to another one.

| Value | Reads |
|---|---|
| `direct` (default) | OpenRouter and Nous Portal `/models`, and models.dev for OpenCode, Anthropic, OpenAI |
| `llm-pricing` | a local `llm-pricing` checkout next to this repo (`LLM_PRICING_REPO_DIR`) |
| `models-pricing` | a local `models-pricing` checkout next to this repo (`MODELS_PRICING_REPO_DIR`) |

The two local catalogs carry no direct Anthropic or OpenAI prices: those stay on the static table. Restart the dashboard after changing a variable: `MONITOK_PRICING_SOURCE=llm-pricing ./start.sh restart`.

The cache is refreshed at dashboard start (if missing or older than 1 h) and, at most every 6 h, when a new OpenRouter-style model id (containing `/`) appears. Only public price lists are downloaded; no usage data leaves your machine. `MONITOK_AUTOPRICING=0` turns network pricing off. `MONITOK_PRICING_FILE` moves the cache. Do not edit `mitm_pricing.json` by hand: the refresh rewrites it.

After a refresh, calls of a model that had no price before get one at once: their stored cost is rewritten.

## Manual overrides

Use `/pricing` when a rate is wrong, missing, or you have a special deal. It lists every provider and model of the period with calls, tokens, cost, rates and the rate's source (`direct`, `llm-pricing`, `models-pricing`, `catalog`, `static`, `manual`, `unknown`).

- Type input, output and cache-read rates (USD per 1M) and press **Save**. **Free** sets all three to 0.
- **Effective from** (a UTC date): the override applies to calls on or after that day. Empty = whole history.
- **Reset** deletes the override.
- Changes apply at once, no restart, and re-price only the affected model.

An override matches one exact provider and model as captured; the provider compares ignoring case and punctuation (`Z.ai` = `zai`). A verified OpenRouter charge is never overridden.

Stored in `price_overrides.json` (data dir; `MONITOK_PRICE_OVERRIDES_FILE` moves it), which you can also edit by hand:

```json
{"overrides": [
  {"provider": "openrouter", "model": "vendor/some-model",
   "in": 0.5, "out": 1.5, "cache_read": 0.05, "effective_from": "2026-01-01"}
]}
```

HTTP: `GET /api/prices?period=week`, `POST /api/price-overrides` (one entry, finite numbers >= 0), `DELETE /api/price-overrides` with `{"provider": ..., "model": ...}`. Writes need `Content-Type: application/json` and are refused (403) with a foreign `Origin`.

## DeepSeek peak hours

DeepSeek charges 2x on input, output and cache Monday to Friday, 01:00-04:00 and 06:00-10:00 UTC, from 2026-08-16 16:00 UTC (api-docs.deepseek.com/quick_start/pricing; start date from secondary sources). Applied to DeepSeek direct and OpenCode DeepSeek V4 calls; earlier calls keep the older rates. Chinese public holidays are off-peak all day; the list in `monitok/pricing.py` covers 2026 only and needs updating each year.

OpenRouter and Nous are never doubled by this rule: they follow the time-based overrides their own catalogs publish.

## For developers

The pricing modules (`pricing.py`, `autopricing.py`, `pricing_sources.py`) import nothing from the server, parser, aggregator or presenter. Main functions of `monitok.pricing`:

- `rate_for(model, provider, ts=None, tokens_in=0)`: effective `(input, output, cache_read, cache_write)` or `None`.
- `cost_for(model, provider, tokens_in, tokens_out, ...)`: estimated USD. `cost_with_status(...)` returns `(cost_usd, priced)`.
- `price_for(model, provider="", ts=None)`: static-table rate by substring match.
- `price_source_for(model, provider, ts=None, tokens_in=0)`: `manual`, `fixed`, `autopriced` or `unknown`; `adapter_for(model, provider)` names the source of a cached model.

Offline use: `MONITOK_AUTOPRICING=0 MONITOK_PRICING_FILE="$PWD/tmp/pricing-example.json"`.
