# AGENTS.md - monitok

Monitok: token and cost monitor over mitmproxy-captured traffic. Pipeline: parser -> aggregator -> presenter -> HTTP, served as SVG pages (`web/v4/`) plus a Rich CLI. Python stdlib only (`rich` for the CLI), no DB.

## Requirements

- Capture JSONL at `~/.local/share/monitok/logs/<YYYY-MM-DD>.jsonl[.gz]` (override `MONITOK_LOG_DIR`), written by the capture addon.
- Python 3.12+, `rich`, `pytest`, `playwright` (tests). Port 8487 free. Dev install: `pip install -e ".[dev]"`.

## Commands

```bash
./start.sh                                    # restarts if running (stops old, starts fresh), prints URL, writes start.pid (also: fg|stop)
./start.sh enable|disable                     # systemd user unit monitok-dashboard.service (restart on crash, start at login/boot); enabled: start/fg/stop go through systemctl --user, no start.pid, log still tmp/dashboard.log
python3 -m monitok serve         # foreground server on :8487
python3 -m monitok parse --file <path> --limit <n>
python3 -m monitok cli --period day [--json | --live 1h]   # Rich table / API JSON / live TUI (30s refresh)
ruff check .                                  # lint, rules F only (CI runs it)
python3 -m pytest                             # fast suite, no browser (pytest.ini: xdist, e2e excluded)
python3 -m pytest -m e2e -n 4                 # all Playwright tests; conftest tags them e2e. -n 4: more workers crash Chromium
python3 -m pytest tests/test_e2e.py -m e2e -v # the one E2E that boots its own server on a free port
```

Pages: `/` and `/scope` (home), `/money`, `/health`, `/pricing`.

## Map

- `monitok/parser_mitm.py`: incremental JSONL -> unified records (byte cursor); `parse_many` seeds many files on a fork pool
- `.../logfiles.py`: lists log days (`.jsonl` and `.jsonl.gz`), gzips old days at boot, optional purge
- `.../pricing.py`, `autopricing.py`, `pricing_sources.py`: rate tables, dated price cache, source adapters. Import nothing from aggregator/server/parser/presenter.
- `.../aggregator.py`: module-level `_records`, 5-period bucketing, totals, sparklines; `_facts` = one tuple per record shared by every aggregate of a request
- `.../presenter.py`: API shaping + resampling (`MAX_POINTS` caps)
- `.../server.py`: stdlib `HTTPServer`, `/api/mitm-dashboard`, `/api/prices`, `/api/price-overrides`
- `.../config.py`: port, log dir, periods, colors, timezone
- `.../web/v4/`: current pages (`app.js` shared core, `filters.js` scope bar, `v4-*.html`)
- `.../cli.py`, `main.py`: Rich TUI; `python -m` dispatch
- `monitok/__init__.py`: `__version__`, the only place the version number is written (`docs/development.md`, Versions)
- `capture/`: mitmproxy addon + installer (see its README); pricing cache, price log and overrides are runtime state in `config.DATA_DIR` (default `~/.local/share/monitok/`, env `MONITOK_DATA_DIR`)

## Data flow

- `parser_mitm.parse(path, cursor)` -> records `{ts, model, provider, app, tokens_in/out/cache_*, cost, session_id, latency_s}`.
- Capture lines may also carry `limits` (subscription windows `{window, used_pct, resets_at?, window_min?, status?}`), only when the response carries them (otherwise no key); the parser keeps the valid windows (`parser_mitm._valid_limits`), and a record without one has no `limits` key. Fields and the `limits_watch` counters: `docs/capture-reference.md` ("Subscription limits").
- Several writers may append to one day file; the rule they follow and the partial-last-line read rule: `docs/capture-reference.md` ("Several writers, one log").
- Boot: `create_server()` -> `autopricing.refresh_pricing_if_stale()` -> `logfiles.housekeeping` -> `ingest_all()` (every log day from byte 0, files parsed in parallel by `parser_mitm.parse_many`, same records and order as a serial loop) -> sorted-ts index. Nothing is aggregated at boot. Each request: `ingest_incremental()` (the newest plain day file already read resumes from its cursor, then every newer plain day up to today from 0; `.jsonl.gz` days are never rewritten). State is in memory (`cursors`, `_records`): every boot re-parses everything.
- Seed parsing: lines with `"model": null` and no `resp_model` value are dropped before `json.loads` (a null `model` with a `resp_model` is kept, under that model); workers only collect model names and the parent reports them to `autopricing.note_model` once. Not parallel below 8 MB of logs or with `MONITOK_PARSE_WORKERS=1`.
- `/api/mitm-dashboard` and `/api/prices` answers are cached in memory by `path?query` for 10 s (`server.RESPONSE_CACHE_TTL`, env `MONITOK_RESPONSE_CACHE_S`, 0 = off; max 32 entries, oldest dropped). A hit skips ingest and compute, so data can be up to 10 s old; any change of the overrides (POST, DELETE, hand edit seen by `sync_overrides`) clears it. ETag/304 work on hits. Tests run with the cache off (conftest); `tests/test_response_cache.py` moves `server._clock` instead of sleeping.
- `server._api_dashboard` extends `_records` itself, calls `aggregator.records_since(start)` (bisects a sorted-ts index) and computes only the requested period via `_compute_period()`. It widens the lookup by one period for `previous_period`.
- `/api/mitm-dashboard` has one response shape (a `series` query parameter is accepted and ignored). There is no per-app `daily` copy: `periods[p].series = {cols, rows}` carries one row per non-empty (ts, app, provider, model) (`aggregator._compute_series`, regrouped on the resampled `daily` timeline by `presenter._resample_table`). Series = additive columns, the page sums them (`seriesBy` in `v4/app.js`); means are rebuilt from the sums (`latency_sum_s / latency_count`).
  - `periods[p].rates = {cols, rows}` rides along with the series: one row per non-empty (ts, provider, model) with `rate_in`, `rate_out`, `rate_cache_read`, `rate_cache_write` (USD per 1M) and `weight` (`aggregator._rates_from_facts`, weights merged by `presenter._resample_rates`). A bucket's rate is the token-weighted mean of `pricing.rate_for` over its records, because peak/off-peak, prompt-size tiers and an override's `effective_from` flip inside one bucket; `model` is the prefixed name, so it joins the series on ts+provider+model. No rate (unpriced model) = no row.
  - `previous_daily` is slimmed to `ts`, `cost`, `api_calls` per bucket (`_previous_daily_slim`; the presenter merges it the same way). Only `v4/charts/burnup.js` reads it, and only `ts` + `cost`.
- Subscription limits: `aggregator.limits_series` -> `periods[p].limits = {cols, rows}` (one row per read and window in the shown window) and `meta.limits_latest = [{provider, window, used_pct, resets_at, ts, expired}]`; both keys are absent without a read, and only the provider pills scope them (limits are per account). `limits_latest` is the newest read of each pair in the table, also past the window's end; `expired` = reset time passed (no reset time: one window length old), and the page shows no percent then. The table is thinned in the presenter (`resample_limit_points`, per (provider, window), only above `MAX_POINTS["model_stacked"]` reads: that many equal time slots, each keeping the last read of every reset period, nothing averaged); `limits_latest` and the alerts use raw reads. One reset period = consecutive reads whose `resets_at` differ by at most `config.LIMITS_RESET_JITTER_S` (60 s; `limits.js` has the same constant). `v4/charts/limits.js` adds the `/money` card (one grid column) only when the table exists; its header, one line per source, is also the chart legend, and a line's read age is the oldest of its windows. Sources = the switches on the title line (`Claude`, `Codex`, `Images` = OpenAI `1440m`, only read on image calls so far; other providers by name); switched-off ones are kept in `localStorage` `v4.limitsHidden`, `Images` off by default. For each visible source with a 7-day window (`7d`; Images has none) a thin line over a faint tint, in the source's colour and outside the legend, shows the share of its week elapsed (up to now). A week is `[resets_at - 7 d, resets_at)` of one reset period of that source's reads (the newest from `limits_latest`, past ones from the `resets_at` of older reads in the table), so no weekday or hour is fixed: it differs per provider and per account. Switching a source off hides its line; each value is in the chart hover.
- Limit format monitor (alerts only, all traffic): `meta.limits_alerts` = row count, `meta.limits_alert_rows` (absent when none), listed in a `/health` card that exists only with an alert or a read in the window. `silent` = a (provider, window) read in the last 7 days but not in the last 24 h while the provider had chat calls (output tokens, status < 400; records carry no path or host, so API-key calls of the same provider count too); `unparsed` = a name counted in `limits_watch` of the newest 2 `skipped-<day>.json`. Thresholds and the ignore list of exact names: `config.LIMITS_ALERT_*`.
- `meta.last_call_ts` (`/api/mitm-dashboard`, `/api/prices`): UTC `Z` ts of the newest record in the requested window and pill scope (`server._last_call_ts`, read off the records already selected, no float math), `null` when empty; the v4 header shows it next to the refresh time.
- Capture side (proxy vs transparent mode, units, redeploy, provider-IP refresh, gateway `HTTPS_PROXY` drop-in): `docs/capture-reference.md` (Install details, The nftables layer, Known pitfalls); overview in `docs/capture.md`. Redeploy with `sudo capture/install.sh` (checks the port first, undoes its own run if the proxy start or probe fails); restarting drops in-flight calls, so do it when idle. The CA is Monitok's own (`~/.local/share/monitok/mitmproxy`, `monitok-ca.crt`, NSS `monitok`), never `~/.mitmproxy`.
- A system service does not read login-shell or `/etc/profile.d` env: it needs its own `HTTPS_PROXY` drop-in (proxy mode; `install.sh` writes it for the units in `MONITOK_SERVICES`) or its calls bypass capture. Transparent mode matches provider IPs, not names, so a brand-new IP is missed until the next refresh.

## Conventions

### Money and pricing

- **Capture records facts, never estimated money.** The addon logs token counts and provider-reported charges; the pricing layer estimates missing charges with the rate effective at the record's timestamp. Keep rate tables in the pricing layer.
- **Provider normalization:** `parser_mitm.PROVIDER_CANON` maps `deepseek/openrouter/nous/openai` to display names; anything else `.title()`.
- **Cache numerator = `tokens_cache_read + tokens_cache_hit`, never `read or hit`.** The addon's legacy `cached_tokens` falls back to `cache_read_input_tokens`, so an Anthropic row carries the same count in both; `parser_mitm.parse` collapses that duplicate (`hit = 0`) so summing is exact.
- **Cost resolution:** `pricing.cost_for(provider, model, ...)` substring-matches, FIRST match wins, so `:free` variants precede base models. Every entry is `[pin, pout, pcache, pwrite]`; `cache_read` defaults to 0.0; `cache_write` = 1.25x input for Anthropic, input rate for others. OpenCode resolves only through its own catalog.
  - Direct Anthropic/OpenAI: dated cache first (models.dev feed, `direct` source only, keys `anthropic:<id>` / `openai:<id>`, never the OR/Nous keys; `-YYYYMMDD`/`-latest` suffix stripped as a second try), then the static table as offline fallback. models.dev `tiers` (above N tokens -> `min_prompt_tokens` N+1) are kept; with none, the hand-coded `STATIC_OVERRIDES` tier is re-attached. Label stays `estimated`; `/api/prices` source = `direct`. `llm-pricing` / `models-pricing` return `{}` for these two.
- **Price label per call:** `actual` only for OpenRouter `reported_cost_usd` (source `openrouter.usage.cost`, finite number >= 0, zero allowed, bool excluded). Otherwise keep a legacy embedded cost, or `estimated` (tokens x known rate, Anthropic included), or `unpriced` (no rate, $0). Aggregates carry `actual_cost`/`estimated_cost` and `actual_calls`/`estimated_calls`/`unpriced_calls`; legacy rows without a label count as estimated. Subscription equivalents and upstream inference cost are not billed charges.
- **DeepSeek peak/off-peak:** peak = 2x off-peak on input/output/cache, Mon-Fri 01:00-04:00 and 06:00-10:00 UTC, from 2026-08-16 16:00 UTC (api-docs.deepseek.com/quick_start/pricing; start date from secondary sources).
  - Chinese public holidays are off-peak all day (`_CHINA_HOLIDAYS` in `pricing.py`, 2026 only; add the next year once confirmed).
  - Applies to DeepSeek direct (`_DEEPSEEK_DIRECT`) and OpenCode via `_apply_deepseek_peak`; calls before the start date keep the old rates.
  - OpenRouter/Nous are never peak-doubled by code: they follow the catalog's time-based `overrides` (`utc_days`, `utc_start`/`utc_end` as HHMM; `pricing_sources._parse_overrides`, `pricing._pick_override`); a window with `utc_start`/`utc_end` and no `utc_days` applies every day. Nous time-of-day billing is undocumented; nothing applied.
- **Manual price overrides (highest priority):** `price_overrides.json` in `DATA_DIR` (env `MONITOK_PRICE_OVERRIDES_FILE`), `{"overrides":[{provider, model, in, out, cache_read, effective_from?}]}`, USD per 1M tokens.
  - One entry per exact pair: provider via `pricing.provider_key` (lowercase alphanumerics, so "Z.ai" == "zai"), exact model.
  - `effective_from` = UTC `YYYY-MM-DD`: later calls use the override, earlier keep normal price; absent = whole history. All zeros = free. cache_write = 1.25x in for Anthropic, else in.
  - Wins over every source in `pricing._resolve_price`, including legacy embedded costs, but never over a verified OpenRouter `actual`. `price_source_for` -> `"manual"`.
  - Writes are atomic (tmp + `os.replace`); `load_overrides()` re-reads on mtime/size change. `pricing.overrides_snapshot()` wraps `parse()` and `_compute_period`: inside it `load_overrides()` returns the state read on entry (one `os.stat` per pass, not per record); an edit made mid-pass is seen by the next pass.
  - Costs are fixed at parse time, so `server.sync_overrides()` (every `/api/*` GET and after POST/DELETE) re-prices only changed pairs in place (`parser_mitm.reprice`, skips `actual`) and clears `aggregator._prev_cache`: no restart. Deleting an override on a legacy embedded-cost row re-prices from tables, not the embedded value.
- **Pricing API:** `GET /api/prices?period=&offset=` -> `{prices:[{provider, model, calls, tokens_in, tokens_out, tokens_cache, cost, errors, unpriced_calls, rate_in, rate_out, rate_cache, source (direct|llm-pricing|models-pricing|catalog|static|manual|unknown), override|null}], meta}`. `POST /api/price-overrides` takes one entry (finite numbers >= 0, else 400); `DELETE` takes `{provider, model}` (404 when none). Both return `repriced` = number of records changed.
  - `GET /api/prices` also carries `pricing_status` = `{enabled, recent_hours, errors_recent, sources:{openrouter|nous|opencode|anthropic|openai:{attempted, last_ok, last_try, last_error, recent_errors:[{ts, error, resolved}]}}}`; `/api/mitm-dashboard` `meta.pricing_errors_recent` = `errors_recent` (the v4 header "Prices" link turns red with it).
  - `autopricing` appends one line `{ts, source, ok, models, error}` per attempt and source to `pricing_refresh_log.jsonl` in `DATA_DIR` (last 200 lines kept, write errors ignored, re-read on each call so it survives restarts). Recent = last 48 h; an error is resolved once the same source succeeded after it and then no longer counts.
- **Rate-gap monitor:** `aggregator.rate_gaps(records, since)` compares, per (provider, model), the cost the provider reported (`actual` calls only, reported cost 0 ignored) with the same tokens priced by our tables (reported cost not used; cache numerator read + hit). Gap = (ours - real) / real x 100; no rate on our side = `our_cost`/`gap_pct` null, `unpriced` true. Exposed as `GET /api/prices` `pricing_status.rate_gaps = {days, alert_pct, min_calls, rows:[{provider, model, calls, real_cost, our_cost, gap_pct, unpriced, alert}]}` over the rolling `config.PRICE_GAP_DAYS` (30); `alert` = `calls >= PRICE_GAP_MIN_CALLS (30)` and `abs(gap_pct) > PRICE_GAP_ALERT_PCT (10)`. `/api/mitm-dashboard` `meta.price_gap_alerts` = number of alert rows. Monitor only: no price is deduced or changed.

### Aggregates and KPIs

- **Aggregators run on facts, floats keep their order:** `_compute_period` derives each record's values once (`_facts`: tokens, cost, latency, status class, price category, free verdict, bucket datetime) and every `*_from_facts` aggregate reads those tuples; the public `_compute_x(records)` wrappers build facts themselves. Float outputs depend on the summation method: where the old code used `sum(...)` (Neumaier in 3.12) keep `sum(list)` over the same order, where it used `+=` keep `+=`; a different order flips 4th-decimal roundings. Verify any change by diffing the full JSON of every period (all apps and one app) against output of the previous code on the same logs.
- **5 periods always present:** `month/week/day/h3/h1` (`config.PERIODS`). Resample caps (`config.MAX_POINTS`) live in the presenter, not the aggregator.
- **Token and cache KPIs are one quantity with one label:** KPI cards and money tables read the same fields.
  - Avg prompt tokens = `(tokens_in + tokens_cache_read + tokens_cache_write) / api_calls`; all four accumulators in `aggregator.py` (`_ext_from_facts`, `_models_from_facts`, `_providers_from_facts`, `_daily_from_facts`) and the presenter resampling include all three token sources. UI label: "Avg Prompt (incl. cache)".
  - Cache % = `(tokens_cache_read + tokens_cache_hit) / (tokens_in + tokens_cache_read + tokens_cache_write)` (backend `_cache_hit_rate` and the JS copies).
  - The token card is **Input Tokens = `tokens_in`** plus the `sparklines.tokens` series; `previous_period` carries `tokens_in`/`tokens_out` as the trend baseline. Keep that single rule.
- **The app dimension is not in `periods[period].models[]` / `daily[]`** (keyed by provider, model only); per-app truth is `periods[period].apps[app]` (totals, scorecard, models, providers); the per-app timeline is the rows of `periods[period].series`. Tables with an App column read `apps[app]`, not a "biggest requester" guess. Align per-app series by `ts`, never by array position.
- **Free window:** `/api/mitm-dashboard` and `/api/prices` accept `from` + `to` together (both or 400; `offset` ignored): ISO 8601 with `Z`/offset = absolute instant, no zone = local `config.TIMEZONE`, bare date = 00:00 local. `to` is exclusive (clamped to now); window 1 minute to 400 days. `meta` gains `custom: true`.
- **Timezone:** `ts` and filenames are UTC. Display and bucketing use `config.TIMEZONE`: `MONITOK_TIMEZONE` (IANA), else the machine zone, else UTC. Compare a local day to a UTC log file only after converting.

### Pages

- **Filters:** providers first, then models; models of a hidden provider are hidden; entries empty in the period are hidden; a provider pill toggle cascades to its models.
  - v4 pages filter SERVER-side: `filters.js` refetches with `apps`/`providers`/`models`; the server scopes totals, daily, models, apps, request_matrix, previous_period (`models` and `request_matrix` live only in `periods[p]`, not at the top level). "None" in a group does not fetch (the page renders empty). On the server, a missing param = all, a present but empty one = none (`_csv_set`, parsed with `keep_blank_values`).
  - A filtered value is right when counts/cost/tokens equal the sum of the selected slices, means are call-weighted, rates are rebuilt from their denominator, and baselines come from `kpiBaselineFor()`: `previous_period` / `kpi_sparklines` cover all traffic, so a pill-filtered card needs a separate fetch (same period + pills) and keeps badges blank until it lands.
- **Colors:** resolution order (backend `_model_color` == frontend `modelColor`): `PROVIDER_PREFIX`-prefixed key, bare model name, `COLOR_PALETTE` slot via `color_index()` (mirrors JS `(h*31+charCode)|0`), `DEFAULT_COLOR`. No `<provider>/*` wildcard (it collapsed distinct models to one color). The server replaces `/*__DASHBOARD_COLORS__*/` in HTML and `v4/app.js` with the `config.py` constants; v4 pages assign model colours per page by rank (`assignColors`: pinned colours first, then the first free `COLOR_PALETTE` slot, up to 20 models; `/scope` ranks by cost so the measure switch never recolours), so v4 and backend may differ; the CLI uses the hash. Edit colors in `config.py` only.

### Server and environment

- **Every env var is read in `config.py`;** modules keep a global alias (`server.LOG_DIR`, `autopricing.ENABLED`, `parser_mitm.PARSE_WORKERS`...) and tests patch the alias, so code reads its own global, never `config.X`. Per-call reads (`overrides_file()`, `log_retention()`) live in `config.py` too.
- **Env (read at import), also accepted as `NAME=value` lines in `~/.config/monitok/monitok.env` (`MONITOK_CONFIG` overrides the path; env > file > default, file values never enter `os.environ`; read through `config._setting`; conftest points `MONITOK_CONFIG` at a missing file):** `MONITOK_LOG_DIR`, `MONITOK_PORT`, `MONITOK_TIMEZONE`, `MONITOK_DATE_FORMAT` (`us` | `eu` | `iso`; unset = guessed from the machine locale, first of `LC_ALL`, `LC_TIME`, `LANG`: month-first locales `en_US en_PH es_US fil_PH tl_PH` = us, C/POSIX/unset = iso, else eu; unknown = the same guess + warning; `capture/install.sh` writes the detected zone and format into `monitok.env`; injected as `DASHBOARD_DATE_FORMAT` with the colors; every v4 date/time goes through `fmtDate`/`fmtTime` in `v4/app.js`, never a raw `toLocale*`; export file names stay ISO; native `datetime-local` inputs follow the browser language), `MONITOK_AUTOPRICING=0` (no network pricing), `MONITOK_PRICING_SOURCE` (`direct` default | `llm-pricing` | `models-pricing`), `MONITOK_PRICING_FILE`, `MONITOK_PRICING_LOG_FILE` (price-update attempt log), `MONITOK_PRICE_OVERRIDES_FILE`, `LLM_PRICING_REPO_DIR` / `MODELS_PRICING_REPO_DIR` (sibling repos), `MONITOK_DEBUG_JSON=1` (pretty JSON), `MONITOK_RESPONSE_CACHE_S`, `MONITOK_PARSE_WORKERS` (seed parse processes, default CPU count up to 8, 1 = serial). Tests set these to isolate from the real store.
  - Log files: `MONITOK_GZIP_AFTER_DAYS` (default 7, 0 = never) makes `logfiles.housekeeping` gzip older `<day>.jsonl` at boot (`.gz.tmp`, verify, `os.replace`, then drop the original). Today and yesterday UTC are never touched, a day with both files is read from the `.gz` only, `skipped-<day>.json` is never touched, and nothing happens if the folder is not rw. `MONITOK_PURGE_AFTER_DAYS` (unset = never) deletes older days.
- **HTTP:** CORS only for the dashboard's own origin (`DashboardHandler._own_origin`): `Access-Control-Allow-Origin` echoes an `Origin` that is `http://` + `localhost`/`127.0.0.1`/`[::1]` (or the bound host) on the server port, or equal to the `Host` header on a loopback name (port forward); any other Origin (other local port, `null`, rebinding name), or none (curl, CLI, tests), gets no header. Decided per request in `_send`, so cache hits and 304s are right; every response has `Vary: Origin`.
  - **`Host` check (DNS rebinding):** every request is refused 403 (`_host_allowed`, before routing) unless `Host` is `localhost`/`127.0.0.1`/`[::1]` or the bound host, with any port (a port forward arrives as `localhost:9000`); no `Host` at all (HTTP/1.0, some tools) passes. Separate from the CORS rule, which still picks the header per request.
  - `POST`/`DELETE` (`_write_allowed`): a present, foreign Origin is refused 403 (a `text/plain` POST skips preflight, so the server must refuse it); no Origin passes; `Content-Type: application/json` is required (else 415). No `OPTIONS` handler (preflight gets 501, no CORS header).
  - JSON API replies are compact with an md5 ETag and `304` on `If-None-Match`, `Cache-Control: no-cache`; HTML, static files: `no-cache, no-store, must-revalidate`. `log_message` hides `/api/mitm-dashboard` poll noise.
- **`main.py` intercepts `cli` BEFORE argparse** (REMAINDER drops option-looking tokens) and hands the raw remainder to `cli.main`.
- **Scratch and log files go in `tmp/`** (the server log is `tmp/dashboard.log`). `tmp/`, `data/`, `*.log`, `*.png`, `start.pid` are gitignored runtime state; `mitm_pricing.json` (in `DATA_DIR`) is owned by `autopricing`.

### Docs

- Markdown prose: one line per paragraph or bullet, no hard wrap (code blocks and tables stay as they are). `python3 scripts/check_prose_wrap.py README.md docs capture AGENTS.md` checks it.

## Coding style

- Stdlib only in pipeline modules; only `cli.py` uses `rich`.
- 4-space indent, double quotes, type annotations on signatures, `_`-prefixed privates.
- Module-level state in `aggregator.py` and `server.DashboardHandler` cursors: single-process, not thread-safe: the server is threaded, but one lock (`server._STATE_LOCK`) serialises every `/api/*` request (GET, POST, DELETE), so no state needs its own lock; HTML pages and static files take no lock and are served in parallel.
- Docstrings keep their provenance notes (the explanation, with no ticket or task id).
- Imports go through the package (`python -m monitok`); `start.sh` cds to the repo root.

## Pitfalls

1. **Backend changes need a dashboard restart:** the running process holds stale code. Run `./start.sh` (it stops the old server first). This restarts the dashboard, not the capture service.
2. **`ss` attribution races:** sub-2s calls can log `app:"unknown"`; leave old rows as they are. Socket-enumeration code must keep skipping the proxy's own accepted-socket entry or every row attributes to mitmdump.
3. **Streamed 200 with null tokens:** the usage chunk is missing from the MITM'd body; pricing skips the row and flags "no usage". Not fixable at the MITM layer.
4. **`/models` probes, telemetry and other non-chat endpoints:** the addon writes no line when no model is found (request, query or response); it only counts them per host and UTC day in `skipped-<day>.json` next to the logs (not a `*.jsonl`, never parsed). Older logs still hold `"model": null` lines; the parser ignores them. A `skipped-<day>.json` host count that jumps while chats look missing means a model we can no longer read.
5. **Anthropic `reasoning: 0` is by design:** `_extract_reasoning()` in `capture/monitok_capture.py` reads only OpenAI/DeepSeek-style usage fields. Anthropic folds thinking tokens into `output_tokens`, so there is nothing to extract.

Local overrides: if `AGENTS.local.md` exists next to this file, read it too.
