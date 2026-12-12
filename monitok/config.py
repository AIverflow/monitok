"""Monitok — configuration constants.

Single source of truth for all dashboard modules. Ported from
hermes-analytics config.py and adjusted to Monitok.
"""

import logging
import os
import re
import sys


def _config_path() -> str:
    """Settings file: MONITOK_CONFIG, else $XDG_CONFIG_HOME/monitok/monitok.env, else ~/.config/monitok/monitok.env."""
    explicit = os.environ.get("MONITOK_CONFIG")
    if explicit:
        return explicit
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base, "monitok", "monitok.env")


def _read_config_file(path: str) -> dict[str, str]:
    """``MONITOK_X=value`` lines (also LLM_PRICING_REPO_DIR / MODELS_PRICING_REPO_DIR).

    ``#`` starts a comment line, blank lines are skipped, no quotes and no ``$`` expansion.
    A ``#`` after a space or a tab also starts a comment at the end of a value; one glued to the
    value (``a#b``) stays part of it. A bad line is skipped with a warning on stderr; a missing
    file gives ``{}``.
    The values are not put in ``os.environ``, so the priority env > file > default stays true
    and child processes do not inherit the file.
    """
    try:
        with open(path, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return {}
    out: dict[str, str] = {}
    for n, raw in enumerate(lines, 1):
        line = re.split(r"[ \t]#", raw.strip(), 1)[0].strip()
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        key = key.strip()
        if not sep or not re.fullmatch(r"(MONITOK_[A-Z0-9_]+|LLM_PRICING_REPO_DIR|MODELS_PRICING_REPO_DIR)", key):
            print(f"monitok: {path}:{n}: ignored line (expected MONITOK_NAME=value)", file=sys.stderr)
            continue
        out[key] = value.strip()
    return out


CONFIG_FILE = _config_path()
_FILE_SETTINGS = _read_config_file(CONFIG_FILE)


def _setting(name: str, default: str | None = None) -> str | None:
    """One setting: environment variable, else the config file, else *default*."""
    if name in os.environ:
        return os.environ[name]
    return _FILE_SETTINGS.get(name, default)


def _int_setting(name: str, default: int) -> int:
    """One whole-number setting; a value that is not a number stops the start with a clear message
    naming where it came from, instead of a traceback out of the import."""
    raw = _setting(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw)
    except ValueError:
        where = name if name in os.environ else CONFIG_FILE
        print(f"monitok: {where}: {name} must be a whole number (got: {raw!r})", file=sys.stderr)
        raise SystemExit(1)


# Edition: "public" serves the core pages only; "full" also serves the legacy
# dashboards and the v4 mockups. Read once at import; set MONITOK_EDITION=full.
EDITION = _setting("MONITOK_EDITION", "public").strip().lower()

# Everything below is reachable in the "full" edition only (404 in public).
# One list on purpose: the page split lives here, not in scattered ifs.
FULL_ONLY_PATHS = frozenset({
    "/v4", "/v4/", "/v4/index.html", "/v4/shared.css",
    "/to-improve", "/to-improve.html",
})
FULL_ONLY_PREFIXES: tuple[str, ...] = ()
# v4 pages that stay public; any other /v4/v4-*.html is a full-only mockup.
PUBLIC_V4_PAGES = frozenset({
    "/v4/v4-scope.html", "/v4/v4-money.html", "/v4/v4-cache.html", "/v4/v4-health.html", "/v4/v4-pricing.html",
})


def path_allowed(path: str) -> bool:
    """False when *path* belongs to the full edition and this process runs public."""
    if EDITION == "full":
        return True
    if path in FULL_ONLY_PATHS or path.startswith(FULL_ONLY_PREFIXES):
        return False
    return not (path.startswith("/v4/v4-") and path not in PUBLIC_V4_PAGES)


# Environment
# Every setting is read here, from the environment or the config file (EDITION, TIMEZONE and
# DATE_FORMAT below are the others). Modules keep a global alias initialised from these constants (tests patch the alias).
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# Same default log dir as MONITOK_LOG_DIR in capture/install.sh.
LOG_DIR = _setting("MONITOK_LOG_DIR") or os.path.join(
    os.path.expanduser("~"), ".local", "share", "monitok", "logs")
PORT = _int_setting("MONITOK_PORT", 8487)  # hermes-analytics uses 8486
RESPONSE_CACHE_S = float(_setting("MONITOK_RESPONSE_CACHE_S") or 10)
DEBUG_JSON = _setting("MONITOK_DEBUG_JSON") == "1"
AUTOPRICING = _setting("MONITOK_AUTOPRICING", "1") != "0"
PRICING_SOURCE = _setting("MONITOK_PRICING_SOURCE", "direct")
# Pricing cache, price log and manual overrides live here (not next to the code).
DATA_DIR = _setting("MONITOK_DATA_DIR") or os.path.join(
    os.environ.get("XDG_DATA_HOME") or os.path.join(os.path.expanduser("~"), ".local", "share"), "monitok")
PRICING_FILE = _setting("MONITOK_PRICING_FILE") or os.path.join(DATA_DIR, "mitm_pricing.json")
PRICING_LOG_FILE = _setting("MONITOK_PRICING_LOG_FILE") or os.path.join(DATA_DIR, "pricing_refresh_log.jsonl")
# SQLite request index (rebuildable from the JSONL logs, which stay the source of truth).
DB_FILE = _setting("MONITOK_DB_FILE") or os.path.join(DATA_DIR, "monitok.db")
PARSE_WORKERS = int(_setting("MONITOK_PARSE_WORKERS") or 0) or min(os.cpu_count() or 1, 8)
# Sibling repos: local, offline pricing catalogs with their own collectors.
LLM_PRICING_REPO_DIR = _setting("LLM_PRICING_REPO_DIR") or os.path.join(
    os.path.dirname(PROJECT_ROOT), "llm-pricing")
MODELS_PRICING_REPO_DIR = _setting("MODELS_PRICING_REPO_DIR") or os.path.join(
    os.path.dirname(PROJECT_ROOT), "models-pricing")


def overrides_file() -> str:
    """Manual price overrides file; read at every call (tests change the env)."""
    return _setting("MONITOK_PRICE_OVERRIDES_FILE") or os.path.join(DATA_DIR, "price_overrides.json")


def log_retention() -> tuple[int, int | None]:
    """``(MONITOK_GZIP_AFTER_DAYS default 7, MONITOK_PURGE_AFTER_DAYS default None)``; bad values = default.
    Read at every call (tests change the env)."""
    def _int(key: str) -> int | None:
        try:
            return int(_setting(key) or "")
        except ValueError:
            return None
    g = _int("MONITOK_GZIP_AFTER_DAYS")
    return (7 if g is None else max(g, 0)), _int("MONITOK_PURGE_AFTER_DAYS")


def _valid_zone(name: str) -> str | None:
    """*name* when zoneinfo knows it, else None."""
    from zoneinfo import ZoneInfo
    try:
        ZoneInfo(name)
    except Exception:  # bad key, empty, path traversal, missing tzdata...
        return None
    return name


def _local_zone() -> str:
    """Machine IANA zone: TZ env, /etc/localtime symlink target, /etc/timezone, else UTC."""
    cands = [os.environ.get("TZ", "").strip().lstrip(":")]
    try:
        target = os.path.realpath("/etc/localtime")
        if "zoneinfo/" in target:
            cands.append(target.split("zoneinfo/", 1)[1])
    except OSError:
        pass
    try:
        with open("/etc/timezone", encoding="utf-8") as fh:
            cands.append(fh.read().strip())
    except OSError:
        pass
    return next((z for z in map(_valid_zone, cands) if z), "UTC")


# Display + bucketing zone (IANA). Read once at import; set MONITOK_TIMEZONE to override.
TIMEZONE = _valid_zone(_setting("MONITOK_TIMEZONE", "").strip()) or _local_zone()

# Date display in the v4 pages (not a UI choice, like the timezone): eu 17/11/2026 16:34, us 11/17/2026 4:34 PM, iso 2026-11-17 16:34.
# Read once at import; set MONITOK_DATE_FORMAT to override. Unset or unknown: guessed from the machine locale (LC_ALL, LC_TIME, LANG).
DATE_FORMATS = ("eu", "us", "iso")
# Month-first locales (language_TERRITORY): glibc's d_fmt is %m/%d for en_US, fil_PH and tl_PH; en_PH and es_US follow the US convention.
_US_LOCALES = frozenset({"en_US", "en_PH", "es_US", "fil_PH", "tl_PH"})


def _locale_date_format() -> str:
    """Date format of the machine locale: us for month-first locales, iso for C/POSIX/unset, else eu."""
    name = next((v.strip() for v in (os.environ.get(k, "") for k in ("LC_ALL", "LC_TIME", "LANG")) if v.strip()), "")
    base = name.split(".", 1)[0].split("@", 1)[0]
    if base in ("", "C", "POSIX"):
        return "iso"
    return "us" if base in _US_LOCALES else "eu"


def _date_format(raw: str) -> str:
    value = raw.strip().lower()
    if not value:
        return _locale_date_format()
    if value not in DATE_FORMATS:
        guess = _locale_date_format()
        logging.getLogger(__name__).warning("MONITOK_DATE_FORMAT=%r is not one of %s; using %s (from the machine locale)", raw, ", ".join(DATE_FORMATS), guess)
        return guess
    return value


DATE_FORMAT = _date_format(_setting("MONITOK_DATE_FORMAT", ""))
REFRESH_SECONDS = 30

# Period buckets, in display order. Each name is resolved to a
# (window, granularity) by aggregator.PERIOD_BUCKETS.
PERIODS = ["month", "week", "day", "h3", "h1"]

# Rate-gap monitor (our rate vs the cost OpenRouter reported): rolling window in
# days, alert threshold in percent, minimum calls before a row can alert.
PRICE_GAP_DAYS = 30
PRICE_GAP_ALERT_PCT = 10
PRICE_GAP_MIN_CALLS = 30

# Two reads belong to the same reset period when their reset times differ by at most
# this many seconds (a recomputed reset time can move a little; a real reset moves it
# much further). Mirrored by LIMIT_RESET_JITTER_S in web/v4/charts/limits.js.
LIMITS_RESET_JITTER_S = 60

# Cache breaks (aggregator.cache_breaks): a call whose cache share of the prompt is below this is listed.
CACHE_BREAK_SHARE = 0.8
# Read 0 and at most this many request messages = a new conversation (class "new"), else a full miss.
CACHE_BREAK_NEW_MSGS = 2
# Rows kept in periods[p].cache_breaks (the most recent); "total" stays exact.
CACHE_BREAK_MAX_ROWS = 2000
# Rows kept in periods[p].cache_hits (the most recent); "total" stays exact.
CACHE_HIT_MAX_ROWS = 20000
# Prompt cache lifetime in seconds (default write / 1 h write): a longer gap since the session's previous call = probable expiry.
CACHE_TTL_S = 300
CACHE_TTL_1H_S = 3600

# Subscription-limit format monitor (alerts only). A (provider, window) read in the
# last RECENT days but not in the last SILENT hours, while that provider still had
# chat calls, alerts; so does any limit-looking name the capture could not read in
# the newest SKIPPED_FILES skipped-<day>.json files.
LIMITS_ALERT_RECENT_DAYS = 7
LIMITS_ALERT_SILENT_HOURS = 24
LIMITS_ALERT_SKIPPED_FILES = 2
# Exact names that never alert (the capture still counts them).
LIMITS_ALERT_IGNORED = frozenset({
    "anthropic-ratelimit-unified-fallback",
    "anthropic-ratelimit-unified-grace-status",
    "anthropic-ratelimit-unified-grace-5h-utilization",
    "anthropic-ratelimit-unified-7d-surpassed-threshold",
    "anthropic-ratelimit-unified-upgrade-paths",
    "x-codex-secondary-reset-at",
    "x-codex-secondary-used-percent",
})

# Granularity selector: per-period bucket options shown in the frontend
# <select>. Keys are the ?granularity= API values (bucket widths); the int
# is the natural bucket count for the period window (docs only — the
# aggregator builds that many buckets, presenter caps at MAX_POINTS).
GRANULARITY_OPTIONS: dict[str, dict[str, int]] = {
    "month": {"6h": 120, "4h": 180, "2h": 360},
    "week": {"1h": 168, "15m": 672, "5m": 2016},
    "day": {"1h": 24, "15m": 96, "10m": 144, "5m": 288, "2m": 720},
    "h3": {"5m": 36, "2m": 90, "1m": 180, "30s": 360},
    "h1": {"1m": 60, "30s": 120, "15s": 240, "5s": 720},
}

# Defaults for the granularity of each period, so direct API calls without
# ?granularity= match the GUI.
DEFAULT_GRANULARITY: dict[str, str] = {
    "month": "4h",
    "week": "15m",
    "day": "15m",
    "h3": "2m",
    "h1": "1m",
}

# Max datapoints per chart type (resampled by presenter)
MAX_POINTS = {
    "model_stacked": 200,  # stacked bar — Usage by Model
    "secondary": 100,      # 2x2 grid charts
    "sparklines": 12,      # KPI card sparklines
    "cli_timechart": 80,   # CLI time-based line chart
}

# Provider -> 2-letter prefix used to disambiguate model names
# served by multiple providers (e.g. "DE-deepseek-v4-flash").
PROVIDER_PREFIX = {
    "DeepSeek": "DE",
    "OpenRouter": "OR",
    "Anthropic": "AN",
    "OpenAI": "OA",
    "Google": "GG",
    "Mistral": "MS",
    "Groq": "GQ",
    "xAI": "XI",
    "Together": "TG",
    "Perplexity": "PX",
    "Cohere": "CO",
    "Nous": "NO",
}

# Model colors (CSS hex). Resolution order (backend `_model_color` and
# frontend `modelColor` mirror this exactly):
#   1. provider×model prefixed key ("DE-deepseek-v4-flash") — same model via
#      different providers (DeepSeek vs OpenRouter vs OpenAI vs Nous) gets a
#      distinct color instead of sharing the bare-name entry;
#   2. exact bare model name ("deepseek-chat") — single-provider models;
#   3. COLOR_PALETTE slot via a deterministic hash of the PREFIXED name
#      (see color_index), so unlisted provider×model pairs spread across the
#      palette instead of collapsing onto one provider-wide color;
#   4. DEFAULT_COLOR.
# There is deliberately NO "<provider>/*" wildcard: it made every unlisted
# model of a provider the same color (all OpenRouter models went orange).
MODEL_COLORS = {
    # deepseek family — one entry per provider so every variant is distinct
    "DE-deepseek-v4-flash": "#f73bf7",
    "OR-deepseek-v4-flash": "#f0883e",
    "OA-deepseek-v4-flash": "#d2a8ff",
    "NO-deepseek/deepseek-v4-flash-0731": "#007c00",
    "NO-deepseek-v4-flash-0731": "#a98467",
    "OA-deepseek-v4-flash-0731": "#ff7b72",
    "DE-deepseek-v4-pro": "#58a6ff",
    "OR-deepseek-v4-pro": "#a371f7",
    "DE-deepseek-chat": "#a98467",
    # curated single-provider models
    "OR-qwen/qwen3.7-flash": "#c3e03c",
    "OA-text-embedding-3-small": "#a371f7",
    "OR-stepfun/step-3.7-flash": "#d2a8ff",
    "NO-stepfun/step-3.7-flash:free": "#d2a8ff",
    "OR-nvidia/nemotron-3-ultra-550b-a55b:free": "#ff7b72",
    "OR-nvidia/nemotron-3-super-120b-a12b:free": "#f778ba",
    "OR-nemotron-3-ultra-550b-a55b:free": "#ff7b72",
    "OR-nemotron-3-super-120b-a12b:free": "#f778ba",
    "DE-tencent/hy3:free": "#ffd33d",
    "OR-tencent/hy3:free": "#e3b341",
    "NO-tencent/hy3:free": "#ffa657",
    # models often charted side by side: pinned so a hash collision can never give them the same or a similar colour
    "AN-claude-opus-5-5": "#e3b341",
    "AN-claude-sonnet-5-5": "#f0883e",
    "AN-claude-haiku-5-5": "#3fb950",
    "AN-claude-fable-5-2": "#f778ba",
    "OA-gpt-6-luna": "#39c5cf",
    "OA-gpt-6.1-sol": "#1f6feb",
    "OA-gpt-6.1-terra": "#c0392b",
    "OA-codex-auto-review": "#a371f7",
    # bare fallbacks for models that only appear under one provider
    "deepseek-chat": "#a98467",
    "qwen/qwen3.7-flash": "#c3e03c",
    "text-embedding-3-small": "#a371f7",
}

# Fallback palette for models/providers without an explicit color — a
# deterministic hash of the name picks a slot, so every model gets a
# distinct color while staying stable across reloads.
# 20 colours. The first 10 are clearly different hues (blue, orange, green, purple, red,
# yellow, cyan, pink, brown, lime); the next 10 (teal, magenta, sky, coral, olive,
# periwinkle, tan, rose, mint, dark gold) are the closest we found that still read apart
# on a dark background; some are neighbours of an earlier hue (sky/blue, coral/orange).
# v4 pages hand them out per page by rank, so no two models on one page share a colour
# up to 20 models; the hash above only serves legacy pages, the CLI and the backend.
COLOR_PALETTE = [
    "#58a6ff", "#f0883e", "#3fb950", "#a371f7", "#ff7b72",
    "#e3b341", "#39c5cf", "#f778ba", "#a98467", "#c3e03c",
    "#20c997", "#d63384", "#9ecbff", "#ff9e64", "#8a9a5b",
    "#6e7fd6", "#e0c097", "#c9365e", "#a5f3c4", "#b08800",
]

# Provider colors — used for provider pills, provider donuts and the
# provider table. Unknown providers fall back to COLOR_PALETTE.
PROVIDER_COLORS = {
    "DeepSeek": "#58a6ff",
    "OpenRouter": "#f0883e",
    "Nous": "#56d4dd",
    "OpenAI": "#7ee787",
    "Anthropic": "#f778ba",
    "Google": "#a371f7",
    "Mistral": "#ffa657",
    "Groq": "#39c5cf",
    "xAI": "#db61a2",
    "Together": "#e3b341",
    "Perplexity": "#ffd33d",
    "Cohere": "#d2a8ff",
}

# Optional fixed app colors (name -> hex). Unlisted apps take
# COLOR_PALETTE[color_index(name)], so an app keeps its colour in every period.
APP_COLORS: dict[str, str] = {}

DEFAULT_COLOR = "#8b949e"


def color_index(name: str, palette_len: int | None = None) -> int:
    """Deterministic 32-bit hash of *name* mapped into COLOR_PALETTE.

    Mirrors the JS implementation (``nameHash`` in v4/app.js,
    ``(h * 31 + charCode) | 0``) so the backend and frontend resolve
    the same color for the same name.
    """
    h = 0
    for ch in str(name):
        h = (h * 31 + ord(ch)) & 0xFFFFFFFF
    return h % (palette_len or len(COLOR_PALETTE))
