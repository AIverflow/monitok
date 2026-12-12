"""Pricing for Monitok usage records (moved out of the monitok_capture addon).

The capture addon no longer computes cost — it only records what providers
actually returned (token counts). Pricing is the application's job: this
module holds the price table and turns a record's tokens into a cost.

Seed values are the ones previously embedded in the capture addon and the
older usage CLI (kept as the migration baseline). A dated price
history + provider polling will replace the static table later; the
function signature is designed so ``cost_for`` can later resolve the rate
effective at the record's timestamp without changing callers.

OpenCode (provider "opencode", host opencode.ai) is a subscription gateway:
its /models endpoints expose no pricing API, so the per-1M-token metering
rates published at https://opencode.ai/docs/go are seeded in
OPENCODE_PRICING below. These are a DISTINCT offering from the same model
direct or via OpenRouter/Nous (different rates) — opencode-billed records
resolve only through the opencode catalog and never borrow another
offering's rate.
"""

import contextlib
import functools
import hashlib
import json
import math
import os
import re
from datetime import datetime, timezone

from monitok import config

# Best-effort pricing in USD per 1M tokens: [input, output, cache_read, cache_write].
# cache_read is the rate charged on cache-hit input tokens (DeepSeek's
# "special" pricing: hits cost 2% of the input rate, e.g. $0.0028 vs $0.14).
# cache_write is the rate charged on cache-creation input tokens.
# Entries with only two elements default cache_read to 0.0 (free cache)
# and cache_write to the base input rate. Entries with three elements
# default cache_write to the base input rate (unless an Anthropic
# model gets an explicit 4th element below).
# Keyed by substring match against the model id (FIRST match wins ->
# more specific ids must come BEFORE their generic prefixes).
PRICING = {
    # Free-tier variants — MUST precede their base models so the ":free"
    # substring resolves first (e.g. "tencent/hy3:free" must never match the
    # paid "tencent/hy3" rate). ":free" is OpenRouter's free-tier marker = $0.
    "stepfun/step-3.7-flash:free": [0, 0, 0, 0],
    "tencent/hy3:free": [0, 0, 0, 0],
    "qwen3-coder:free": [0, 0, 0, 0],
    "poolside/laguna-s-2.1:free": [0, 0, 0, 0],
    "nvidia/nemotron-3-ultra-550b-a55b:free": [0, 0, 0, 0],
    "nvidia/nemotron-3-super-120b-a12b:free": [0, 0, 0, 0],
    # DeepSeek (direct / OpenRouter / Nous Portal). Direct cache-hit input is
    # billed at 2% of the input rate (verified from user's DeepSeek billing
    # CSV: $0.0028 cache-hit / $0.14 cache-miss / $0.28 output).
    # cache_write defaults to base input rate (pin) when not explicitly listed.
    "deepseek-v4-flash-0731": [0.01, 0.02, 0.0002, 0.01],   # Nous Portal rate
    "deepseek-v4-flash": [0.14, 0.28, 0.0028, 0.14],        # DeepSeek direct / OpenRouter
    "deepseek-v4-pro": [0.435, 0.87, 0.0087, 0.435],         # OpenRouter live rate
    "deepseek-chat": [0.14, 0.28, 0.0028, 0.14],
    "deepseek-reasoner": [0.55, 2.19, 0.011, 0.55],
    "deepseek-coder": [0.14, 0.28, 0.0028, 0.14],
    # OpenAI standard API rates (USD/1M tokens), verified from:
    # https://developers.openai.com/api/docs/pricing (2026-10-05).
    # GPT-5.6 Sol is promotional at least through 2026-11-21; review then.
    # Estimates only: Codex subscription charges are not API token bills.
    "gpt-6.1-sol": [2.00, 10.00, 0.10, 2.50],
    "gpt-6-sol": [2.00, 10.00, 0.20, 2.50],
    "gpt-6-luna": [0.10, 0.50, 0.01, 0.125],
    "gpt-6-astra": [10.00, 50.00, 1.00, 12.50],
    "gpt-5.6-sol": [4.00, 20.00, 0.40, 5.00],
    "gpt-5.6-luna": [0.20, 1.20, 0.02, 0.25],
    "gpt-5.3-codex": [1.75, 14.00, 0.175, 1.75],
    "gpt-5.2-codex": [1.75, 14.00, 0.175, 1.75],
    # Older Codex sources: /api/docs/models/<model-id>.
    "gpt-5.1-codex-mini": [0.25, 2.00, 0.025, 0.25],
    "gpt-5.1-codex-max": [1.25, 10.00, 0.125, 1.25],
    "gpt-5.1-codex": [1.25, 10.00, 0.125, 1.25],
    "gpt-4o-mini": [0.15, 0.60, 0.0, 0.15],
    "gpt-4o": [2.50, 10.00, 0.25, 2.50],
    "gpt-4-turbo": [10.00, 30.00, 1.00, 10.00],
    "gpt-4": [30.00, 60.00, 3.00, 30.00],
    "gpt-3.5-turbo": [0.50, 1.50, 0.05, 0.50],
    # Anthropic (source: https://platform.claude.com/docs/en/about-claude/pricing).
    # cache_read = 10% of input rate (Anthropic's standard cache-hit pricing).
    # cache_write = 1.25x base input rate (5-min TTL cache creation).
    # Haiku 5.5 (released 2026-10-08): prompts over 100K tokens use the higher tier, see STATIC_OVERRIDES.
    "claude-haiku-5-5": [0.10, 0.50, 0.01, 0.125],
    "claude-haiku-5.5": [0.10, 0.50, 0.01, 0.125],
    "claude-haiku-4-5": [1.00, 5.00, 0.10, 1.25],
    "claude-3-5-sonnet": [3.00, 15.00, 0.30, 3.75],
    "claude-3-5-haiku": [0.80, 4.00, 0.08, 1.00],
    "claude-3-opus": [15.00, 75.00, 1.50, 18.75],
    "claude-3-sonnet": [3.00, 15.00, 0.30, 3.75],
    "claude-3-haiku": [0.25, 1.25, 0.025, 0.3125],
    "claude-sonnet-5": [1.6, 8.0, 0.16, 2.0],        # Nous Portal (anthropic/claude-sonnet-5)
    # Opus 5.5 standard API price (platform.claude.com pricing; 5 min cache write).
    # Before "claude-opus-5": first substring match wins.
    "claude-opus-5-5": [4.0, 20.0, 0.20, 5.0],
    "claude-opus-5.5": [4.0, 20.0, 0.20, 5.0],
    "claude-opus-5": [8.0, 40.0, 0.80, 10.0],         # Nous Portal (anthropic/claude-opus-5-fast)
    # OpenAI (newer)
    "gpt-5.6-terra": [1.0, 6.0, 0.10, 1.0],
    "text-embedding-3-small": [0.02, 0, 0.0, 0.02],   # embedding model — no output cost
}

#: Dated static rates. Every PRICING entry is valid from 1970-01-01 (i.e.
#: forever) unless its key appears here. Editing a rate must never rewrite past
#: costs: instead of overwriting the old value, list ALL dated rates for the key,
#: ascending by ``valid_from`` (UTC ``YYYY-MM-DD``), first one far in the past, and
#: put the LATEST rate in PRICING as well (tests keep the two in sync):
#:
#:     "gpt-4o": [("1970-01-01", [2.50, 10.00, 0.25, 2.50]),
#:                ("2026-11-01", [2.00, 8.00, 0.20, 2.00])],
#:
#: A call is priced with the entry effective at its ``ts``; ``ts=None`` uses PRICING
#: (latest). Same substring keys / FIRST-match-wins as PRICING.
PRICING_HISTORY: dict[str, list[tuple[str, list]]] = {}

# Prompt-size tiered pricing (same shape as the APIs' "overrides" array).
# Applied when a request's input tokens >= min_prompt_tokens. Substring keys
# like PRICING — entries must precede their base model's entry so the more
# specific id matches first.
STATIC_OVERRIDES: dict[str, list[dict]] = {
    # Official OpenAI long-context rates apply strictly ABOVE 272K input.
    "gpt-6.1-sol": [
        {"min_prompt_tokens": 272_001, "input": 4.0, "output": 15.0, "cache_read": 0.20, "cache_write": 5.0},
    ],
    "gpt-6-sol": [
        {"min_prompt_tokens": 272_001, "input": 4.0, "output": 15.0, "cache_read": 0.40, "cache_write": 5.0},
    ],
    "gpt-6-luna": [
        {"min_prompt_tokens": 272_001, "input": 0.20, "output": 0.75, "cache_read": 0.02, "cache_write": 0.25},
    ],
    "gpt-6-astra": [
        {"min_prompt_tokens": 272_001, "input": 20.0, "output": 75.0, "cache_read": 2.0, "cache_write": 25.0},
    ],
    "gpt-5.6-sol": [
        {"min_prompt_tokens": 272_001, "input": 8.0, "output": 30.0, "cache_read": 0.80, "cache_write": 10.0},
    ],
    "gpt-5.6-luna": [
        {"min_prompt_tokens": 272_001, "input": 0.40, "output": 1.80, "cache_read": 0.04, "cache_write": 0.50},
    ],
    # Official Haiku 5.5 long-prompt tier applies strictly ABOVE 100K input.
    "claude-haiku-5-5": [
        {"min_prompt_tokens": 100_001, "input": 0.50, "output": 2.50, "cache_read": 0.05, "cache_write": 0.625},
    ],
    "claude-haiku-5.5": [
        {"min_prompt_tokens": 100_001, "input": 0.50, "output": 2.50, "cache_read": 0.05, "cache_write": 0.625},
    ],
    "gpt-5.6-terra": [
        {"min_prompt_tokens": 272_000, "input": 2.0, "output": 9.0, "cache_read": 0.2},
    ],
}

# OpenCode gateway (provider "opencode") — USD per 1M tokens:
# [input, output, cache_read], optionally a 4th dict of prompt-size tiers.
# Same [in, out, cache] shape as PRICING; the optional 4th element carries
# STATIC_OVERRIDES-shaped tiers (saturation pricing) in one entry.
# Source: https://opencode.ai/docs/go (metering rates for the $10/mo Go
# plan; the /models endpoints return no pricing). Distinct offering — the
# same model direct or via OpenRouter has different rates.
OPENCODE_PRICING: dict[str, tuple] = {
    "glm-5.3-flash": (0.15, 0.50, 0.03,
                       [{"min_prompt_tokens": 380_000, "input": 0.375, "output": 1.25, "cache_read": 0.075}], 0.15),
    "glm-5.3": (1.40, 4.40, 0.26, 1.40),
    "glm-5.2": (1.40, 4.40, 0.26, 1.40),
    "glm-5.1": (1.40, 4.40, 0.26, 1.40),
    "deepseek-v4-flash": (0.22, 0.66, 0.007, 0.22),   # off-peak; peak doubles, see _is_deepseek_peak
    "deepseek-v4-pro": (0.66, 1.98, 0.022, 0.66),     # off-peak
    "deepseek-v4-flash-vision-exp": (0.22, 0.66, 0.007, 0.22),
    "kimi-k3": (3.00, 15.00, 0.30, 3.00),
    "kimi-k2.7-code": (0.95, 4.00, 0.19, 0.95),
    "kimi-k2.6": (0.95, 4.00, 0.16, 0.95),
    "grok-4.6": (2.00, 6.00, 0.50,
                  [{"min_prompt_tokens": 200_000, "input": 4.00, "output": 12.00, "cache_read": 1.00}], 2.00),
    "gpt-5.6-luna": (0.20, 1.20, 0.02,
                     [{"min_prompt_tokens": 272_000, "input": 0.40, "output": 1.80, "cache_read": 0.04}], 0.20),
    "minimax-m3": (0.30, 1.20, 0.06, 0.30),
    "minimax-m2.7": (0.30, 1.20, 0.06, 0.30),
    "mimo-v2.5": (0.14, 0.28, 0.0028, 0.14),
    "mimo-v2.5-pro": (0.435, 0.87, 0.003625, 0.435),
    "qwen3.8-flash": (0.15, 0.47, 0.016, 0.15),
    "qwen3.8-max": (2.00, 6.00, 0.25, 2.00),
    "qwen3.7-max": (2.50, 7.50, 0.50, 2.50),
    "qwen3.7-plus": (0.40, 1.60, 0.04,
                     [{"min_prompt_tokens": 256_000, "input": 1.20, "output": 4.80, "cache_read": 0.12}], 0.40),
    "qwen3.6-plus": (0.50, 3.00, 0.05,
                     [{"min_prompt_tokens": 256_000, "input": 2.00, "output": 6.00, "cache_read": 0.20}], 0.50),
    "longcat-2.0": (0.30, 1.20, 0.006, 0.30),
    "muse-spark-1.2-contributor-free": (0, 0, 0, 0),
    "muse-spark-1.3-contributor-free": (0, 0, 0, 0),
    "muse-spark-1.2-contributor": (0.10, 0.20, 0.002, 0.10),
    "muse-spark-1.3-contributor": (0.10, 0.20, 0.002, 0.10),
    "hy4-preview": (0.834, 2.501, 0.042, 0.834),
    "omen-alpha": (0.20, 0.66, 0.04, 0.20),
    "hy3": (0.14, 0.58, 0.035, 0.14),
}

#: Official DeepSeek peak windows (UTC): 01:00-04:00 and 06:00-10:00, Monday-Friday;
#: peak = 2x the off-peak rate on input/output/cache. Chinese public holidays are
#: off-peak all day officially; see _CHINA_HOLIDAYS (2026 only, no make-up workdays known).
#: https://api-docs.deepseek.com/quick_start/pricing. Peak pricing started
#: 2026-08-16 16:00 UTC (secondary sources; the official page gives no date).
#: Applies to DeepSeek direct and OpenCode; OpenRouter/Nous follow their own
#: catalog (time-based ``overrides``) and are never peak-doubled by this rule.
_DEEPSEEK_PEAK_WINDOWS: tuple[tuple[int, int], ...] = ((1, 4), (6, 10))
_DEEPSEEK_PEAK_FROM = datetime(2026, 8, 16, 16, tzinfo=timezone.utc)
_DEEPSEEK_PEAK_MODELS = ("deepseek-v4-flash", "deepseek-v4.1-flash", "deepseek-flash",
                         "deepseek-v4-pro")


#: Chinese public holidays (inclusive UTC date ranges): DeepSeek treats them as off-peak all day.
#: Source: https://publicholidays.cn/ (2026; 2027 is still estimated there, so not listed).
_CHINA_HOLIDAYS: tuple[tuple[str, str], ...] = (
    ("2026-01-01", "2026-01-03"), ("2026-02-15", "2026-02-23"), ("2026-04-04", "2026-04-06"),
    ("2026-05-01", "2026-05-05"), ("2026-06-19", "2026-06-21"), ("2026-09-25", "2026-09-27"),
    ("2026-10-01", "2026-10-07"),
)


def _parse_utc(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)


def _is_deepseek_peak(ts: str | None) -> bool:
    """True when *ts* falls in a DeepSeek peak window (Mon-Fri only, UTC, from 2026-08-16)."""
    dt = _parse_utc(ts)
    if dt is None or dt < _DEEPSEEK_PEAK_FROM or dt.weekday() >= 5:
        return False
    day = dt.date().isoformat()
    if any(a <= day <= b for a, b in _CHINA_HOLIDAYS):
        return False
    return any(start <= dt.hour < end for start, end in _DEEPSEEK_PEAK_WINDOWS)


def _apply_deepseek_peak(model: str, ts: str | None,
                         rate: tuple[float, float, float, float]) -> tuple[float, float, float, float]:
    """Double one already-resolved off-peak rate during DeepSeek peak hours."""
    if any(p in model for p in _DEEPSEEK_PEAK_MODELS) and _is_deepseek_peak(ts):
        pin, pout, pcache, pwrite = rate
        return pin * 2, pout * 2, pcache * 2, pwrite * 2
    return rate


#: DeepSeek direct API off-peak rates (USD/1M): ``(in, out, cache_read, cache_write)``.
#: Current table from https://api-docs.deepseek.com/quick_start/pricing. Legacy ids
#: (deepseek-v4-flash, -vision-exp, v4.1) are billed at the Flash price.
#: Before 2026-08-16 the older PRICING rates apply (no peak pricing then).
_DEEPSEEK_DIRECT: dict[str, tuple[float, float, float, float]] = {
    "deepseek-v4-pro": (0.66, 1.98, 0.022, 0.66),
    "deepseek-v4.1-flash": (0.15, 0.60, 0.003, 0.15),
    "deepseek-v4-flash": (0.15, 0.60, 0.003, 0.15),
    "deepseek-flash": (0.15, 0.60, 0.003, 0.15),
}


def _resolve_deepseek_direct(model: str, ts: str | None) -> tuple[float, float, float, float] | None:
    """DeepSeek-direct rate at *ts* with peak doubling, or None for other models."""
    for key, rate in _DEEPSEEK_DIRECT.items():
        if key in model:
            dt = _parse_utc(ts)
            if dt is not None and dt < _DEEPSEEK_PEAK_FROM:
                return None  # old table (PRICING) priced the pre-change period
            return _apply_deepseek_peak(model, ts, rate)
    return None


# --- Manual price overrides -------------------------------------------------
#: JSON file with the user's manual rates; highest priority in ``_resolve_price``.
#: Path: env ``MONITOK_PRICE_OVERRIDES_FILE`` (tests) else ``price_overrides.json`` under ``config.DATA_DIR``.
#: Shape: ``{"overrides": [{"provider", "model", "in", "out", "cache_read",
#: "effective_from"?}]}`` — USD per 1M tokens. One entry per (provider, model): the
#: exact pair as captured (provider compared case-insensitively, model exact).
#: ``effective_from`` is a UTC ``YYYY-MM-DD``: calls on/after that date use the manual
#: rate, earlier calls keep their normal price; absent = the whole history. All zeros =
#: free. cache_write follows the usual rule (1.25x input for Anthropic, else input).
#: A verified OpenRouter ``actual`` charge is never overridden (parser keeps it).
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_ov_cache: tuple | None = None  # ((path, mtime_ns, size), {(provider_lc, model): entry})
_ov_hold = 0  # >0 inside overrides_snapshot(): load_overrides() skips the file stat


@functools.lru_cache(maxsize=512)
def _provider_key_str(provider: str) -> str:
    return re.sub(r"[^a-z0-9]", "", provider.lower())


def provider_key(provider) -> str:
    """Shared provider normaliser for override store AND lookup: lowercase alphanumerics only,
    so the display name ("Z.ai") and the raw capture name ("zai") are the same key."""
    return _provider_key_str(provider if type(provider) is str else str(provider))


def overrides_path() -> str:
    return config.overrides_file()


@contextlib.contextmanager
def overrides_snapshot():
    """Check the overrides file once, then serve that state for the whole block.

    ``load_overrides()`` stats the file on every call, and the per-record pricing
    path calls it once per record (hundreds of thousands of stats per parse or
    aggregation pass). Wrap a pass in this block to pay one stat per pass instead;
    a file edited mid-pass is picked up by the next pass. Nests; not thread-safe
    (single-process tool).
    """
    global _ov_hold
    load_overrides()  # the one check of this pass
    _ov_hold += 1
    try:
        yield
    finally:
        _ov_hold -= 1


def load_overrides() -> dict[tuple[str, str], dict]:
    """Current overrides keyed by ``(provider_key(provider), model)``; reloaded when the
    file's mtime/size changes (so a hand edit or an API write is seen without restart)."""
    global _ov_cache
    if _ov_hold and _ov_cache is not None:
        return _ov_cache[1]
    path = overrides_path()
    try:
        st = os.stat(path)
        sig = (path, st.st_mtime_ns, st.st_size)
    except OSError:
        sig = (path, None, None)
    if _ov_cache is not None and _ov_cache[0] == sig:
        return _ov_cache[1]
    entries: dict[tuple[str, str], dict] = {}
    if sig[1] is not None:
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            for e in data.get("overrides", []):
                try:
                    clean = validate_override(e)
                except ValueError:
                    continue  # skip a bad hand-edited entry, keep the rest
                entries[(provider_key(clean["provider"]), clean["model"])] = clean
        except (OSError, ValueError, AttributeError):
            entries = {}
    _ov_cache = (sig, entries)
    return entries


def validate_override(e) -> dict:
    """Return a clean entry or raise ValueError (finite numbers >= 0, optional date)."""
    if not isinstance(e, dict):
        raise ValueError("override must be an object")
    out: dict = {}
    for k in ("provider", "model"):
        v = e.get(k)
        if not isinstance(v, str) or not v.strip():
            raise ValueError(f"{k} must be a non-empty string")
        out[k] = v.strip()
    for k in ("in", "out", "cache_read"):
        v = e.get(k)
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            raise ValueError(f"{k} must be a number")
        try:
            v = float(v)  # a huge int raises OverflowError
        except OverflowError:
            raise ValueError(f"{k} must be finite and >= 0") from None
        if not math.isfinite(v) or v < 0:
            raise ValueError(f"{k} must be finite and >= 0")
        out[k] = v
    ef = e.get("effective_from")
    if ef not in (None, ""):
        if not isinstance(ef, str) or not _DATE_RE.match(ef):
            raise ValueError("effective_from must be YYYY-MM-DD")
        try:
            datetime.strptime(ef, "%Y-%m-%d")
        except ValueError:
            raise ValueError("effective_from is not a valid date") from None
        out["effective_from"] = ef
    return out


def _write_overrides(entries: dict) -> None:
    """Atomic write: temp file in the same dir, fsync, ``os.replace``."""
    path = overrides_path()
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"overrides": sorted(entries.values(), key=lambda x: (x["provider"].lower(), x["model"]))},
                  f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def set_override(e: dict) -> dict:
    """Validate and upsert one override (replaces the pair's previous entry)."""
    clean = validate_override(e)
    entries = dict(load_overrides())
    entries[(provider_key(clean["provider"]), clean["model"])] = clean
    _write_overrides(entries)
    load_overrides()
    return clean


def delete_override(provider: str, model: str) -> bool:
    """Remove the pair's override; False when there was none."""
    entries = dict(load_overrides())
    if entries.pop((provider_key(provider), str(model).strip()), None) is None:
        return False
    _write_overrides(entries)
    load_overrides()
    return True


def override_for(model: str, provider: str, ts: str | None = None) -> dict | None:
    """The override entry that applies to this call (pair match + ``effective_from``), or None.
    ``ts=None`` means "now/latest": the entry applies regardless of its date."""
    e = load_overrides().get((provider_key(provider), model))
    if e is None:
        return None
    ef = e.get("effective_from")
    if ef and ts and str(ts)[:10] < ef:
        return None
    return e


def manual_rate(model: str, provider: str,
                ts: str | None = None) -> tuple[float, float, float, float] | None:
    """``(in, out, cache_read, cache_write)`` from a matching manual override, or None."""
    e = override_for(model, provider, ts)
    if e is None:
        return None
    pin = e["in"]
    anthropic = str(provider).lower() == "anthropic" or "claude" in model.lower()
    return (pin, e["out"], e["cache_read"], pin * 1.25 if anthropic else pin)


def _is_free_name(model: str) -> bool:
    """Free-tier naming convention: ``...:free`` (OpenRouter/Nous) or ``...-free``
    (OpenCode). Checked BEFORE any substring table so ``deepseek-v4-flash-free``
    never inherits the paid ``deepseek-v4-flash`` rate."""
    m = (model or "").lower()
    return m.endswith(":free") or m.endswith("-free")


_FREE = (0.0, 0.0, 0.0, 0.0)


def _cached_rate(provider_key: str, ts: str | None, tokens_in: int):
    """Dated-cache rate for *provider_key* as ``(in, out, cache_read, cache_write)``, or None
    when the cache has no entry. An all-zero entry is a known free price."""
    from monitok import autopricing  # lazy: autopricing imports this module

    if not autopricing.ENABLED:
        return None
    item = autopricing.entry_for(ts or "", provider_key)
    if item is None:
        return None
    pin, pout, pcache = item["input"], item["output"], item.get("cache_read", 0.0)
    pwrite = item.get("cache_write", pin)
    return _pick_override(pin, pout, pcache, pwrite, item.get("overrides") or [], tokens_in, ts)


#: Direct Anthropic / OpenAI calls resolve through the dated cache under
#: ``<provider>:<model id>`` keys (models.dev feed), then the static table.
_DIRECT_PROVIDERS = ("anthropic", "openai")
_DATE_SUFFIX = re.compile(r"(-\d{8}|-\d{4}-\d{2}-\d{2}|-latest)$")


def _direct_keys(prov: str, model: str) -> tuple[str, ...]:
    """Cache keys for a direct-provider model: the id as captured, then without a
    dated / ``-latest`` suffix (``claude-haiku-4-5-20251002`` -> ``claude-haiku-4-5``).
    The ``<provider>:`` key never collides with the OpenRouter/Nous keys. An id with a
    ``/`` (``anthropic/claude-...``) gets no key: ``autopricing.entry_for`` would retry
    it without its first segment and reach the OpenRouter / static-seed entries."""
    if "/" in model:
        return ()
    keys = [f"{prov}:{model}"]
    base = _DATE_SUFFIX.sub("", model)
    if base != model:
        keys.append(f"{prov}:{base}")
    return tuple(keys)


def _normalize_rate(val) -> tuple[float, float, float, float]:
    v = tuple(val)
    if len(v) == 2:
        v = (v[0], v[1], 0.0, v[0])  # cache-free default, cache_write=base input rate
    elif len(v) == 3:
        v = (v[0], v[1], v[2], v[0])  # cache_write defaults to base input rate
    return v  # type: ignore[return-value]


def price_for(model: str, provider: str = "",
              ts: str | None = None) -> tuple[float, float, float, float] | None:
    """Return ``(in, out, cache_read, cache_write)`` USD-per-1M-tokens for a model, or None if unknown.

    With *ts*, a key listed in PRICING_HISTORY resolves to the rate effective at
    that instant (UTC date compare); without it, the latest rate in PRICING.
    """
    if not model:
        return None
    for key, val in PRICING.items():
        if key in model:
            history = PRICING_HISTORY.get(key)
            if history and ts:
                day = str(ts)[:10]
                for valid_from, rate in reversed(history):
                    if day >= valid_from:
                        return _normalize_rate(rate)
                return _normalize_rate(history[0][1])  # before the first entry: earliest rate
            return _normalize_rate(val)
    return None


#: The cost parts every record carries; ``cost_unsplit`` holds the part of a real
#: total that could not be attributed (no catalog rate). Invariant: the five add up
#: to ``cost`` (rounding aside).
COST_PARTS = ("cost_in", "cost_out", "cost_cache_read", "cost_cache_write", "cost_unsplit")


def prompt_size(tokens_in: int, tokens_cache_read: int = 0,
                tokens_cache_write: int = 0) -> int:
    """Prompt size that selects a prompt-size tier: the whole prompt, cached parts included.

    Providers count cache reads and cache writes against their long-context threshold
    (Anthropic: the total input, cache reads and writes included), so this is
    ``tokens_in + tokens_cache_read + tokens_cache_write``, the same quantity as the
    dashboard's "Avg Prompt (incl. cache)". Every caller that picks a tier passes this
    (as the ``tokens_in`` argument of ``rate_for`` / ``_resolve_price``), so billing and
    the reported rates agree.
    """
    return (max(0, int(tokens_in or 0)) + max(0, int(tokens_cache_read or 0))
            + max(0, int(tokens_cache_write or 0)))


def cost_breakdown(model: str, provider: str, tokens_in: int,
                   tokens_out: int, tokens_cache_hit: int = 0,
                   tokens_cache_write: int = 0,
                   ts: str | None = None) -> tuple[dict[str, float], bool]:
    """THE cost formula: ``(parts, priced)`` from token counts and the resolved rate.

    ``tokens_in`` is the UNCACHED input for every provider (the parser takes the cached
    part out of OpenAI-style prompt_tokens); ``tokens_cache_hit`` is read on top of it.
    ``parts`` has ``cost_in`` (non-cached input), ``cost_out``, ``cost_cache_read``,
    ``cost_cache_write`` (unrounded, ``cost_unsplit`` is always 0 here). Unknown models
    return all-zero parts and ``priced`` False (no price => no cost, never negative).
    ``cost_with_status`` and the per-call split both derive from this one function.
    """
    parts = dict.fromkeys(COST_PARTS, 0.0)
    tin = max(0, int(tokens_in or 0))
    tcached = max(0, int(tokens_cache_hit or 0))
    twritten = max(0, int(tokens_cache_write or 0))
    # Prompt-size tiers look at the whole prompt: uncached + cache read + cache write.
    price = _resolve_price(model, provider, ts, prompt_size(tin, tcached, twritten))
    if price is None:
        return parts, False
    pin, pout, pcache, pwrite = price
    tout = max(0, int(tokens_out or 0))
    parts["cost_in"] = tin / 1_000_000 * pin
    parts["cost_cache_read"] = tcached / 1_000_000 * pcache
    parts["cost_cache_write"] = twritten / 1_000_000 * pwrite
    parts["cost_out"] = tout / 1_000_000 * pout
    return parts, True


def cost_with_status(model: str, provider: str, tokens_in: int,
                     tokens_out: int, tokens_cache_hit: int = 0,
                     tokens_cache_write: int = 0,
                     ts: str | None = None) -> tuple[float, bool]:
    """Compute a record's cost in USD from its token counts.

    Returns ``(cost, priced)``. Unknown models return ``(0.0, False)`` (no price => no
    cost, never a negative); ``priced`` is what the ``unpriced`` label is built on.

    Cache-hit input is billed at the model's ``cache_read`` rate (from the
    cache/API when available, the static 3rd element otherwise; $0 when
    unknown). DeepSeek direct's "special" 2% cache rate is encoded in the
    static table. Prompt-size tiered pricing (``overrides``) is applied when
    the request's input exceeds a model's threshold (e.g. OpenAI terra ≥
    272k tokens → rate doubles).

    Cache-creation tokens (``tokens_cache_write``) are billed at the
    model's ``cache_write`` rate, defaulting to the base input rate
    when not explicitly listed in the pricing table.

    When *ts* is given, the autopricing cache is consulted first (dated
    price history overlays this static seed — see autopricing.py); when the
    cache has no entry for the model, this table is the fallback.
    """
    parts, priced = cost_breakdown(model, provider, tokens_in, tokens_out,
                                   tokens_cache_hit, tokens_cache_write, ts)
    return round(sum(parts.values()), 6), priced


def split_total(total: float, parts: dict[str, float], priced: bool) -> dict[str, float]:
    """Attribute a real *total* (OpenRouter charge, legacy embedded cost) to the cost
    parts, pro rata to *parts* estimated at catalog rates. No catalog rate (unpriced, or
    the estimate is 0 while the total is not): everything goes to ``cost_unsplit``."""
    out = dict.fromkeys(COST_PARTS, 0.0)
    est = sum(parts.values())
    if total <= 0:
        return out
    if not priced or est <= 0:
        out["cost_unsplit"] = total
        return out
    scale = total / est
    for k in COST_PARTS[:4]:
        out[k] = parts[k] * scale
    return out


def cost_for(model: str, provider: str, tokens_in: int,
             tokens_out: int, tokens_cache_hit: int = 0,
             tokens_cache_write: int = 0,
             ts: str | None = None) -> float:
    """Cost in USD (see ``cost_with_status``); unknown models cost 0.0."""
    return cost_with_status(model, provider, tokens_in, tokens_out,
                            tokens_cache_hit, tokens_cache_write, ts)[0]


def _in_time_window(o: dict, ts: str | None) -> bool:
    """True when *ts* (UTC) falls in a time-based override ``o``: ``utc_days``
    (lowercase weekday names) plus ``utc_start``/``utc_end`` as HHMM ints. An end
    at or before the start wraps past midnight (OpenRouter encodes 1000->0 so)."""
    dt = _parse_utc(ts)
    if dt is None or dt.strftime("%A").lower() not in (o.get("utc_days") or ()):
        return False
    t, start, end = dt.hour * 100 + dt.minute, int(o.get("utc_start", 0)), int(o.get("utc_end", 0))
    return start <= t < end if start < end else (t >= start or t < end)


def _pick_override(pin: float, pout: float, pcache: float, pwrite: float, overrides: list[dict],
                    tokens_in: int, ts: str | None = None) -> tuple[float, float, float, float]:
    """Apply ``overrides``: prompt-size tiers (``min_prompt_tokens``) and time-of-day
    entries (``utc_days``/``utc_start``/``utc_end``, matched against *ts*). Later
    matching entries win. *tokens_in* is the whole prompt size, ``prompt_size``
    (uncached input + cache read + cache write), not the uncached input alone."""
    for o in overrides or ():
        if "utc_days" in o:
            if not _in_time_window(o, ts):
                continue
        elif tokens_in < o.get("min_prompt_tokens", float("inf")):
            continue
        pin, pout, pcache = o["input"], o["output"], o.get("cache_read", 0.0)
        pwrite = o.get("cache_write", pin)
    return pin, pout, pcache, pwrite


def _resolve_price(model: str, provider: str, ts: str | None,
                   tokens_in: int = 0) -> tuple[float, float, float, float] | None:
    """Dated cache lookup first (when ts given), then the provider catalog.

    Resolution order:
    1. opencode-billed records (provider "opencode") resolve ONLY through the
       OpenCode gateway catalog (distinct offering — a subscription gateway
       with its own metering rates, incl. DeepSeek peak-hour doubling). They
       never read the generic table or the OpenRouter/Nous caches.
    2. The dated autopricing cache: ``nous/<model>`` → Nous Portal rates,
       bare ``<model>`` → OpenRouter rates (OR cache stores bare ids).
    3. Direct Anthropic / OpenAI → their own dated entries (``anthropic:<id>``,
       ``openai:<id>``, models.dev feed), then the static table. Never the OR/Nous
       entries.
    4. Other direct providers (deepseek, ...) → static table only. This is
       load-bearing: OR's cache entry ``deepseek/deepseek-v4-flash`` carries
       a *different* cache_read (0.028) than DeepSeek direct (0.0028), so a
       direct record must never resolve through it.
    """
    manual = manual_rate(model, provider, ts)
    if manual is not None:  # user override beats every source
        return manual
    prov = str(provider).lower()
    if prov == "opencode":
        return _resolve_opencode(model, ts, tokens_in)
    if ts:
        keys = (f"nous/{model}",) if prov == "nous" else (model,) if prov == "openrouter" else (
            _direct_keys(prov, model) if prov in _DIRECT_PROVIDERS else ())
        for key in keys:  # other providers (deepseek, ...): static table only
            try:
                rate = _cached_rate(key, ts, tokens_in)
            except Exception:  # noqa: BLE001 — autopricing must never break pricing
                rate = None
            if rate is not None:
                return rate
    if _is_free_name(model):
        return _FREE
    if prov == "deepseek":
        direct = _resolve_deepseek_direct(model, ts)
        if direct is not None:
            return direct
    base = price_for(model, provider, ts)
    if base is None:
        return None
    for key, overrides in STATIC_OVERRIDES.items():
        if key in model:
            return _pick_override(base[0], base[1], base[2], base[3], overrides, tokens_in)
    return base


def _resolve_opencode(model: str, ts: str | None, tokens_in: int) -> tuple[float, float, float, float] | None:
    """Resolve an opencode-billed record: gateway catalog + DeepSeek peak windows.

    1. ``opencode/<model>`` dated entry in the autopricing cache (future
       source when OpenCode exposes a pricing API) wins — same dated-cache
       overlay semantics as the other providers.
    2. Static OPENCODE_PRICING seed, with prompt-size tiers and the DeepSeek
       peak-hour doubling (peak = 2x off-peak on input/output/cache_read).

    Returns None when the model is unknown so callers keep "no price =>
    no cost" semantics instead of silently billing $0 for a known gateway.
    """
    # Dated cache first (same overlay rule as nous/ and bare keys).
    try:
        rate = _cached_rate(f"opencode/{model}", ts, tokens_in)
    except Exception:  # noqa: BLE001 — autopricing must never break pricing
        rate = None
    if rate is not None:
        return _apply_deepseek_peak(model, ts, rate)
    if _is_free_name(model):
        return _FREE

    exact = None
    for key, entry in OPENCODE_PRICING.items():
        if key in model:
            exact = entry
            break
    if exact is None:
        return None
    pin, pout, pcache = exact[0], exact[1], exact[2]
    tiers = None
    pwrite = pin  # default: base input rate
    if len(exact) > 3:
        if isinstance(exact[3], list):
            tiers = exact[3]
            pwrite = exact[4] if len(exact) > 4 else pin
        else:
            pwrite = exact[3]
    if tiers:
        pin, pout, pcache, pwrite = _pick_override(pin, pout, pcache, pwrite, tiers, tokens_in)
    return _apply_deepseek_peak(model, ts, (pin, pout, pcache, pwrite))


def price_source_for(model: str, provider: str, ts: str | None = None,
                     tokens_in: int = 0) -> str:
    """Determine the source of a model's pricing: 'manual', 'fixed', 'autopriced', or 'unknown'.

    Resolution order mirrors _resolve_price:
    0. A matching manual override (price_overrides.json): "manual".
    1. Autopricing cache (opencode always; others when ts given; direct Anthropic and
       OpenAI through their own ``<provider>:<id>`` entries): "autopriced" if an
       entry exists, including an all-zero one (a free model the catalog lists at $0).
    2. Free-tier name (``:free`` / ``-free`` suffix): "fixed" ($0).
    3. DeepSeek direct table (provider deepseek, ``_resolve_deepseek_direct``): "fixed".
    4. Static table (OPENCODE_PRICING for opencode, else PRICING): "fixed" if found.
    5. "unknown" if no source matched.

    This function is backwards-compatible — existing callers of cost_for/price_for
    are unchanged. It exists solely to expose which table was consulted.
    """
    if override_for(model, provider, ts) is not None:
        return "manual"
    prov = str(provider).lower()
    if prov == "opencode":
        keys = (f"opencode/{model}",)
    elif prov == "nous":
        keys = (f"nous/{model}",)
    elif prov == "openrouter":
        keys = (model,)
    elif prov in _DIRECT_PROVIDERS:
        keys = _direct_keys(prov, model)
    else:
        keys = ()  # other direct providers: static table only
    if ts or prov == "opencode":
        for key in keys:
            try:
                if _cached_rate(key, ts, tokens_in) is not None:
                    return "autopriced"
            except Exception:  # noqa: BLE001
                pass
    if _is_free_name(model):
        return "fixed"
    if prov == "deepseek" and _resolve_deepseek_direct(model, ts) is not None:
        return "fixed"
    table = OPENCODE_PRICING if prov == "opencode" else PRICING
    return "fixed" if any(key in model for key in table) else "unknown"


def adapter_for(model: str, provider: str) -> str | None:
    """Pricing-source adapter (``llm-pricing`` / ``models-pricing`` / ``direct``) that
    priced a dated-cache model, or None (static table, unknown, or a cache entry
    written before sources were recorded). Companion to ``price_source_for``,
    whose 'fixed'/'autopriced'/'unknown' values stay unchanged."""
    prov = str(provider).lower()
    prefix = {"opencode": "opencode/", "nous": "nous/"}.get(prov)
    if prov not in ("opencode", "nous", "openrouter", *_DIRECT_PROVIDERS):
        return None
    try:
        from monitok import autopricing

        if prov in _DIRECT_PROVIDERS:
            for key in _direct_keys(prov, model):
                src = autopricing.source_for(key)
                if src:
                    return src
            return None
        key = f"{prefix}{model}" if prefix else model
        return autopricing.source_for(key) or (
            autopricing.source_for(model.split("/", 1)[1]) if "/" in model and not prefix else None)
    except Exception:  # noqa: BLE001
        return None


def rate_for(model: str, provider: str, ts: str | None = None,
              tokens_in: int = 0) -> tuple[float, float, float, float] | None:
    """Return ``(in, out, cache_read, cache_write)`` USD-per-1M-tokens for a model, or None.

    Walks the same resolution path ``_resolve_price`` uses (opencode
    → dated autopricing cache → static table + overrides), unlike
    ``price_for`` which only does a bare substring match against the
    static ``PRICING`` table and ignores the ``provider`` argument
    entirely. This is the correct path for surfacing per-model
    rates in _compute_models where the provider matters.

    *tokens_in* picks the prompt-size tier and must be ``prompt_size``
    (uncached input + cache read + cache write), the same sum the cost uses.
    """
    return _resolve_price(model, provider, ts, tokens_in)


#: Version of the price resolution code above (``_resolve_price`` and what it calls). Bump it when a
#: change of that code (not of a table: tables are part of ``price_fingerprint``) can change a price,
#: so every stored cost is re-priced at the next start.
PRICING_LOGIC_VERSION = 1


def _first_match(table: dict, model: str):
    """``[key, value]`` of the first substring key of *table* in *model* (FIRST match wins), or None."""
    for key, val in table.items():
        if key in model:
            return [key, val]
    return None


def price_fingerprint(model: str, provider: str) -> str:
    """Hash of everything that fixes the price of *(provider, model)* calls, manual overrides apart.

    It holds what ``_resolve_price`` can read for this pair: the dated cache histories of the keys it
    tries (``autopricing.lookup_item``, empty when autopricing is off), the static entries the model
    matches (PRICING with its PRICING_HISTORY, STATIC_OVERRIDES, OPENCODE_PRICING, the DeepSeek direct
    table and peak rules for providers that use them), the free-name rule and
    ``PRICING_LOGIC_VERSION``. Two equal fingerprints = the same cost for every call of the pair, so
    stored costs only need re-pricing when it changes (``store.reprice_changed``). Overrides are
    handled apart (``store.apply_overrides``).
    """
    from monitok import autopricing  # lazy: autopricing imports this module

    model = model or ""
    prov = str(provider).lower()
    if prov == "opencode":
        keys: tuple[str, ...] = (f"opencode/{model}",)
    elif prov == "nous":
        keys = (f"nous/{model}",)
    elif prov == "openrouter":
        keys = (model,)
    elif prov in _DIRECT_PROVIDERS:
        keys = _direct_keys(prov, model)
    else:
        keys = ()
    cached = []
    if autopricing.ENABLED:
        for key in keys:
            item = autopricing.lookup_item(key)
            cached.append(None if item is None else [[d.isoformat() for d in item[0]], item[1]])
    parts: dict = {
        "logic": PRICING_LOGIC_VERSION, "provider": prov, "autopricing": bool(autopricing.ENABLED),
        "cached": cached, "free": _is_free_name(model),
    }
    if prov == "opencode":
        parts["opencode"] = _first_match(OPENCODE_PRICING, model)
    else:
        static = _first_match(PRICING, model)
        parts["static"] = static
        parts["history"] = PRICING_HISTORY.get(static[0]) if static else None
        parts["tiers"] = _first_match(STATIC_OVERRIDES, model)
        if prov == "deepseek":
            parts["deepseek"] = _first_match(_DEEPSEEK_DIRECT, model)
    if prov in ("opencode", "deepseek"):
        parts["peak"] = [_DEEPSEEK_PEAK_WINDOWS, _DEEPSEEK_PEAK_FROM.isoformat(),
                         [p for p in _DEEPSEEK_PEAK_MODELS if p in model], _CHINA_HOLIDAYS]
    raw = json.dumps(parts, sort_keys=True, default=repr, separators=(",", ":"))
    return hashlib.sha1(raw.encode()).hexdigest()
