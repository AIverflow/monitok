"""Price-source adapters for autopricing.

Every source is an adapter with ONE shape::

    fetch(provider) -> {model_id: {input, output, cache_read, [cache_write],
                                   [context_length], [overrides]}}

in USD per 1M tokens, for ``provider`` (openrouter, nous, opencode, anthropic,
openai). Sources:

  - ``llm-pricing``    sibling repo's local catalog (``prices current``); offline
  - ``models-pricing`` sibling repo (models.dev clone + Nous API); offline
  - ``direct``         OpenRouter / Nous ``/models`` HTTP + models.dev ``api.json``
                       (keys ``opencode-go``, ``anthropic``, ``openai``); network.
                       Anthropic and OpenAI publish no price API: models.dev is a
                       third-party feed, so their prices stay "estimated". The
                       other two sources have no data for them and return {}.

The configured source is fetched by itself; source selection and cache history
are handled by autopricing. This module is independent: it imports nothing from
the dashboard pipeline.
"""

import contextlib
import json
import subprocess
import sys
import urllib.request

from monitok import config

#: Sibling repos — local, offline pricing catalogs with their own collectors.
#: Env overrides let tests/deployments point elsewhere.
LLM_PRICING_REPO = config.LLM_PRICING_REPO_DIR
MODELS_PRICING_REPO = config.MODELS_PRICING_REPO_DIR

OPENROUTER_MODELS_URL = "https://openrouter.ai/api/v1/models"
NOUS_MODELS_URL = "https://inference-api.nousresearch.com/v1/models"
MODELS_DEV_URL = "https://models.dev/api.json"
FETCH_TIMEOUT_SECONDS = 20

SOURCE_NAMES = ("llm-pricing", "models-pricing", "direct")

_BROWSER_UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
               "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")


def _run_json(repo: str, module: str, args: list[str]) -> dict:
    result = subprocess.run(
        [sys.executable, "-m", module, *args],
        cwd=repo, capture_output=True, text=True, timeout=FETCH_TIMEOUT_SECONDS,
    )
    if result.returncode != 0:
        raise RuntimeError(f"{module} {' '.join(args)} failed: {result.stderr.strip()}")
    return json.loads(result.stdout)


def _http_json(url: str, headers: dict | None = None) -> dict:
    req = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT_SECONDS) as resp:
        return json.load(resp)


def _num(v) -> float | None:
    try:
        return None if v is None else float(v)
    except (TypeError, ValueError):
        return None


# ── llm-pricing ─────────────────────────────────────────────────────────────

#: mitm provider -> llm-pricing access_provider id.
_LLM_PRICING_PROVIDER = {"openrouter": "openrouter", "nous": "nous", "opencode": "opencode-go"}
#: Providers a sibling catalog does not carry (direct Anthropic / OpenAI): no offline
#: data, so the adapter returns {} and the static tables stay in charge.


def fetch_llm_pricing(provider: str) -> dict[str, dict]:
    """``python3 -m llm_pricing prices current --provider <p>`` (no network here;
    llm-pricing's own collect cron keeps its catalog fresh). Rates are already
    per 1M tokens; ``context_length`` comes with the row."""
    if provider not in _LLM_PRICING_PROVIDER:
        return {}
    payload = _run_json(LLM_PRICING_REPO, "llm_pricing",
                        ["prices", "current", "--provider", _LLM_PRICING_PROVIDER[provider]])
    models: dict[str, dict] = {}
    for off in payload.get("offerings", []):
        rates = off.get("rates") or {}
        inp, outp = _num(rates.get("uncached_input")), _num(rates.get("output"))
        if inp is None or outp is None:
            continue  # no usable text pricing for this offering
        item: dict = {"input": inp, "output": outp, "cache_read": _num(rates.get("cache_read")) or 0.0}
        cw = _num(rates.get("cache_write"))
        if cw is not None:
            item["cache_write"] = cw
        if off.get("context_length") is not None:
            item["context_length"] = int(off["context_length"])
        models[off["stable_model_id"]] = item
    return models


# ── models-pricing ──────────────────────────────────────────────────────────

_MODELS_PRICING_PROVIDER = {"openrouter": "openrouter", "nous": "nous", "opencode": "opencode"}


def fetch_models_pricing(provider: str) -> dict[str, dict]:
    """``python3 -m models_pricing prices current --provider <p>`` (rows carry
    ``rates`` per 1M tokens and ``context``; removed offerings are excluded by
    the CLI's default)."""
    if provider not in _MODELS_PRICING_PROVIDER:
        return {}
    payload = _run_json(MODELS_PRICING_REPO, "models_pricing",
                        ["prices", "current", "--provider", _MODELS_PRICING_PROVIDER[provider]])
    models: dict[str, dict] = {}
    for row in payload.get("current", []):
        if row.get("removed_at"):
            continue
        rates = row.get("rates") or {}
        inp, outp = _num(rates.get("input")), _num(rates.get("output"))
        if inp is None or outp is None:
            continue
        item: dict = {"input": inp, "output": outp, "cache_read": _num(rates.get("cache_read")) or 0.0}
        cw = _num(rates.get("cache_write"))
        if cw is not None:
            item["cache_write"] = cw
        if row.get("context") is not None:
            item["context_length"] = int(row["context"])
        models[row["model_id"]] = item
    return models


# ── direct ──────────────────────────────────────────────────────────────────

_ALL_DAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


def _parse_overrides(pricing: dict) -> list[dict]:
    """Parse the API's ``overrides`` array into $/1M-token dicts: prompt-size tiers
    (``min_prompt_tokens``) and time-of-day entries (``utc_days``, ``utc_start`` and
    ``utc_end`` as HHMM; e.g. DeepSeek peak hours on OpenRouter). A window with
    ``utc_start``/``utc_end`` and no ``utc_days`` (tencent/hy4-preview, minimax-m3.1-flash)
    applies every day. The model's top-level price is only the window active at fetch
    time, so dropping these windows made the stored price flip with the fetch hour."""
    overrides = []
    for o in pricing.get("overrides") or []:
        try:
            item = {
                "input": float(o["prompt"]) * 1e6,
                "output": float(o["completion"]) * 1e6,
                "cache_read": float(o.get("input_cache_read") or 0) * 1e6,
            }
            if o.get("utc_days") or "utc_start" in o or "utc_end" in o:
                days = o.get("utc_days") or _ALL_DAYS
                item.update(utc_days=[str(d).lower() for d in days],
                            utc_start=int(o.get("utc_start", 0)), utc_end=int(o.get("utc_end", 0)))
            else:
                item["min_prompt_tokens"] = int(o["min_prompt_tokens"])
            overrides.append(item)
        except (KeyError, TypeError, ValueError):
            continue
    return overrides


def _parse_openai_style_models(data: dict, with_context: bool) -> dict[str, dict]:
    """OpenRouter / Nous ``/models`` payload (per-token strings) -> $ per 1M."""
    models: dict[str, dict] = {}
    for m in data.get("data", []):
        p = m.get("pricing") or {}
        try:
            inp = float(p["prompt"]) * 1e6
            outp = float(p["completion"]) * 1e6
        except (KeyError, TypeError, ValueError):
            continue  # no text pricing (image-only models, etc.)
        cr = p.get("input_cache_read")
        entry: dict = {"input": inp, "output": outp, "cache_read": float(cr) * 1e6 if cr else 0.0}
        overrides = _parse_overrides(p)
        if overrides:
            entry["overrides"] = overrides
        if with_context and m.get("context_length") is not None:
            entry["context_length"] = int(m["context_length"])
        models[m["id"]] = entry
    return models


def _models_dev_tiers(cost: dict, provider: str) -> list[dict]:
    """models.dev ``cost.tiers`` (type ``context``) -> prompt-size overrides, ascending.

    A tier of ``size`` N applies strictly ABOVE N input tokens, so
    ``min_prompt_tokens`` = N + 1 (same as the hand-coded 272_001 / 100_001 tiers).
    A missing tier cache_write follows the usual rule (1.25x input for Anthropic;
    left out for others, where it defaults to the input rate at pricing time)."""
    out = []
    for t in cost.get("tiers") or []:
        tier = t.get("tier") or {}
        size = _num(tier.get("size"))
        inp, outp = _num(t.get("input")), _num(t.get("output"))
        if tier.get("type") != "context" or size is None or inp is None or outp is None:
            continue
        item = {"min_prompt_tokens": int(size) + 1, "input": inp, "output": outp,
                "cache_read": _num(t.get("cache_read")) or 0.0}
        cw = _num(t.get("cache_write"))
        if cw is not None:
            item["cache_write"] = cw
        elif provider == "anthropic":
            item["cache_write"] = inp * 1.25
        out.append(item)
    return sorted(out, key=lambda o: o["min_prompt_tokens"])


#: mitm provider -> models.dev ``api.json`` top-level key.
_MODELS_DEV_KEY = {"opencode": "opencode-go", "anthropic": "anthropic", "openai": "openai"}


def _parse_models_dev(data: dict, provider: str) -> dict[str, dict]:
    """models.dev ``api.json``: per model ``cost`` = {input, output, cache_read[,
    cache_write][, tiers]} per 1M tokens, ``limit.context``. Models without a
    numeric input and output (image-only entries) are skipped. For Anthropic a
    missing cache_write is 1.25x input; prompt-size ``tiers`` are kept for
    Anthropic and OpenAI only (OpenCode keeps its own catalog tiers)."""
    models: dict[str, dict] = {}
    for mid, m in ((data.get(_MODELS_DEV_KEY[provider]) or {}).get("models") or {}).items():
        cost = m.get("cost") or {}
        inp, outp = _num(cost.get("input")), _num(cost.get("output"))
        if inp is None or outp is None:
            continue
        item: dict = {"input": inp, "output": outp, "cache_read": _num(cost.get("cache_read")) or 0.0}
        cw = _num(cost.get("cache_write"))
        if cw is not None:
            item["cache_write"] = cw
        elif provider == "anthropic":
            item["cache_write"] = inp * 1.25
        if provider != "opencode":
            tiers = _models_dev_tiers(cost, provider)
            if tiers:
                item["overrides"] = tiers
        ctx = (m.get("limit") or {}).get("context")
        if ctx is not None:
            item["context_length"] = int(ctx)
        models[mid] = item
    return models


_models_dev_memo: dict | None = None


@contextlib.contextmanager
def shared_models_dev():
    """Within this block every models.dev provider reuses ONE download (the file is
    several MB and one refresh reads it for OpenCode, Anthropic and OpenAI)."""
    global _models_dev_memo
    _models_dev_memo = {}
    try:
        yield
    finally:
        _models_dev_memo = None


def _models_dev() -> dict:
    if _models_dev_memo is None:
        return _http_json(MODELS_DEV_URL, {"User-Agent": _BROWSER_UA})
    if "data" not in _models_dev_memo:
        try:
            _models_dev_memo["data"] = _http_json(MODELS_DEV_URL, {"User-Agent": _BROWSER_UA})
        except Exception as e:  # noqa: BLE001 — a failed download is shared too (one timeout, not three)
            _models_dev_memo["data"] = e
    data = _models_dev_memo["data"]
    if isinstance(data, Exception):
        raise data
    return data


def fetch_direct(provider: str) -> dict[str, dict]:
    """OpenRouter + Nous Portal ``/models`` over HTTP; OpenCode, Anthropic and OpenAI
    from models.dev.

    Nous uses the DISCOUNTED top-level pricing; its public endpoint needs a
    browser-like User-Agent or Cloudflare 403s it.
    """
    if provider == "openrouter":
        return _parse_openai_style_models(_http_json(OPENROUTER_MODELS_URL), with_context=True)
    if provider == "nous":
        return _parse_openai_style_models(
            _http_json(NOUS_MODELS_URL, {"User-Agent": _BROWSER_UA}), with_context=False)
    if provider in _MODELS_DEV_KEY:
        return _parse_models_dev(_models_dev(), provider)
    raise ValueError(f"unknown provider {provider!r}")


ADAPTERS = {
    "llm-pricing": fetch_llm_pricing,
    "models-pricing": fetch_models_pricing,
    "direct": fetch_direct,
}


def fetch(source: str, provider: str) -> dict[str, dict]:
    """One adapter, one provider. Raises on failure."""
    try:
        adapter = ADAPTERS[source]
    except KeyError:
        raise ValueError(f"unknown pricing source {source!r} (expected one of {SOURCE_NAMES})") from None
    return adapter(provider)
