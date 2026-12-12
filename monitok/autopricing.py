"""autopricing: refresh dated model prices from the selected source.

Mirrors the hermes-analytics autopricing pattern (analytics/src/analytics/
autopricing.py): the static PRICING seed in pricing.py remains the offline
baseline; a dated runtime cache overlays it so price changes never
retroactively change the estimated cost of older records.

Cache lives in ``mitm_pricing.json`` under ``config.DATA_DIR`` (runtime state).

Sources (adapters in pricing_sources.py, one shape for all): ``PRICING_SOURCE``
(env ``MONITOK_PRICING_SOURCE``, default ``"direct"``) selects the only source used
for refreshes. Each dated price records its source in the history row.
llm-pricing / models-pricing feeds don't expose structured prompt-size tiers, so
any model with a tier in pricing.STATIC_OVERRIDES gets it re-attached here
(see refresh_pricing).

Refresh triggers:
  1. Server boot — refresh_pricing_if_stale(): only when the cache is missing
     or older than 1h.
  2. New model detected — note_model() fires when a model id containing "/"
     is not in the known table: one immediate fetch, throttled to one per
     FORCE_THROTTLE_HOURS (persisted via the cache timestamp, so restarts
     don't re-fetch a fresh cache).

All prices are stored in USD per 1M tokens; the provider APIs return
per-token values, so they are multiplied by 1e6.
"""

import bisect
import json
import os
from datetime import datetime, timedelta, timezone

from monitok import config, pricing_sources
from monitok.pricing import PRICING, STATIC_OVERRIDES

#: Runtime cache path; env override lets tests isolate from the real store
#: (same convention as MONITOK_LOG_DIR in config.py).
CACHE_FILE = config.PRICING_FILE
CACHE_DIR = os.path.dirname(CACHE_FILE)

#: One JSON line per fetch attempt and source: {ts, source, ok, models, error}.
#: Runtime state; env override lets tests isolate from the real store.
LOG_FILE = config.PRICING_LOG_FILE
LOG_KEEP = 200               # lines kept on each write
RECENT_HOURS = 48            # an error counts as recent for this long
RECENT_SHOWN = 5             # errors listed per source in the detail
SOURCES = ("openrouter", "nous", "opencode", "anthropic", "openai")
#: Direct providers priced from the dated cache under "<provider>:<model id>" keys.
#: No "/" in the key on purpose: entry_for() retries a "/" key without its first
#: segment, and "openai/gpt-5.6-terra" is already an OpenRouter cache key.
DIRECT_PROVIDERS = ("anthropic", "openai")

MAX_AGE_HOURS = 1            # full refresh cadence
FORCE_THROTTLE_HOURS = 6     # min gap between forced new-model fetches
TS_FORMAT = "%Y-%m-%dT%H:%M:%SZ"

# Effective date for prices that predate any known fetch (the config seed).
EPOCH = datetime(2000, 1, 1, tzinfo=timezone.utc)

#: Master switch. Tests set MONITOK_AUTOPRICING=0 so the suite never touches the
#: network; production (server / CLI) leaves it unset → enabled.
ENABLED = config.AUTOPRICING

#: One selected pricing source: "llm-pricing" | "models-pricing" | "direct".
PRICING_SOURCE = config.PRICING_SOURCE

_lookup: dict[str, tuple[list[datetime], list[dict]]] | None = None
#: ``(id(lookup), cache_key())`` of the lookup ``_build_lookup`` made last (see ``reload_if_changed``).
_lookup_built: tuple | None = None
_noted: set[str] = set()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_dt(s: str | None) -> datetime:
    if not s:
        return EPOCH
    s = s.replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return EPOCH
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)  # MITM parser emits naive-UTC ts
    return dt


_cache_memo: tuple | None = None  # (path, mtime_ns, size, data)


def _load_cache() -> dict:
    """Read the price cache, memoised on (path, mtime_ns, size).

    context_for() runs ~100x per request; re-parsing the JSON each time
    dominated. A write by refresh_pricing (os.replace) changes mtime/inode so
    it is picked up; callers must treat the result as read-only.
    """
    global _cache_memo
    try:
        st = os.stat(CACHE_FILE)
        key = (CACHE_FILE, st.st_mtime_ns, st.st_size)
        if _cache_memo is not None and _cache_memo[:3] == key:
            return _cache_memo[3]
        with open(CACHE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    _cache_memo = key + (data,)
    return data


def cache_key() -> tuple | None:
    """Identity of the price cache file ((mtime_ns, size), None when missing): changes on each refresh."""
    try:
        st = os.stat(CACHE_FILE)
    except OSError:
        return None
    return (CACHE_FILE, st.st_mtime_ns, st.st_size)


def _last_update(key: str = "openrouter_pricing_last_update") -> datetime | None:
    s = _load_cache().get(key)
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def is_stale(max_age_hours: int = MAX_AGE_HOURS) -> bool:
    """True when either source cache (OpenRouter or Nous Portal) is missing or old."""
    for key in ("openrouter_pricing_last_update", "nous_pricing_last_update"):
        last = _last_update(key)
        if last is None:
            return True
        if (_now() - last).total_seconds() > max_age_hours * 3600:
            return True
    return False


def _fetch(provider: str) -> dict[str, dict]:
    """Fetch *provider* from the one configured source."""
    return {model: dict(price, source=PRICING_SOURCE)
            for model, price in pricing_sources.fetch(PRICING_SOURCE, provider).items()}


def _fetch_openrouter_pricing() -> dict[str, dict]:
    return _fetch("openrouter")


def _fetch_nous_pricing() -> dict[str, dict]:
    return _fetch("nous")


def _fetch_opencode_pricing() -> dict[str, dict]:
    return _fetch("opencode")


def _fetch_anthropic_pricing() -> dict[str, dict]:
    return _fetch("anthropic")


def _fetch_openai_pricing() -> dict[str, dict]:
    return _fetch("openai")


def _normalize_history(raw, legacy_date: datetime) -> list[tuple[datetime, dict]]:
    """Accept v2 {'history': [[date, price], ...]} or v1 single-price dict."""
    if isinstance(raw, dict) and "history" in raw:
        return [(_parse_dt(d), p) for d, p in raw["history"]]
    return [(legacy_date, raw)]  # v1 cache: price was current as of legacy_date


def _build_lookup() -> dict[str, tuple[list[datetime], list[dict]]]:
    """Rebuild {model: (sorted dates, prices)} from the config seed + cache histories."""
    global _lookup, _lookup_built
    key = cache_key()
    cache = _load_cache()
    legacy_date = _parse_dt(cache.get("openrouter_pricing_last_update"))
    merged: dict[str, list[tuple[datetime, dict]]] = {}
    # PRICING seeds every model at EPOCH — records older than the first
    # OpenRouter fetch keep the prices they were originally estimated with.
    for model, price in PRICING.items():
        merged[model] = [(EPOCH, {"input": price[0], "output": price[1], "cache_read": 0.0})]
    for model, raw in cache.get("models", {}).items():
        # Older rows lack per-price provenance; don't guess their source.
        rows = [row for row in _normalize_history(raw, legacy_date)
                if row[1].get("source") == PRICING_SOURCE]
        if rows:
            merged.setdefault(model, []).extend(rows)

    lookup: dict[str, tuple[list[datetime], list[dict]]] = {}
    for model, entries in merged.items():
        entries.sort(key=lambda e: e[0])
        dates: list[datetime] = []
        prices: list[dict] = []
        for dt, price in entries:
            if prices and prices[-1] == price:
                continue  # keep earliest date of an unchanged price run
            dates.append(dt)
            prices.append(price)
        # Overrides are tier STRUCTURE, not a dated price change: old cache
        # entries predate the first fetch that captured them. Backfill the
        # latest known overrides onto earlier entries so records priced
        # before the capture still get tiered pricing (e.g. terra >= 272k).
        if prices and prices[-1].get("overrides"):
            latest_ovr = prices[-1]["overrides"]
            for i in range(len(prices) - 1):
                if "overrides" not in prices[i]:
                    prices[i] = dict(prices[i], overrides=latest_ovr)
        lookup[model] = (dates, prices)
    _lookup = lookup
    _lookup_built = (id(lookup), key)
    return lookup


def reload_if_changed() -> bool:
    """Drop the lookup when the cache file changed since it was built (another process refreshed it), so
    the next read rebuilds it; True when dropped. One ``os.stat``: call it once per pass, not per record.
    A lookup set by hand (tests) is left alone."""
    global _lookup
    if _lookup is None or _lookup_built is None or _lookup_built[0] != id(_lookup):
        return False
    if _lookup_built[1] == cache_key():
        return False
    _lookup = None
    return True


def lookup_item(key: str) -> tuple[list[datetime], list[dict]] | None:
    """The dated history ``entry_for(ts, key)`` reads (same key fallback), or None."""
    item = _get_lookup().get(key)
    if item is None and "/" in key:
        item = _get_lookup().get(key.split("/", 1)[1])
    return item


def _get_lookup() -> dict[str, tuple[list[datetime], list[dict]]]:
    if _lookup is None:
        return _build_lookup()
    return _lookup


def entry_for(ts_iso: str, model: str) -> dict | None:
    """Dated cache entry effective at ts_iso, or None when the model is not cached.

    Unlike price_for, a cached all-zero entry (a free model the catalog lists at
    $0) is returned as is: "listed at $0" is a known price, "not listed" is not.
    """
    # A missing key is retried without its first segment (OpenRouter cache key compatibility:
    # "openrouter/deepseek/deepseek-v4-flash" -> "deepseek/deepseek-v4-flash").
    item = lookup_item(model)
    if item is None:
        return None
    dates, prices = item
    idx = bisect.bisect_right(dates, _parse_dt(ts_iso)) - 1
    if idx < 0:
        idx = 0  # record older than the first known price → earliest entry
    return prices[idx]


def price_for(ts_iso: str, model: str) -> dict:
    """Price effective at ts_iso for model (FQ name). Falls back to raw model ID."""
    item = entry_for(ts_iso, model)
    return item if item is not None else {"input": 0.0, "output": 0.0, "cache_read": 0.0}


def context_for(model: str) -> int | None:
    """Context length for a model from the OpenRouter cache, or None if unknown.

    Models are only cached if they were fetched from OpenRouter's /api/v1/models endpoint.
    Direct providers or models fetched only from Nous Portal are not cached here and
    will return None. The context_length is not dated — it's a top-level static value
    per model (not versioned in the price history array) since context limits don't
    change over time the way prices do.

    Mirrors price_for's model-name resolution: bare id, then provider/model stripped.
    """
    cache = _load_cache()
    models = cache.get("models", {})
    # Try full model name first
    entry = models.get(model)
    if entry is not None:
        if isinstance(entry, dict):
            return entry.get("context_length")
        # For v1 cache entries (single-price dicts), context_length is not stored
        return None
    # Strip provider prefix for OpenRouter cache key compatibility
    if "/" in model:
        raw = model.split("/", 1)[1]
        entry = models.get(raw)
        if entry is not None:
            if isinstance(entry, dict):
                return entry.get("context_length")
    return None


def source_for(model: str) -> str | None:
    """Selected adapter on the newest tagged history row, if available."""
    entry = _load_cache().get("models", {}).get(model)
    if not isinstance(entry, dict):
        return None
    history = _normalize_history(entry, EPOCH)
    for _, price in reversed(history):
        if price.get("source") == PRICING_SOURCE:
            return price["source"]
    return None


def is_known(model: str) -> bool:
    return model in _get_lookup()


def _apply_price_update(history: list[tuple[datetime, dict]], today: datetime, new_price: dict) -> list[tuple[datetime, dict]]:
    """Append today's price only if it differs from the last known price."""
    if history and history[-1][1] == new_price:
        return history
    return history + [(today, new_price)]


def _store(out: dict, old: dict, key: str, price: dict, today: datetime,
           seed: list[tuple[datetime, dict]] | None = None) -> None:
    """Append *price* to *key*'s dated history (only on change) and write it to *out*.

    ``source`` is stored on each dated price so every history point retains
    its provenance. ``context_length`` remains entry metadata.
    """
    context_length = price.pop("context_length", None)
    source = price.pop("source", None)
    if source is not None:
        price["source"] = source
    hist = old.get(key)
    if hist is None and seed:
        hist = seed
    hist = _apply_price_update(hist or [], today, price)
    prev = out.get(key) or {}
    entry: dict = {"history": [[d.strftime(TS_FORMAT), p] for d, p in hist]}
    for name, value in (("context_length", context_length), ("source", source)):
        value = value if value is not None else prev.get(name)
        if value is not None:
            entry[name] = value
    out[key] = entry


def _log_attempt(source: str, ok: bool, models: int = 0, error: str | None = None) -> None:
    """Append one attempt to LOG_FILE, keeping the last LOG_KEEP lines. Never raises."""
    try:
        line = json.dumps({"ts": _now().strftime(TS_FORMAT), "source": source, "ok": bool(ok),
                           "models": int(models), "error": (str(error)[:500] if error else None)})
        try:
            with open(LOG_FILE, encoding="utf-8") as f:
                lines = [ln for ln in f.read().splitlines() if ln.strip()]
        except OSError:
            lines = []
        lines = (lines + [line])[-LOG_KEEP:]
        os.makedirs(os.path.dirname(LOG_FILE) or ".", exist_ok=True)
        tmp = LOG_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        os.replace(tmp, LOG_FILE)
    except Exception:
        pass


def _read_log() -> list[dict]:
    """Parsed log lines, oldest first; unreadable file or bad lines are skipped."""
    out: list[dict] = []
    try:
        with open(LOG_FILE, encoding="utf-8") as f:
            for ln in f:
                try:
                    d = json.loads(ln)
                except ValueError:
                    continue
                if isinstance(d, dict) and d.get("source") and d.get("ts"):
                    out.append(d)
    except OSError:
        pass
    return out


def pricing_status() -> dict:
    """Per-source state of the price updates, read from LOG_FILE.

    {"enabled", "recent_hours", "errors_recent", "sources": {name: {last_ok, last_try,
    last_error, attempted, recent_errors: [{ts, error, resolved}]}}}. An error is
    "resolved" once the same source succeeded after it; only unresolved errors from
    the last RECENT_HOURS count in errors_recent.
    """
    entries = _read_log()
    cutoff = (_now() - timedelta(hours=RECENT_HOURS)).strftime(TS_FORMAT)
    sources: dict[str, dict] = {}
    total = 0
    for name in SOURCES:
        rows = [e for e in entries if e["source"] == name]
        oks = [e["ts"] for e in rows if e.get("ok")]
        last_ok = max(oks) if oks else None
        # file order, not timestamps: a success in the same second as an error still resolves it
        last_ok_i = max((i for i, e in enumerate(rows) if e.get("ok")), default=-1)
        errs = [(i, e) for i, e in enumerate(rows) if not e.get("ok")]
        recent = [(i, e) for i, e in errs if e["ts"] >= cutoff]
        listed = [{"ts": e["ts"], "error": e.get("error") or "", "resolved": i < last_ok_i}
                  for i, e in recent[-RECENT_SHOWN:]]
        total += sum(1 for i, _ in recent if i > last_ok_i)
        sources[name] = {
            "attempted": bool(rows),
            "last_ok": last_ok,
            "last_try": rows[-1]["ts"] if rows else None,
            "last_error": errs[-1][1].get("error") or "" if errs else None,
            "recent_errors": listed,
        }
    return {"enabled": ENABLED, "recent_hours": RECENT_HOURS, "errors_recent": total, "sources": sources}


def errors_recent() -> int:
    """Unresolved errors of the last RECENT_HOURS (0 when auto-pricing is off)."""
    return pricing_status()["errors_recent"] if ENABLED else 0


def refresh_pricing() -> int:
    """Fetch fresh pricing from OpenRouter, Nous Portal, OpenCode, Anthropic and OpenAI; persist the cache.

    Portal models are stored under "nous/{id}" keys so the FQ lookup for
    portal-billed records ("nous/deepseek/deepseek-v4-flash-0731") resolves to
    Portal rates, while OpenRouter-billed usage keeps the bare id keys.
    OpenCode gateway models are stored under "opencode/{id}" keys, feeding
    pricing._resolve_opencode's dated-cache-first lookup. Direct Anthropic and
    OpenAI models (models.dev) are stored under "anthropic:{id}" / "openai:{id}"
    keys, read by pricing._resolve_price for those providers only. Prices come from
    single PRICING_SOURCE adapter (pricing_sources.py). If one
    provider fails, the others still refresh and its old entries are preserved.
    Returns the OpenRouter model count (or total on OR failure).
    """
    global _lookup, _cache_memo
    today = _now()
    cache = _load_cache()
    legacy_date = _parse_dt(cache.get("openrouter_pricing_last_update"))
    old = {m: _normalize_history(raw, legacy_date) for m, raw in cache.get("models", {}).items()}

    # Preserve existing entries — a failed source must not wipe its history.
    # Also preserve entry metadata; old untagged history remains on disk but is
    # excluded from current-source price resolution.
    out: dict[str, dict] = {}
    or_success = False
    nous_success = False
    for m, hist in old.items():
        out[m] = {"history": [[d.strftime(TS_FORMAT), p] for d, p in hist]}
        old_entry = cache.get("models", {}).get(m)
        if isinstance(old_entry, dict):
            for name in ("context_length", "source"):
                if name in old_entry:
                    out[m][name] = old_entry[name]

    or_count = 0
    try:
        or_models = _fetch_openrouter_pricing()
        or_success = True
        or_count = len(or_models)
        _log_attempt("openrouter", True, or_count)
        for model_id, price in or_models.items():
            price.setdefault("source", PRICING_SOURCE)
            # The feeds don't carry structured prompt-size tiers;
            # re-attach the hand-maintained static ones so a model that needs
            # tiered billing (e.g. gpt-5.6-terra) doesn't lose it once this
            # dated cache entry starts winning over pricing.STATIC_OVERRIDES.
            if "overrides" not in price:
                for key, overrides in STATIC_OVERRIDES.items():
                    if key in model_id:
                        price["overrides"] = overrides
                        break
            seed = None
            if model_id in PRICING:
                seed = [(EPOCH, {"input": PRICING[model_id][0], "output": PRICING[model_id][1], "cache_read": 0.0})]  # seed pre-fetch history from config
            _store(out, old, model_id, price, today, seed)
    except Exception as e:
        print(f"[autopricing] OpenRouter fetch failed: {e}")
        _log_attempt("openrouter", False, error=f"{type(e).__name__}: {e}")

    try:
        nous_models = _fetch_nous_pricing()
        nous_success = True
        _log_attempt("nous", True, len(nous_models))
        for model_id, price in nous_models.items():
            price.setdefault("source", PRICING_SOURCE)
            _store(out, old, f"nous/{model_id}", price, today)
    except Exception as e:
        print(f"[autopricing] Nous Portal fetch failed: {e}")
        _log_attempt("nous", False, error=f"{type(e).__name__}: {e}")

    # models.dev feeds: OpenCode ("opencode/<id>"), direct Anthropic and OpenAI
    # ("anthropic:<id>", "openai:<id>"). Fetchers are read here, at call time.
    feeds = (("opencode", "opencode/", _fetch_opencode_pricing),
             ("anthropic", "anthropic:", _fetch_anthropic_pricing),
             ("openai", "openai:", _fetch_openai_pricing))
    feeds_success = False
    with pricing_sources.shared_models_dev():
        for name, prefix, fetch in feeds:
            try:
                models = fetch()
                feeds_success = True
                _log_attempt(name, True, len(models))
                for model_id, price in models.items():
                    price.setdefault("source", PRICING_SOURCE)
                    # A tiered model keeps its hand-coded prompt-size tiers when the
                    # feed carries none (direct providers; same rule as OpenRouter above).
                    if name in DIRECT_PROVIDERS and "overrides" not in price:
                        for key, overrides in STATIC_OVERRIDES.items():
                            if key in model_id:
                                price["overrides"] = overrides
                                break
                    _store(out, old, f"{prefix}{model_id}", price, today)
            except Exception as e:
                print(f"[autopricing] {name} fetch failed: {e}")
                _log_attempt(name, False, error=f"{type(e).__name__}: {e}")

    if not (or_success or nous_success or feeds_success):
        return len(out)

    os.makedirs(CACHE_DIR, exist_ok=True)
    payload = {
        "openrouter_pricing_last_update": (
            today.strftime(TS_FORMAT) if or_success
            else cache.get("openrouter_pricing_last_update")
        ),
        "nous_pricing_last_update": (
            today.strftime(TS_FORMAT) if nous_success
            else cache.get("nous_pricing_last_update")
        ),
        "models": out,
    }
    tmp = CACHE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)
    os.replace(tmp, CACHE_FILE)  # atomic write
    _lookup = None  # invalidate
    _cache_memo = None
    return or_count if or_count else len(out)


def refresh_pricing_if_stale(max_age_hours: int = MAX_AGE_HOURS) -> bool:
    """Refresh when the cache is missing or older than max_age_hours. Never raises."""
    if not ENABLED:
        return False
    if is_stale(max_age_hours):
        try:
            n = refresh_pricing()
            print(f"[autopricing] pricing refreshed: {n} OR models")
            return True
        except Exception as e:
            print(f"[autopricing] refresh failed (keeping cached pricing): {e}")
    return False


def note_model(model: str) -> bool:
    """Report a parsed model. Unknown OpenRouter ids (containing "/") trigger a throttled refresh.

    Returns True when a refresh was actually triggered (callers re-price the
    just-ingested records afterwards).
    """
    if not ENABLED or not model or model in _noted:
        return False
    _noted.add(model)
    if "/" not in model:
        return False  # bare provider model (deepseek-chat, ...) — not an OpenRouter id
    if is_known(model):
        return False
    # New model outside the known table: fetch fresh pricing, throttled by the
    # cache's own timestamp so restarts don't re-fetch a fresh cache.
    last_upd = _last_update()
    if last_upd is None or (_now() - last_upd).total_seconds() > FORCE_THROTTLE_HOURS * 3600:
        try:
            n = refresh_pricing()
            print(f"[autopricing] new model {model} detected — pricing refreshed: {n} models")
            return True
        except Exception as e:
            print(f"[autopricing] refresh for new model {model} failed: {e}")
    return False
