"""Incremental parser for MITM LLM-traffic JSONL logs.

Reads the daily JSONL files written by the ``monitok_capture.py`` mitmproxy addon
(``<LOG_DIR>/<YYYY-MM-DD>.jsonl``)
and normalizes each usable line into the unified usage-record schema shared
by the whole dashboard pipeline::

    {
        "ts": "2026-08-04T16:26:03",       # ISO UTC (seconds, no offset)
        "model": "deepseek-v4-flash",       # capture "model", else "resp_model"
        "provider": "DeepSeek",             # capture "provider", capitalized
        "source": "mitm",                   # constant
        "tokens_in": 10,                    # uncached input (capture "prompt_tokens" minus cache for non-Anthropic)
        "tokens_out": 20,                   # capture "completion_tokens"
        "tokens_cache_hit": 0,              # not in capture yet
        "tokens_reasoning": 0,              # capture "reasoning_tokens"
        "reasoning_reported": False,        # True when capture carried the field (0 included)
        "tokens_cache_read": 0,             # capture "cache_read_input_tokens"
        "tokens_cache_write": 0,            # capture "cache_creation_input_tokens"
        "key_fp": None,                     # capture "key_fp" auth fingerprint
        "cost": 0.00007,                    # capture "total_cost_usd"
        "call_hash": "a1b2c3d4",            # SHA256(ts+model+prompt_preview[:50])[:8], unique per call
        "session_id": "...",                # client session id (capture "session_id"); key absent when unknown
        "session_src": "claude-code",       # where it came from; also: cache_write_5m/1h, reasoning,
                                            # reasoning_level, stop_reason, stop_class, error_type (all optional)
        "limits": [{...}],                  # subscription windows; key absent without a valid one
    }

Pattern follows ``analytics/parser_hermes.py``: open the file, ``seek`` to the
byte cursor, iterate lines, and return ``(records, new_cursor)`` so callers can
poll the same file incrementally. A missing file yields ``([], cursor)`` so the
server can poll before the day's first log line is written.
"""

import hashlib
import gzip
import json
import logging
import math
import multiprocessing
import os
import re
import threading
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timezone

from . import config
from .pricing import (
    cost_breakdown as _breakdown, manual_rate as _manual_rate, overrides_snapshot as _snapshot,
    split_total as _split_total,
)

#: Reported to autopricing on every parsed record; unknown OpenRouter-style
#: ids trigger a throttled fresh-price fetch. No-op when MONITOK_AUTOPRICING=0.
try:
    from .autopricing import note_model as _note_model
except ImportError:  # pragma: no cover — autopricing is optional at import
    def _note_model(model: str) -> bool:  # type: ignore[misc]
        return False

logger = logging.getLogger(__name__)

#: Price label per call ``actual`` is a validated OpenRouter request
#: charge; ``estimated`` = tokens x a known rate; ``unpriced`` = no rate -> $0.
PRICE_ACTUAL, PRICE_ESTIMATED, PRICE_UNPRICED = "actual", "estimated", "unpriced"

#: Canonical display names for known capture providers; anything else falls
#: back to title case (``anthropic`` -> ``Anthropic``).
PROVIDER_CANON = {
    "deepseek": "DeepSeek",
    "openrouter": "OpenRouter",
    "nous": "Nous",
    "openai": "OpenAI",
    "qwen": "Qwen",
    "zai": "Z.ai",
    "gmi": "GMI",
    "minimax": "MiniMax",
    "nvidia": "NVIDIA",
}

#: Version of the record format. Bump it whenever a change here alters the records built from the same
#: lines (a field, a rule, a cost formula): the SQLite index (``store.py``) then rebuilds itself at boot.
PARSER_VERSION = 3

#: Capture fields ``_to_record`` reads. Every other field of a line is a raw fact the record does not
#: carry (host, path, peer, method, ...): ``parse(..., extras=[])`` hands those back per record, plus the
#: legacy embedded charge under ``EMBEDDED_COST_KEY`` when the line has one (``embedded_cost_of``).
EMBEDDED_COST_KEY = "total_cost_usd"

#: Optional capture facts the record keeps as they are (absent in the line = absent in the record);
#: ``reasoning_level`` and ``stop_class`` are derived from ``reasoning`` / ``stop_reason`` at read time.
RAW_FACTS = ("session_id", "session_src", "cache_write_5m", "cache_write_1h", "reasoning",
             "stop_reason", "error_type")
_STR_FACTS = ("session_id", "session_src", "reasoning", "stop_reason", "error_type")
_INT_FACTS = ("cache_write_5m", "cache_write_1h")

#: ``stop_class`` of a raw stop/finish reason: Anthropic, OpenAI (chat and Responses), DeepSeek,
#: OpenRouter (normalised finish reasons). Anything else is ``other``.
STOP_CLASSES = {
    "end_turn": "end", "stop_sequence": "end", "stop": "end", "completed": "end", "eos": "end",
    "max_tokens": "cut", "length": "cut", "model_context_window_exceeded": "cut",
    "max_output_tokens": "cut", "max_completion_tokens": "cut", "insufficient_system_resource": "cut",
    "tool_use": "tool", "tool_calls": "tool", "function_call": "tool", "tool_call": "tool",
    "refusal": "refusal", "content_filter": "refusal", "safety": "refusal", "blocked": "refusal",
}

#: ``reasoning_level`` of a raw effort word (see ``reasoning_level``).
_LEVELS = {
    "none": "none", "off": "none", "disabled": "none", "false": "none",
    "minimal": "low", "low": "low", "medium": "medium", "high": "high",
    "xhigh": "max", "max": "max",
}


def stop_class(raw) -> str | None:
    """``end|cut|tool|refusal|other`` of a raw stop reason, None when there is none."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    return STOP_CLASSES.get(raw.strip().lower(), "other")


def reasoning_level(raw) -> str | None:
    """``none|low|medium|high|max|budget:<n>|other`` of the raw requested level, None when there is none."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip().lower()
    if text in _LEVELS:
        return _LEVELS[text]
    if text.startswith("budget:") and text[7:].isdigit() and int(text[7:]) > 0:
        return "budget:" + str(int(text[7:]))
    return "other"
_READ_FIELDS = frozenset((
    "ts", "provider", "model", "resp_model", "prompt_preview", "status", "app", "source",
    "prompt_tokens", "completion_tokens", "cached_tokens", "reasoning_tokens",
    "cache_read_input_tokens", "cache_creation_input_tokens", "key_fp",
    "reported_cost_usd", "reported_cost_source", "total_cost_usd", "latency_s", "request_msgs", "limits",
    *RAW_FACTS,
))

#: Exact text of a capture line whose model is null (see parse()).
_NULL_MODEL = '"model": null'

#: Exact text of a ``resp_model`` string value: a line that carries one still
#: names a model (relayed call whose request had none), so it must be decoded.
_RESP_MODEL = '"resp_model": "'

#: Capture fields that must be present and non-null for a line to become a
#: record. Tokens / cost / preview are optional and default to 0 / 0.0 / "".
_REQUIRED_FIELDS = ("ts", "model", "provider")


#: Sanity bound for cache_read_input_tokens on non-Anthropic rows (see parse()).
_CACHE_READ_MAX_FACTOR = 2
_CACHE_READ_SLACK = 1000


#: Shape of the capture ``limits`` field (docs/capture-reference.md, "Subscription limits").
_LIMIT_WINDOW_RE = re.compile(r"[0-9]+[hdm](?:_[0-9a-z_]+)?")
_LIMIT_STATUS_RE = re.compile(r"[A-Za-z0-9_-]{1,32}")
_LIMIT_MAX_PCT = 1000
_LIMIT_INT_FIELDS = {"resets_at": (1_600_000_000, 4_102_444_800), "window_min": (1, 10_000_000)}
_LIMIT_MAX_WINDOW_LEN = 64


def _valid_limits(raw) -> list[dict]:
    """The valid windows of a capture ``limits`` field, ``[]`` when there is none.

    A window needs a known-shaped name (one entry per name) and a percent used in
    0-1000; an invalid optional field is left out, as is any unknown field.
    """
    if not isinstance(raw, list):
        return []
    out: dict[str, dict] = {}
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        name, used = entry.get("window"), entry.get("used_pct")
        if not (isinstance(name, str) and len(name) <= _LIMIT_MAX_WINDOW_LEN
                and _LIMIT_WINDOW_RE.fullmatch(name)) or name in out:
            continue
        # (the range test also rejects NaN and infinity)
        if type(used) not in (int, float) or not 0 <= used <= _LIMIT_MAX_PCT:
            continue
        window = {"window": name, "used_pct": used}
        for key, (low, high) in _LIMIT_INT_FIELDS.items():
            value = entry.get(key)
            if type(value) is int and low <= value <= high:
                window[key] = value
        status = entry.get("status")
        if isinstance(status, str) and _LIMIT_STATUS_RE.fullmatch(status):
            window["status"] = status
        out[name] = window
    return list(out.values())


def _canonical_provider(provider: str) -> str:
    """Map a capture provider string to its display name (``deepseek`` -> ``DeepSeek``)."""
    if provider in PROVIDER_CANON:
        return PROVIDER_CANON[provider]
    return provider.title()


def _as_int(value, default: int = 0) -> int:
    """Coerce a value to int; junk or None degrades to *default*."""
    if type(value) is int:  # the common case: skip the try/int() round trip
        return value
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_float(value, default: float = 0.0) -> float:
    """Coerce a value to float; junk or None degrades to *default*."""
    if type(value) is float:
        return value
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _call_hash(ts: str, model: str, preview: str) -> str:
    """Synthetic stable id: ``SHA256(ts + model + prompt_preview[:50])[:8]``."""
    digest = hashlib.sha256(f"{ts}{model}{preview[:50]}".encode("utf-8"))
    return digest.hexdigest()[:8]


def _normalize_ts(ts_raw) -> str | None:
    """Normalize a capture timestamp to ``YYYY-MM-DDTHH:MM:SS`` UTC.

    Returns None when the value cannot be parsed as a timestamp.
    """
    try:
        dt = datetime.fromisoformat(str(ts_raw))
    except ValueError:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc)  # a naive value is already taken as UTC
    return dt.replace(tzinfo=None).isoformat(timespec="seconds")


def _round_parts(parts: dict) -> dict:
    """Cost parts rounded for storage (8 decimals: finer than the 6 of ``cost``)."""
    return {k: round(v, 8) for k, v in parts.items()}


def _model_from(raw: dict) -> str | None:
    """The model a capture line names: ``model``, else ``resp_model``.

    A relayed call can carry no model in the request (the client only sent a
    path or a session ping) while the response names the one that answered;
    that is still a real call, priced under the model the response reports.
    The requested model wins whenever it exists. None = the line names none.
    """
    model = raw.get("model")
    if model is None or model == "":
        model = raw.get("resp_model")
        if model is None or model == "":
            return None
    return str(model)


def _to_record(raw: dict) -> dict | None:
    """Convert one capture line dict into a unified record, or None to skip.

    Skips (with a warning) lines that cannot anchor a record: missing or
    unparseable ``ts``, or missing ``provider``. Lines that name no model at
    all — not even in the response (e.g. ``GET /api/v1/models`` probes) — are
    non-usage noise and are skipped silently by the caller.
    """
    for field in ("ts", "provider"):
        value = raw.get(field)
        if value is None or value == "":
            return None
    ts = _normalize_ts(raw["ts"])
    if ts is None:
        return None

    model = _model_from(raw)
    if model is None:
        return None

    preview = raw.get("prompt_preview") or ""
    # status is optional in the capture line (absent only on malformed rows
    # we already dropped). Coerce to int; junk/None degrades to 0.
    status = _as_int(raw.get("status"))
    provider_raw = str(raw["provider"])
    provider = _canonical_provider(provider_raw)
    tokens_in = _as_int(raw.get("prompt_tokens"))
    tokens_out = _as_int(raw.get("completion_tokens"))
    tokens_cache_hit = _as_int(raw.get("cached_tokens"))
    # Additive capture-metrics chain (01 reasoning, 02 cache split, 03 key
    # fingerprint): new JSONL keys default safely on old lines — 0 for token
    # counts, None for the fingerprint. Cost still resolves from
    # tokens_cache_hit only, so old lines never gain phantom costs.
    tokens_reasoning = _as_int(raw.get("reasoning_tokens"))
    # null/absent = the usage did not report the field (Anthropic never does); a
    # real 0 is a report. Both give tokens_reasoning 0, so the flag tells them apart.
    reasoning_reported = raw.get("reasoning_tokens") is not None
    tokens_cache_read = _as_int(raw.get("cache_read_input_tokens"))
    tokens_cache_write = _as_int(raw.get("cache_creation_input_tokens"))
    # The addon's legacy single-field roll-up (`cached_tokens`) FALLS BACK to
    # cache_read_input_tokens for Anthropic shapes, so one row can carry the same
    # cache-hit count in both fields. Left alone it makes every consumer that adds
    # the two (cache %, cached-read column, cost) double count, and one that picks
    # either field (the old `read or hit`) undercount a mixed-provider aggregate:
    # collapse the duplicate into the split field, which the denominator already
    # uses, and let `read + hit` be the single way to count cache hits.
    # Capture bug (OpenCode, 2026-10):
    # some non-Anthropic streams carry a cache_read_input_tokens of 50-275 M on a
    # 65-120 k prompt, while cached_tokens on the same row is sane. For
    # OpenAI-style providers prompt_tokens already includes the cached part, so a
    # cache read far above it is garbage: drop it and keep cached_tokens.
    # Anthropic is exempt (its prompt_tokens EXCLUDES cache reads).
    if (provider_raw.lower() != "anthropic"
            and tokens_cache_read > _CACHE_READ_MAX_FACTOR * tokens_in + _CACHE_READ_SLACK):
        tokens_cache_read = 0
    if tokens_cache_read and tokens_cache_hit == tokens_cache_read:
        tokens_cache_hit = 0
    # One meaning of ``tokens_in`` for every provider: the UNCACHED input. Anthropic
    # already reports it that way. OpenAI-style providers (OpenAI, DeepSeek,
    # OpenRouter, Nous, OpenCode) put the cached part INSIDE prompt_tokens, so take
    # it out: in + cache read + cache write is then the whole prompt everywhere. A
    # cache count above the prompt (capture garbage) is cut down to the prompt.
    if provider_raw.lower() != "anthropic":
        over = tokens_cache_hit + tokens_cache_read - tokens_in
        if over > 0:
            cut = min(tokens_cache_hit, over)
            tokens_cache_hit -= cut
            tokens_cache_read -= over - cut
        tokens_in -= tokens_cache_hit + tokens_cache_read
        # Fold the legacy roll-up into the split field: every "whole prompt" sum
        # (in + read + write) then needs one cache term only.
        tokens_cache_read += tokens_cache_hit
        tokens_cache_hit = 0
    _kf = raw.get("key_fp")
    key_fp = str(_kf) if _kf else None
    # Report the model to autopricing FIRST: unknown OpenRouter-style ids
    # (with "/") trigger a throttled fresh-price fetch, so the cost computed
    # below (dated cache lookup) already sees the new rate in this same pass.
    # No-op when MONITOK_AUTOPRICING=0 (tests).
    _note_model(str(model))

    # Only OpenRouter's explicitly sourced request charge is actual. Upstream
    # inference charges and other providers' usage.cost fields are not user
    # bills. Validate JSONL independently of capture-side validation.
    reported_cost = raw.get("reported_cost_usd")
    valid_reported_cost = (
        provider == "OpenRouter"
        and raw.get("reported_cost_source") == "openrouter.usage.cost"
        and isinstance(reported_cost, (int, float))
        and not isinstance(reported_cost, bool)
    )
    if valid_reported_cost:
        try:
            valid_reported_cost = math.isfinite(reported_cost) and reported_cost >= 0
        except OverflowError:
            valid_reported_cost = False

    # Prefer the verified charge when present, including zero. Otherwise keep
    # legacy embedded costs for old captures, then estimate from dated rates.
    # Cost parts (cost_in/out/cache_read/cache_write/unsplit) come from the ONE
    # formula in pricing.cost_breakdown; a real total (actual / legacy embedded) is
    # split pro rata to the parts estimated at catalog rates.
    parts, priced = _breakdown(model, provider_raw, tokens_in, tokens_out,
                               tokens_cache_hit + tokens_cache_read, tokens_cache_write, ts)
    embedded_cost = embedded_cost_of(raw)
    price_label = PRICE_ESTIMATED
    if valid_reported_cost:
        cost = reported_cost
        price_label = PRICE_ACTUAL
        parts = _split_total(cost, parts, priced)
    elif embedded_cost is None or _manual_rate(str(model), provider_raw, ts):
        # (a manual price override also beats a legacy embedded cost)
        cost = round(sum(parts.values()), 6)
        if not priced:
            price_label = PRICE_UNPRICED
    else:
        cost = embedded_cost
        parts = _split_total(cost, parts, priced)
    record = {
        "ts": ts,
        "model": str(model),
        "provider": provider,
        "source": str(raw.get("source") or "mitm"),
        "status": status,
        "app": str(raw.get("app") or "unknown"),
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
        "tokens_cache_hit": tokens_cache_hit,
        "tokens_reasoning": tokens_reasoning,
        "reasoning_reported": reasoning_reported,
        "tokens_cache_read": tokens_cache_read,
        "tokens_cache_write": tokens_cache_write,
        "key_fp": key_fp,
        "cost": cost,
        **_round_parts(parts),
        "price_label": price_label,
        "latency_s": _as_float(raw.get("latency_s")),
        "request_msgs": _as_int(raw.get("request_msgs")),
        "call_hash": _call_hash(ts, str(model), str(preview)),
    }
    for key in _STR_FACTS:
        value = raw.get(key)
        if isinstance(value, str) and value:
            record[key] = value
    for key in _INT_FACTS:
        value = raw.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            record[key] = value
    if "reasoning" in record:
        record["reasoning_level"] = reasoning_level(record["reasoning"])
    if "stop_reason" in record:
        record["stop_class"] = stop_class(record["stop_reason"])
    if "limits" in raw:
        limits = _valid_limits(raw["limits"])
        if limits:  # no key otherwise: records without limits keep their size
            record["limits"] = limits
    return record


def reprice(record: dict) -> bool:
    """Recompute ``cost``/``price_label`` and the cost parts of one in-memory record from the current
    rates (after an override or a price table change), as ``parse`` would now. A verified ``actual``
    charge keeps its cost and label; only its parts are split again at the current rates. A record with
    ``cost_embedded`` (the line's legacy embedded charge, ``total_cost_usd``, kept by the index) gets
    that cost back, split again too, unless a manual override applies. Returns True when the cost or
    the label changed (never for ``actual``)."""
    model, provider, ts = record.get("model") or "", record.get("provider") or "", record.get("ts")
    label = record.get("price_label")
    embedded = record.get("cost_embedded")
    parts, priced = _breakdown(
        model, provider,
        int(record.get("tokens_in") or 0), int(record.get("tokens_out") or 0),
        int(record.get("tokens_cache_hit") or 0) + int(record.get("tokens_cache_read") or 0),
        int(record.get("tokens_cache_write") or 0), ts)
    if label == PRICE_ACTUAL:
        cost = record.get("cost")
        parts = _split_total(cost, parts, priced)
    elif embedded is not None and not _manual_rate(model, provider, ts):
        cost, label = embedded, PRICE_ESTIMATED
        parts = _split_total(cost, parts, priced)
    else:
        cost = round(sum(parts.values()), 6)
        label = PRICE_ESTIMATED if priced else PRICE_UNPRICED
    record.update(_round_parts(parts))
    if cost == record.get("cost") and label == record.get("price_label"):
        return False
    record["cost"], record["price_label"] = cost, label
    return True


def embedded_cost_of(raw: dict) -> float | None:
    """The legacy embedded charge of a capture line (``total_cost_usd``, old capture versions), as
    ``_to_record`` reads it, or None when the line has none."""
    value = raw.get("total_cost_usd")
    return None if value is None or value == "" else _as_float(value)


def _extra_of(raw: dict) -> dict:
    """The fields of a capture line that the parser does not read (see ``_READ_FIELDS``)."""
    return {k: v for k, v in raw.items() if k not in _READ_FIELDS}


def parse(path: str, cursor: int = 0, extras: list | None = None) -> tuple[list[dict], int]:
    """Parse JSONL lines from byte offset *cursor*, returning new unified records.

    Args:
        path: Absolute or relative path to a ``<YYYY-MM-DD>.jsonl`` capture log
            (or its compressed ``.jsonl.gz``, read in memory; the cursor then counts
            uncompressed positions).
        cursor: Byte offset to resume from (0 = start of file). A new day's
            file always starts at cursor 0.
        extras: When a list is given, one dict per returned record is appended to it,
            in the same order: the line's fields the record does not carry (``_extra_of``), plus
            ``EMBEDDED_COST_KEY`` = ``embedded_cost_of`` when the line has an embedded charge.

    Returns:
        ``(records, new_cursor)`` — the unified records parsed since *cursor*
        and the byte offset just past the last complete line read (a ``.jsonl`` tail
        without ``\\n`` is left for the next call). Pass ``new_cursor``
        back on the next call to read only newly appended lines.

    Robustness:
        - Malformed lines (bad JSON, non-object) are skipped; one warning per
          file and pass gives their count and the first line number. Lines
          missing ``ts``/``provider`` or with an unparseable ``ts`` are skipped
          with a warning each. Leading NUL bytes (a disk filled with zeros after
          a crash) are dropped and the rest of the line is parsed; a NUL-only line
          is skipped silently. Lines naming no model, neither ``model`` nor
          ``resp_model`` (non-usage rows such as ``GET /models``), are skipped
          silently.
        - Missing optional fields (tokens, cost, preview) default to
          0 / 0.0 / "" — the record is still emitted.
        - A missing file returns ``([], cursor)`` so callers can poll before
          the first line is written.
    """
    records: list[dict] = []
    try:
        if path.endswith(".gz"):
            with gzip.open(path, "rt", errors="replace") as f:
                f.seek(cursor)
                lines = list(f)
                new_cursor = f.tell()
        else:
            # Several writers append to the same file: a last line without ``\n`` may be
            # half written, so it is neither read nor skipped; the cursor stays at its start.
            with open(path, "rb") as fb:
                fb.seek(cursor)
                data = fb.read()
            end = data.rfind(b"\n") + 1
            lines = data[:end].decode("utf-8", errors="replace").split("\n")
            new_cursor = cursor + end
        bad = 0
        first_bad = 0
        with _snapshot():
            for lineno, line in enumerate(lines, start=1):
                # Leading NUL bytes are what a machine stop leaves behind (the disk
                # filled with zeros mid-write); a full line may follow them. A line that
                # is only NULs is dropped silently.
                line = line.strip().lstrip("\x00").strip()
                if not line:
                    continue
                # Non-usage rows (``"model": null``: /models probes, session pings)
                # are about half of every log. The capture writes each line with
                # json.dumps, so this exact text can only be the top-level key (inside
                # a string value the quotes are escaped): drop them before decoding.
                # A line that also carries a response model is a real call (the
                # request named none), so it goes through the decoder.
                if _NULL_MODEL in line and _RESP_MODEL not in line:
                    continue
                try:
                    raw = json.loads(line)
                except json.JSONDecodeError:
                    bad, first_bad = bad + 1, first_bad or lineno
                    continue
                if not isinstance(raw, dict):
                    bad, first_bad = bad + 1, first_bad or lineno
                    continue
                # Non-usage rows (no model in the request or the response, e.g.
                # GET /models probes) are normal capture noise — skip quietly,
                # not as an error.
                if _model_from(raw) is None:
                    continue
                record = _to_record(raw)
                if record is None:
                    logger.warning(
                        "parser_mitm: skipping line %d in %s "
                        "(missing ts/provider or unparseable ts)",
                        lineno,
                        path,
                    )
                    continue
                records.append(record)
                if extras is not None:
                    extra = _extra_of(raw)
                    embedded = embedded_cost_of(raw)
                    if embedded is not None:
                        extra[EMBEDDED_COST_KEY] = embedded
                    extras.append(extra)
        if bad:
            # One warning per file and pass, not one per line.
            logger.warning(
                "parser_mitm: skipped %d malformed lines in %s (first: %d)", bad, path, first_bad
            )
    except FileNotFoundError:
        return [], cursor
    return records, new_cursor


#: Parallel seeding (``parse_many``): worker processes, ``MONITOK_PARSE_WORKERS`` (1 = serial;
#: default = CPU count, at most 8) and the total log size below which the pool is not worth
#: its start-up (a few MB of logs parse in well under a second).
PARSE_WORKERS = config.PARSE_WORKERS
PARALLEL_MIN_BYTES = 8 * 1024 * 1024


def _parse_in_worker(path: str, with_extras: bool = False) -> tuple[list[dict], int, set[str], list | None]:
    """Pool task: ``parse(path, 0)`` plus the models it saw.

    ``_note_model`` may fetch fresh prices (network, cache file): not something eight
    forked processes should do at once, so the worker only records the models and
    ``parse_many`` reports them once, from the parent.
    """
    global _note_model
    seen: set[str] = set()

    def _collect(model: str) -> bool:
        seen.add(model)
        return False

    _note_model = _collect  # this process only; the parent keeps the real function
    extras = [] if with_extras else None
    records, cursor = parse(path, 0, extras)
    return records, cursor, seen, extras


def parse_many(paths: list[str], with_extras: bool = False) -> list[tuple]:
    """``parse(path, 0)`` for each path: ``[(records, cursor), ...]`` in the order of *paths*.

    With *with_extras*, each item is ``(records, cursor, extras)`` (see ``parse``).

    Files are independent, so a big seed runs on a process pool (fork); the result is the
    same list, in the same order, as the serial loop (records are pickled back, ~0.5 s for
    200k records, against ~4 s of parsing). Falls back to a plain loop for one worker, for
    fewer than two files, below ``PARALLEL_MIN_BYTES`` of logs, or when other threads run.
    """
    sizes = {p: os.path.getsize(p) if os.path.exists(p) else 0 for p in paths}
    workers = min(PARSE_WORKERS, len(paths))
    if workers < 2 or sum(sizes.values()) < PARALLEL_MIN_BYTES or threading.active_count() > 1:
        # (forking a multi-threaded process can deadlock the child: only the boot thread seeds)
        if not with_extras:
            return [parse(p, 0) for p in paths]
        out = []
        for p in paths:
            extras: list = []
            records, cursor = parse(p, 0, extras)
            out.append((records, cursor, extras))
        return out
    with ProcessPoolExecutor(max_workers=workers, mp_context=multiprocessing.get_context("fork")) as pool:
        # biggest first so one large file does not start last; results are read back in path order
        futures = {p: pool.submit(_parse_in_worker, p, with_extras) for p in sorted(paths, key=lambda p: -sizes[p])}
        results = [futures[p].result() for p in paths]
    models: set[str] = set()
    for _, _, seen, _ in results:
        models |= seen
    refreshed = {m for m in sorted(models) if _note_model(m)}
    if refreshed:  # a new model triggered a price refresh: its records were priced before it
        for records, _, _, _ in results:
            for r in records:
                if r["model"] in refreshed:
                    reprice(r)
    if with_extras:
        return [(records, cursor, extras) for records, cursor, _, extras in results]
    return [(records, cursor) for records, cursor, _, _ in results]
