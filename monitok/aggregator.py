"""Incremental aggregation for Monitok usage records — bucket unified records into
per-period buckets and compute totals, model/provider breakdowns, KPI
sparklines and previous-period comparisons.

Adapted from hermes-analytics aggregator.py
for MITM unified records.

All computations are pure functions of ``(records, now)`` — no I/O — so the
aggregator is testable in isolation. It holds no record store: the server reads
each request's window from the SQLite index (``store.records_since``).
"""

from __future__ import annotations

import heapq
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Callable
from zoneinfo import ZoneInfo

from monitok.config import (
    CACHE_BREAK_MAX_ROWS,
    CACHE_HIT_MAX_ROWS,
    CACHE_BREAK_NEW_MSGS,
    CACHE_BREAK_SHARE,
    CACHE_TTL_1H_S,
    CACHE_TTL_S,
    COLOR_PALETTE,
    MODEL_COLORS,
    PERIODS,
    PROVIDER_PREFIX,
    TIMEZONE,
    color_index,
)
from monitok import autopricing
from monitok.pricing import (COST_PARTS, cost_breakdown, overrides_snapshot, price_source_for,
                             prompt_size, rate_for)

# Period windows and bucket granularities.
# month=day, week=hour, day=5min, h3=1min, h1=1min.
PERIOD_BUCKETS: dict[str, dict[str, Any]] = {
    "month": {"days": 30, "bucket": "day"},
    "week": {"days": 7, "bucket": "hour"},
    "day": {"hours": 24, "bucket": "5min"},
    "h3": {"hours": 3, "bucket": "1min"},
    "h1": {"hours": 1, "bucket": "1min"},
}

# KPI sparkline length per period
SPARKLINE_POINTS = 12



def _parse_ts(ts_iso: str) -> datetime:
    """Parse an ISO timestamp into a naive UTC datetime."""
    if len(ts_iso) == 19:  # "YYYY-MM-DDTHH:MM:SS": what the parser writes, already naive UTC
        return datetime.fromisoformat(ts_iso)
    return datetime.fromisoformat(ts_iso.replace("Z", "+00:00")).replace(tzinfo=None)


def _rec_dt(r: dict) -> datetime:
    """Parsed ts of a record, cached on the record under private key ``_dt``.

    The hot paths used to re-parse the same ISO string ~6x per record per
    request. Aggregators only read named fields (never ``**r``), so the key
    does not reach API JSON; tests assert that.
    """
    dt = r.get("_dt")
    if dt is None:
        dt = r["_dt"] = _parse_ts(r["ts"])
    return dt


def rate_gaps(records: list[dict], since: datetime, breakdown: Callable | None = None) -> list[dict]:
    """Per (provider, model): our token x rate cost vs the cost the provider reported.

    Only ``actual`` calls with ``ts >= since`` count; a reported cost of 0 is
    ignored. ``our_cost`` re-prices the same tokens with the current rate tables
    (the reported cost is not used). Cache numerator = ``tokens_cache_read +
    tokens_cache_hit``. A model with no rate gets ``our_cost`` / ``gap_pct`` None
    and ``unpriced`` True. Pure: reads *records*, writes nothing. *breakdown*: same
    signature and result as ``pricing.cost_breakdown`` (the server passes a memoised one).
    """
    breakdown = breakdown or cost_breakdown
    groups: dict[tuple[str, str], list] = {}
    for r in records:
        if r.get("price_label") != "actual" or not r.get("model"):
            continue
        real = float(r.get("cost") or 0.0)
        if real <= 0 or _rec_dt(r) < since:
            continue
        key = (r.get("provider") or "unknown", r["model"])
        g = groups.setdefault(key, [0, 0.0, 0.0, True])
        parts, priced = breakdown(
            r["model"], key[0], int(r.get("tokens_in") or 0), int(r.get("tokens_out") or 0),
            int(r.get("tokens_cache_read") or 0) + int(r.get("tokens_cache_hit") or 0),
            int(r.get("tokens_cache_write") or 0), r.get("ts"))
        g[0] += 1
        g[1] += real
        if priced:
            g[2] += sum(parts.values())
        else:
            g[3] = False
    rows = []
    for (provider, model), (calls, real, ours, priced) in groups.items():
        rows.append({
            "provider": provider, "model": model, "calls": calls,
            "real_cost": round(real, 6),
            "our_cost": round(ours, 6) if priced else None,
            "gap_pct": round((ours - real) / real * 100, 2) if priced else None,
            "unpriced": not priced,
        })
    rows.sort(key=lambda x: (-x["real_cost"], x["provider"], x["model"]))
    return rows


CACHE_BREAK_COLS = ("ts", "app", "provider", "model", "share", "written", "request_msgs", "extra_cost", "class",
                    "session_id", "gap_s", "gap_kind", "write_1h", "reasoning_level", "reasoning_changed",
                    "resent", "gap_src")


def cache_breaks(records: list[dict], since: datetime, end: datetime | None = None,
                 keep: Callable | None = None) -> dict:
    """The newest cache breaks of the window, ``CACHE_BREAK_MAX_ROWS`` per kind (``new``, partial/miss; rules: ``_cache_break_rows``)."""
    rows, total = _cache_break_rows(records, since, end, keep, CACHE_BREAK_MAX_ROWS)
    return {"cols": list(CACHE_BREAK_COLS), "rows": rows, "total": total}


def _cache_break_rows(records: list[dict], since: datetime, end: datetime | None,
                      keep: Callable | None, limit: int | None) -> tuple[list[list], int]:
    """Calls of ``[since, end)`` whose prompt came little from cache: ``{cols, rows, total}``.

    Share = (read + hit) / (in + read + write), prompt > 0, successful calls only; broken when it is
    under ``CACHE_BREAK_SHARE``. ``class``: ``new`` (read 0, at most ``CACHE_BREAK_NEW_MSGS``
    request messages), ``miss`` (read 0, longer conversation), ``partial`` (the rest). The gap to the
    previous call of the same ``session_id`` is read over ALL *records* of the window (broken or not,
    whatever *keep* says); ``gap_kind`` = ``expired`` (gap over the cache lifetime, 1 h when the write
    is a 1 h one) or ``changed`` (shorter gap); without session the previous call is the last record of the
    same (app, provider, model) and ``gap_src`` is ``proxy`` (``session`` otherwise, None without previous
    call). ``resent`` = in + write. ``reasoning_changed``
    = level differs from the session's previous call (None when unknown). ``extra_cost`` = write x write
    rate + in x input rate minus the same tokens at the cache-read rate (None without rate).
    *keep* (record -> bool) scopes the rows only. Rows are time ordered; with a *limit* the newest
    *limit* ``new`` rows and the newest *limit* partial/miss rows are kept (two caps, so a burst of
    first calls never pushes real breaks out), ``total`` is exact. Pure: reads *records*.
    """
    last: dict[tuple, tuple] = {}
    picked: list[tuple] = []
    for r in sorted((r for r in records if "ts" in r), key=_rec_dt):
        dt = _rec_dt(r)
        if dt < since or (end is not None and dt >= end):
            continue
        sid = r.get("session_id") or None
        key = ("s", sid) if sid else ("p", r.get("app") or "unknown", r.get("provider") or "unknown",
                                      r.get("model") or "unknown")
        prev = last.get(key)
        last[key] = (dt, r.get("reasoning_level"), "session" if sid else "proxy")
        try:
            if int(r.get("status")) >= 400:
                continue
        except (TypeError, ValueError):
            pass
        tin = int(r.get("tokens_in") or 0)
        read = int(r.get("tokens_cache_read") or 0)
        hit = int(r.get("tokens_cache_hit") or 0)
        write = int(r.get("tokens_cache_write") or 0)
        prompt = tin + read + write
        if prompt <= 0 or (read + hit) / prompt >= CACHE_BREAK_SHARE:
            continue
        if keep is not None and not keep(r):
            continue
        picked.append((r, dt, prev, tin, read, hit, write, prompt))
    rows = []
    total = len(picked)
    if limit is not None:
        # new and partial/miss are capped apart: a burst of first calls must not push real breaks out
        new = [p[4] == 0 and int(p[0].get("request_msgs") or 0) <= CACHE_BREAK_NEW_MSGS for p in picked]
        kept = {i for flag in (True, False) for i in [i for i, n in enumerate(new) if n is flag][-limit:]}
        picked = [p for i, p in enumerate(picked) if i in kept]
    for r, dt, prev, tin, read, hit, write, prompt in picked:
        cls = ("new" if int(r.get("request_msgs") or 0) <= CACHE_BREAK_NEW_MSGS else "miss") if read == 0 else "partial"
        w1h = int(r.get("cache_write_1h") or 0)
        gap = kind = changed = src = None
        if prev is not None:
            gap = round((dt - prev[0]).total_seconds(), 1)
            ttl = CACHE_TTL_1H_S if w1h > 0 else CACHE_TTL_S
            kind = "expired" if gap > ttl else "changed"
            src = prev[2]
            lvl = r.get("reasoning_level")
            changed = (lvl != prev[1]) if (lvl and prev[1]) else None
        provider, model = r.get("provider") or "unknown", r.get("model") or "unknown"
        rate = rate_for(model, provider, r.get("ts"), prompt)
        extra = None
        if rate is not None:
            extra = round(((write * rate[3] + tin * rate[0]) - (write + tin) * rate[2]) / 1e6, 6)
        rows.append([r["ts"], r.get("app") or "unknown", provider, model, round((read + hit) / prompt, 4), write,
                     int(r.get("request_msgs") or 0), extra, cls, r.get("session_id") or None, gap, kind,
                     w1h if "cache_write_1h" in r else None, r.get("reasoning_level"), changed,
                     tin + write, src])
    return rows, total


CACHE_HIT_COLS = ("ts", "app", "provider", "model", "share", "resent", "nth")


def cache_hits(records: list[dict], since: datetime, end: datetime | None = None,
               keep: Callable | None = None) -> dict:
    """Well-cached calls of ``[since, end)``: ``{cols, rows, total}``.

    A hit is a successful call with prompt (in + read + write) > 0 whose cache share
    (read + hit) / prompt is at least ``CACHE_BREAK_SHARE``. ``resent`` = in + write. ``nth`` = rank
    (1, 2, ...) of the hit among the hits of its (provider, model) in time order, counted over all
    hits passing *keep*, before the cap. The newest ``CACHE_HIT_MAX_ROWS`` rows are kept, ``total``
    is exact. Pure: reads *records*.
    """
    rows: list[list] = []
    nth: dict[tuple, int] = {}
    for r in sorted((r for r in records if "ts" in r), key=_rec_dt):
        dt = _rec_dt(r)
        if dt < since or (end is not None and dt >= end):
            continue
        try:
            if int(r.get("status")) >= 400:
                continue
        except (TypeError, ValueError):
            pass
        tin = int(r.get("tokens_in") or 0)
        read = int(r.get("tokens_cache_read") or 0)
        hit = int(r.get("tokens_cache_hit") or 0)
        write = int(r.get("tokens_cache_write") or 0)
        prompt = tin + read + write
        if prompt <= 0 or (read + hit) / prompt < CACHE_BREAK_SHARE:
            continue
        if keep is not None and not keep(r):
            continue
        provider, model = r.get("provider") or "unknown", r.get("model") or "unknown"
        n = nth[(provider, model)] = nth.get((provider, model), 0) + 1
        rows.append([r["ts"], r.get("app") or "unknown", provider, model,
                     round((read + hit) / prompt, 4), tin + write, n])
    return {"cols": list(CACHE_HIT_COLS), "rows": rows[-CACHE_HIT_MAX_ROWS:], "total": len(rows)}


CACHE_BREAK_MODEL_COLS = ("provider", "model", "cause", "breaks", "resent", "extra")


def cache_break_models(records: list[dict], since: datetime, end: datetime | None = None,
                       keep: Callable | None = None) -> dict:
    """Partial and miss breaks of ``[since, end)`` (no row cap, ``new`` left out) summed per
    (provider, model, cause): ``{cols, rows}``.

    Same break rule as ``cache_breaks``. ``cause`` = its ``gap_kind`` (``expired``, ``changed``),
    ``first`` when there is no previous call. ``resent`` = in + write, ``extra`` = extra cost
    (a missing rate counts as 0). Rows sorted by provider, model, cause. Pure.
    """
    ix = {c: i for i, c in enumerate(CACHE_BREAK_COLS)}
    rows, _total = _cache_break_rows(records, since, end, keep, None)
    groups: dict[tuple, list] = {}
    for row in rows:
        if row[ix["class"]] == "new":
            continue
        key = (row[ix["provider"]], row[ix["model"]], row[ix["gap_kind"]] or "first")
        g = groups.setdefault(key, [0, 0, 0.0])
        g[0] += 1
        g[1] += row[ix["resent"]]
        g[2] += row[ix["extra_cost"]] or 0
    return {"cols": list(CACHE_BREAK_MODEL_COLS),
            "rows": [[*k, g[0], g[1], round(g[2], 6)] for k, g in sorted(groups.items())]}


LIMITS_COLS = ("ts", "provider", "window", "used_pct", "resets_at")
_WINDOW_UNIT_SECONDS = {"m": 60, "h": 3600, "d": 86400}


def limits_series(records: list[dict]) -> tuple[dict, dict]:
    """Subscription-limit reads of *records*, per (provider, window).

    Returns ``(series, latest)``: ``series[(provider, window)]`` is the list of
    ``(ts, used_pct, resets_at)`` in ts order (``resets_at`` unix seconds or None),
    ``latest[(provider, window)]`` its last point. Records without ``limits`` are
    ignored. Pure: reads *records*, writes nothing but their cached ``_dt``.
    """
    series: dict[tuple[str, str], list[tuple]] = {}
    for r in sorted((r for r in records if r.get("limits")), key=_rec_dt):
        provider = r.get("provider") or "unknown"
        for w in r["limits"]:
            series.setdefault((provider, w["window"]), []).append(
                (r["ts"], w["used_pct"], w.get("resets_at")))
    return series, {key: points[-1] for key, points in series.items()}


def window_seconds(window: str) -> int | None:
    """Length a window name states (``5h``, ``7d``, ``90m``, ``7d_x``), else None."""
    head = window.split("_", 1)[0]
    unit = _WINDOW_UNIT_SECONDS.get(head[-1:])
    return int(head[:-1]) * unit if unit and head[:-1].isdigit() else None


def limit_expired(window: str, point: tuple, now: datetime) -> bool:
    """True when the read *point* no longer describes the running period.

    Its reset time has passed; without one, it is at least a window length old.
    """
    ts, _used, resets_at = point
    if resets_at is not None:
        return resets_at <= now.replace(tzinfo=timezone.utc).timestamp()
    length = window_seconds(window)
    return length is not None and (now - _parse_ts(ts)).total_seconds() >= length


def _is_chat_call(record: dict) -> bool:
    """A successful call that produced output.

    Records carry no path: this leaves out token counting, bootstrap and other
    side calls (no output tokens) and errors.
    """
    return int(record.get("tokens_out") or 0) > 0 and not _is_error(record.get("status"))


def limit_gaps(records: list[dict], now: datetime, recent: timedelta, silent: timedelta) -> list[dict]:
    """(provider, window) read within *recent* but not within *silent*, while the
    provider still had chat calls within *silent*: the limit format may have changed.

    ``[{provider, window, last_read_ts, last_chat_ts}]``, sorted. Pure.
    """
    cutoff = now - silent
    recent_records = [r for r in records if _rec_dt(r) >= now - recent]
    _series, latest = limits_series(recent_records)
    chats: dict[str, str] = {}
    for r in recent_records:
        if _rec_dt(r) >= cutoff and _is_chat_call(r):
            provider = r.get("provider") or "unknown"
            chats[provider] = max(r["ts"], chats.get(provider, ""))
    return [
        {"provider": provider, "window": window, "last_read_ts": point[0], "last_chat_ts": chats[provider]}
        for (provider, window), point in sorted(latest.items())
        if _parse_ts(point[0]) < cutoff and provider in chats
    ]


def _prefixed_name(provider: str, model: str) -> str:
    """Return ``PREFIX-model`` per config.PROVIDER_PREFIX.

    Models served by different providers must be distinguishable (e.g.
    DeepSeek direct vs OpenRouter), so the prefix is always applied:
    "DeepSeek" + "deepseek-v4-flash" -> "DE-deepseek-v4-flash".

    Providers missing from the map fall back to the first two uppercase
    letters of the provider name (e.g. HuggingFace -> "HU-owl-alpha"),
    which keeps names deterministic.
    """
    prefix = PROVIDER_PREFIX.get(provider)
    if prefix is None:
        letters = "".join(c for c in provider if c.isalpha()).upper()
        prefix = letters[:2] or provider.upper()[:2]
    return f"{prefix}-{model}"


def _model_color(provider: str, model: str) -> str:
    """Resolve a model color: provider×model prefixed key, then exact bare
    model, then a deterministic COLOR_PALETTE slot keyed on the PREFIXED name
    (so unlisted provider×model pairs spread across the palette), then
    DEFAULT_COLOR. No provider wildcard — it floods every unlisted model of a
    provider with one color.

    Mirrors the client-side resolution (``modelColor`` in v4/app.js).
    """
    prefixed = _prefixed_name(provider, model)
    color = MODEL_COLORS.get(prefixed)
    if color is not None:
        return color
    color = MODEL_COLORS.get(model)
    if color is not None:
        return color
    return COLOR_PALETTE[color_index(prefixed)]


def _cache_hit_rate(tokens_in: int, hit: int, read: int, write: int) -> float:
    """Cache-hit rate bounded to [0, 1].

    ``cached`` is ``read + hit``: the split field (Anthropic-style
    ``cache_read_input_tokens``) and the legacy roll-up (``cached_tokens``,
    OpenAI-style) are the SAME quantity reported by different providers, and the
    parser collapses the duplicate when a row carries both — so summing the two
    totals is exact, while picking one (``read or hit``) discards every
    OpenAI-style cache hit as soon as an aggregate mixes providers. ``write`` is
    never counted as a hit.  The denominator spans ``in + read + write`` so the
    rate can never exceed 100 % — Anthropic ``prompt_tokens`` is fresh-only with
    the bulk carried in ``cache_read_input_tokens``, so ``hit / in`` alone
    overshoots past 100 %.
    """
    cached = read + hit
    denom = tokens_in + read + write
    if denom <= 0:
        return 0.0
    return round(min(max(cached / denom, 0.0), 1.0), 4)


_BUCKET_SECONDS: dict[str, int] = {
    "day": 86400, "hour": 3600, "1h": 3600,
    "6h": 21600, "4h": 14400, "2h": 7200,
    "15min": 900, "15m": 900, "10m": 600,
    "5min": 300, "5m": 300, "2m": 120,
    "1min": 60, "1m": 60, "30s": 30, "15s": 15, "5s": 5,
}


def _bucket_seconds(bucket: str) -> int:
    """Width of a bucket label in seconds (granularity selector)."""
    return _BUCKET_SECONDS[bucket]


def _bucket_timestamp(ts_iso: "str | datetime", bucket: str) -> str:
    """Round an ISO timestamp to the given bucket granularity (UTC)."""
    dt = ts_iso if isinstance(ts_iso, datetime) else _parse_ts(ts_iso)
    if bucket == "day":
        return dt.strftime("%Y-%m-%d")
    if bucket in ("hour", "1h"):
        return dt.strftime("%Y-%m-%d %H:00")
    secs = _bucket_seconds(bucket)
    if secs >= 3600:  # multi-hour: floor hour-of-day to bucket width
        h = (dt.hour // (secs // 3600)) * (secs // 3600)
        return dt.strftime(f"%Y-%m-%d {h:02d}:00")
    if secs >= 60:
        m = (dt.minute // (secs // 60)) * (secs // 60)
        return dt.strftime(f"%Y-%m-%d %H:{m:02d}")
    s = (dt.second // secs) * secs  # sub-minute (30s)
    return dt.strftime(f"%Y-%m-%d %H:%M:{s:02d}")


#: Labels already computed, per bucket name: ``{bucket: {dt: label}}``. A request buckets each call in
#: several aggregates (series, daily, rates...) and the next request re-reads the same calls; the label
#: is a pure function of (dt, bucket). A table is emptied past ``_BUCKET_MEMO_MAX`` entries.
_bucket_memo: dict[str, dict] = {}
_BUCKET_MEMO_MAX = 300_000


def _bucket_fn(bucket: str):
    """``_bucket_fn_raw(bucket)`` memoised per datetime (``_bucket_memo``)."""
    raw = _bucket_fn_raw(bucket)
    memo = _bucket_memo.setdefault(bucket, {})
    get = memo.get

    def label(dt: datetime) -> str:
        v = get(dt)
        if v is None:
            if len(memo) >= _BUCKET_MEMO_MAX:
                memo.clear()
            v = memo[dt] = raw(dt)
        return v
    return label


def _bucket_fn_raw(bucket: str):
    """Fast ``dt -> label`` equal to ``_bucket_timestamp(dt, bucket)`` for a naive datetime.

    ``strftime`` dominated the per-record cost of every bucketed aggregate; the common
    granularities use ``isoformat`` slicing instead. Anything else (sub-minute buckets,
    an unknown name, which still raises KeyError on first use) goes through
    ``_bucket_timestamp``.
    """
    def generic(dt: datetime) -> str:
        return _bucket_timestamp(dt, bucket)

    if bucket == "day":
        return lambda dt: dt.isoformat()[:10]
    if bucket in ("hour", "1h"):
        return lambda dt: dt.isoformat(" ", "hours") + ":00"
    secs = _BUCKET_SECONDS.get(bucket)
    if secs is None:
        return generic
    if secs >= 3600:  # multi-hour: floor hour-of-day to bucket width
        width = secs // 3600
        return lambda dt: f"{dt.isoformat(' ', 'hours')[:11]}{dt.hour // width * width:02d}:00"
    if secs >= 60:
        width = secs // 60
        if width == 1:
            return lambda dt: dt.isoformat(" ", "minutes")
        return lambda dt: f"{dt.isoformat(' ', 'minutes')[:14]}{dt.minute // width * width:02d}"
    return generic


#: (start, end, prev_start) naive-UTC calendar window; see calendar_window().
Window = tuple[datetime, datetime, datetime]


def calendar_window(period: str, offset: int, now: datetime) -> Window | None:
    """Calendar window ``(start, end, prev_start)`` in naive UTC (v4 time nav).

    day = local 00:00 -> next 00:00, week = Monday 00:00 -> next Monday,
    month = 1st 00:00 -> next 1st (``config.TIMEZONE``, DST-aware).
    ``offset`` counts periods back from the current one; at offset 0 ``end``
    is ``now`` (the period is still running). ``prev_start`` is the start of
    the calendar period before ``start``. Returns None for h1/h3 (rolling).
    """
    if period not in ("day", "week", "month"):
        return None
    tz = ZoneInfo(TIMEZONE)
    today = now.replace(tzinfo=timezone.utc).astimezone(tz).date()

    def first_day(k: int):
        """Local first date of the period k periods back from the current one."""
        if period == "day":
            return today - timedelta(days=k)
        if period == "week":
            return today - timedelta(days=today.weekday() + 7 * k)
        n = today.year * 12 + today.month - 1 - k
        return today.replace(year=n // 12, month=n % 12 + 1, day=1)

    def utc(d) -> datetime:
        return datetime(d.year, d.month, d.day, tzinfo=tz).astimezone(timezone.utc).replace(tzinfo=None)

    start, nominal_end, prev_start = utc(first_day(offset)), utc(first_day(offset - 1)), utc(first_day(offset + 1))
    return start, (min(nominal_end, now) if offset == 0 else nominal_end), prev_start


#: Custom-window limits (see custom_window()).
CUSTOM_MIN_SECONDS = 60
CUSTOM_MAX_DAYS = 400
#: Above this length the default bucket is one day (month/4h would exceed ~270 buckets).
CUSTOM_DAY_BUCKET_DAYS = 45


def _parse_window_bound(raw: str, name: str) -> datetime:
    """Parse one ``from``/``to`` value to naive UTC.

    ISO with ``Z`` or an offset is an absolute instant; without a zone it is
    local ``config.TIMEZONE`` time (fold=0 on ambiguous/skipped DST hours);
    a bare date means 00:00 local.
    """
    try:
        dt = datetime.fromisoformat(raw.strip())
    except (ValueError, AttributeError):
        raise ValueError(f"invalid {name}: expected ISO 8601 such as 2026-11-12, 2026-11-12T14:00 or 2026-11-12T14:00:00Z") from None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ZoneInfo(TIMEZONE), fold=0)
    return dt.astimezone(timezone.utc).replace(tzinfo=None)


def custom_window(from_s: str, to_s: str, now: datetime) -> tuple[Window, str]:
    """Free time window ``[from, to)`` as ``((start, end, prev_start), base_period)``.

    ``to`` is exclusive and clamped to ``now`` (a running window behaves like
    offset 0). ``prev_start`` = ``from`` minus the window length, so the
    comparison window has the same length. The base period (``h1`` <= 1 h,
    ``h3`` <= 3 h, ``day`` <= 36 h, ``week`` <= 10 d, else ``month``) selects
    the default granularity and the ``periods[...]`` key. Raises ValueError on
    a bad format, a window of ``from >= to``, under 1 minute or over 400 days,
    or a ``from`` in the future.
    """
    start = _parse_window_bound(from_s, "from")
    end = _parse_window_bound(to_s, "to")
    if start > now:
        raise ValueError("from is in the future")
    end = min(end, now)
    if start >= end:
        raise ValueError("from must be before to")
    length = end - start
    if length < timedelta(seconds=CUSTOM_MIN_SECONDS):
        raise ValueError("window must be at least 1 minute")
    if length > timedelta(days=CUSTOM_MAX_DAYS):
        raise ValueError(f"window must be at most {CUSTOM_MAX_DAYS} days")
    if length <= timedelta(hours=1):
        base = "h1"
    elif length <= timedelta(hours=3):
        base = "h3"
    elif length <= timedelta(hours=36):
        base = "day"
    elif length <= timedelta(days=10):
        base = "week"
    else:
        base = "month"
    return (start, end, start - length), base


def _get_period_bounds(period_name: str, now: datetime, granularity: str | None = None,
                       window: Window | None = None) -> tuple[datetime, datetime, str]:
    """Return (window_start, now, bucket_granularity) for a period.

    With a calendar ``window`` the start/end come from it instead of
    ``now - length`` (end is made inclusive-safe for the timeline).
    """
    from monitok.config import DEFAULT_GRANULARITY, GRANULARITY_OPTIONS
    p = PERIOD_BUCKETS[period_name]
    if window is not None:
        start = window[0]
        now = window[1] - timedelta(microseconds=1)
    elif "days" in p:
        start = now - timedelta(days=p["days"])
    else:
        start = now - timedelta(hours=p["hours"])
    bucket = p["bucket"]
    if granularity is None:
        granularity = DEFAULT_GRANULARITY.get(period_name, bucket)
    elif granularity == "5min":
        granularity = "5m"
    valid = GRANULARITY_OPTIONS.get(period_name, {})
    if granularity in valid or granularity in ("day", "hour", "15min", "5min", "1min"):
        bucket = {"15min": "15m", "5min": "5m", "1min": "1m", "hour": "1h"}.get(granularity, granularity)
    return start, now, bucket


def _generate_complete_timeline(start: datetime, end: datetime, bucket: str) -> list[str]:
    """Every bucket timestamp from start to end, inclusive.

    Rounds start DOWN to the nearest bucket boundary so the timeline covers
    the full period; empty buckets stay zero-valued — no gaps in the x-axis.
    """
    if bucket == "day":
        delta = timedelta(days=1)
        first = start.replace(hour=0, minute=0, second=0, microsecond=0)
    elif bucket in ("hour", "1h"):
        delta = timedelta(hours=1)
        first = start.replace(minute=0, second=0, microsecond=0)
    else:
        try:
            secs = _bucket_seconds(bucket)
        except KeyError:
            return []
        delta = timedelta(seconds=secs)
        epoch = datetime(1970, 1, 1)
        _s = start.replace(tzinfo=None)
        n = int((_s - epoch).total_seconds() // secs)
        first = epoch + timedelta(seconds=n * secs)

    slots: list[str] = []
    current = first
    _end = end.replace(tzinfo=None) if getattr(end, "tzinfo", None) else end
    while current <= _end:
        slots.append(_bucket_timestamp(current.isoformat(), bucket))
        current += delta
    return slots


def _is_error(status: int) -> bool:
    """A call is an error when its HTTP status is >= 400."""
    try:
        return int(status) >= 400
    except (TypeError, ValueError):
        return False


def _is_rate_limited(status: int) -> bool:
    """A call is rate-limited when its HTTP status is 429."""
    try:
        return int(status) == 429
    except (TypeError, ValueError):
        return False


def _is_outage(status: int) -> bool:
    """A call is a provider outage when its HTTP status is 5xx (>= 500)."""
    try:
        s = int(status)
    except (TypeError, ValueError):
        return False
    return 500 <= s < 600


def _percentile(sorted_vals: list[float], q: float) -> float:
    """Nearest-rank percentile on an already-sorted list (q in [0,1]).

    Uses the "round up" nearest-rank method: the p-th percentile is the
    value at position ceil(q * n) in the sorted array (1-based), clamped to
    the last element. This gives the intuitive p95 = top-ranked latency for
    small samples (e.g. [1,2,4,8] @0.95 -> 8).
    """
    n = len(sorted_vals)
    if n == 0:
        return 0.0
    rank = max(1, min(n, int(q * n) + (1 if q * n % 1 else 0)))
    return float(sorted_vals[rank - 1])


def _ext_from_facts(facts: list[tuple]) -> dict:
    """``_extended_totals`` over precomputed facts."""
    api_calls = len(facts)
    latencies = [f[F_LAT] for f in facts]
    lat_sum = sum(latencies)
    lat_count = len(latencies)  # every record carries a latency (0 if absent)
    p95 = _percentile(sorted(latencies), 0.95) if latencies else 0.0

    # only successful generations (200-class) with real output + time
    throughput_vals = [f[F_TP] for f in facts if f[F_TP] is not None]
    tp_sum = sum(throughput_vals)
    tp_count = len(throughput_vals)

    rate_limited = sum(1 for f in facts if f[F_RL])
    outages = sum(1 for f in facts if f[F_OUT])
    free = sum(1 for f in facts if f[F_FREE])

    prompt_tokens = sum([f[F_TIN] + f[F_READ] + f[F_WRITE] for f in facts])
    req_msgs = sum([f[F_MSGS] for f in facts])

    return {
        "rate_limited": rate_limited,
        "outages": outages,
        "free_calls": free,
        "free_rate": round(free / api_calls, 4) if api_calls > 0 else 0.0,
        "avg_latency": round(lat_sum / lat_count, 4) if lat_count > 0 else 0.0,
        "p95_latency": round(p95, 4),
        "throughput_tok_s": round(tp_sum / tp_count, 4) if tp_count > 0 else 0.0,
        "avg_prompt_tokens": round(prompt_tokens / api_calls, 4) if api_calls > 0 else 0.0,
        "avg_request_msgs": round(req_msgs / api_calls, 4) if api_calls > 0 else 0.0,
        # raw accumulators (consumed by _compute_daily merge, not emitted in totals)
        "_lat_sum": lat_sum,
        "_lat_count": lat_count,
        "_tp_sum": tp_sum,
        "_tp_count": tp_count,
        "_prompt_sum": prompt_tokens,
        "_msgs_sum": req_msgs,
    }


def _extended_totals(records: list[dict]) -> dict:
    """Aggregate the capture-only metrics over a set of records (pure).

    Covers latency (avg + p95), generation throughput (completion tokens /
    latency, for successful calls only), rate-limit (429) / outage (5xx)
    counts, and verified free-call share. Latency/throughput use
    raw accumulators (sum + count) so they can be re-aggregated across
    buckets without losing precision.
    """
    return _ext_from_facts(_facts(records))


def _price_category(record: dict) -> str:
    """Classify one call for additive actual/estimated cost totals."""
    label = record.get("price_label")
    if label == "actual":
        return "actual"
    if label == "unpriced":
        return "unpriced"
    # Missing labels are legacy embedded-cost rows; unknown labels retain the
    # existing estimated-cost compatibility behavior.
    return "estimated"


def _is_free_estimated(record: dict) -> bool:
    """Free-call test for an estimated-label row (see ``_is_free_call``): token usage and a
    known, timestamp-effective zero rate for every used token type."""
    model, provider = record.get("model"), record.get("provider")
    if not model or not provider:
        return False
    tokens_in = max(0, int(record.get("tokens_in") or 0))
    cached = (max(0, int(record.get("tokens_cache_hit") or 0))
              + max(0, int(record.get("tokens_cache_read") or 0)))
    written = max(0, int(record.get("tokens_cache_write") or 0))
    tokens = (
        tokens_in,
        int(record.get("tokens_out") or 0),
        cached,
        written,
    )
    if not any(tokens):
        return False
    rates = rate_for(model, provider, record.get("ts"), prompt_size(tokens_in, cached, written))
    return rates is not None and all(not count or rates[i] == 0 for i, count in enumerate(tokens))


def _is_free_call(record: dict) -> bool:
    """Return whether this call has evidence that its charge is free.

    A verified zero actual charge is evidence on its own. Estimated rows need
    token usage and a known, timestamp-effective rate of zero for every used
    token type; this avoids treating unknown, failed-without-usage, and rounded
    micro-costs as free.
    """
    category = _price_category(record)
    if category == "actual":
        return float(record.get("cost") or 0.0) == 0.0
    if category == "unpriced":
        return False
    if float(record.get("cost") or 0.0) > 0.0:
        return False
    return _is_free_estimated(record)


# -- per-record facts ---------------------------------------------------------
#
# Every aggregate of one request reads the same handful of values from each
# record (tokens, cost, latency, status class, price category, free-call
# verdict...). ``_facts`` derives them ONCE as a flat tuple, and the
# ``*_from_facts`` aggregators below run over that list instead of each
# re-deriving them from the dicts (the old per-aggregate passes did the same
# conversions ~20 times per record). Tuple layout:
(F_REC, F_PROV, F_MODEL, F_NAME, F_APP, F_COST, F_TIN, F_TOUT, F_HIT, F_REAS, F_READ, F_WRITE,
 F_LAT, F_MSGS, F_ERR, F_CLS, F_RL, F_OUT, F_CAT, F_FREE, F_PARTS, F_DT, F_TP, F_MEAS,
 F_INCOMP) = range(25)

#: F_CAT values: price category of the call (``_price_category``).
CAT_ACTUAL, CAT_ESTIMATED, CAT_UNPRICED = 0, 1, 2


def _reasoning_reported(f: tuple) -> bool:
    """True when the call's usage reports a reasoning count (a real 0 included).

    ``reasoning_reported`` is set by the parser; a record without the key (older
    store, hand-built dict) counts as reporting only when it carries reasoning tokens.
    """
    r = f[F_REC]
    flag = r.get("reasoning_reported")
    return bool(f[F_REAS] > 0 if flag is None else flag)


assert COST_PARTS == ("cost_in", "cost_out", "cost_cache_read", "cost_cache_write", "cost_unsplit")

def _facts(records: list[dict]) -> list[tuple]:
    """One fact tuple per record (layout above); ``F_TP`` is tokens-out / latency for a
    successful call with output and latency, else None; ``F_MEAS`` = successful with a
    latency; ``F_INCOMP`` = streamed 200 whose usage chunk never arrived."""
    names: dict[tuple[str, str], str] = {}
    out: list[tuple] = []
    append = out.append
    for r in records:
        get = r.get
        provider = get("provider") or "unknown"
        model = get("model") or "unknown"
        name = names.get((provider, model))
        if name is None:
            name = names[(provider, model)] = _prefixed_name(provider, model)
        status = get("status")
        try:
            s = int(status)
        except (TypeError, ValueError):
            s = None
        err = s is not None and s >= 400
        tin = int(get("tokens_in") or 0)
        tout = int(get("tokens_out") or 0)
        lat = float(get("latency_s") or 0.0)
        cost = float(get("cost") or 0.0)
        label = get("price_label")
        cat = CAT_ACTUAL if label == "actual" else CAT_UNPRICED if label == "unpriced" else CAT_ESTIMATED
        if cat == CAT_ACTUAL:
            free = cost == 0.0
        elif cat == CAT_UNPRICED or cost > 0.0:
            free = False
        else:
            free = _is_free_estimated(r)
        append((
            r, provider, model, name, get("app") or "unknown", cost, tin, tout,
            int(get("tokens_cache_hit") or 0), int(get("tokens_reasoning") or 0),
            int(get("tokens_cache_read") or 0), int(get("tokens_cache_write") or 0),
            lat, int(get("request_msgs") or 0), err, f"{s // 100}xx" if err else "",
            s == 429, s is not None and 500 <= s < 600, cat, free,
            (float(get("cost_in") or 0.0), float(get("cost_out") or 0.0),
             float(get("cost_cache_read") or 0.0), float(get("cost_cache_write") or 0.0),
             float(get("cost_unsplit") or 0.0)),
            r.get("_dt") or (_rec_dt(r) if "ts" in r else None),  # only bucketed aggregates need it
            tout / lat if (tout > 0 and lat > 0 and not err) else None,
            not err and lat > 0,
            not err and status not in (None, 0) and tin > 0 and tout == 0,
        ))
    return out


def _parts_sums(facts: list[tuple]) -> dict:
    """Sum the 5 cost parts over facts (``_sum_cost_parts`` on facts)."""
    return {k: round(sum([f[F_PARTS][j] for f in facts]), 6) for j, k in enumerate(COST_PARTS)}


def _totals_from_facts(facts: list[tuple]) -> dict:
    """``_compute_totals`` over precomputed facts."""
    cost = sum([f[F_COST] for f in facts])
    tokens_in = sum([f[F_TIN] for f in facts])
    tokens_out = sum([f[F_TOUT] for f in facts])
    tokens_cache_hit = sum([f[F_HIT] for f in facts])
    tokens_reasoning = sum([f[F_REAS] for f in facts])
    reporting = [f for f in facts if _reasoning_reported(f)]
    reasoning_calls = len(reporting)
    tokens_out_reporting = sum([f[F_TOUT] for f in reporting])
    tokens_cache_read = sum([f[F_READ] for f in facts])
    tokens_cache_write = sum([f[F_WRITE] for f in facts])
    errors = sum(1 for f in facts if f[F_ERR])
    api_calls = len(facts)
    ext = _ext_from_facts(facts)
    unpriced_calls = _unpriced_from_facts(facts)
    actual_cost = sum([f[F_COST] for f in facts if f[F_CAT] == CAT_ACTUAL])
    estimated_cost = sum([f[F_COST] for f in facts if f[F_CAT] == CAT_ESTIMATED])
    actual_calls = sum(1 for f in facts if f[F_CAT] == CAT_ACTUAL)
    estimated_calls = sum(1 for f in facts if f[F_CAT] == CAT_ESTIMATED)
    return {
        "cost": round(cost, 4),
        **_parts_sums(facts),
        "actual_cost": round(actual_cost, 4),
        "estimated_cost": round(estimated_cost, 4),
        "actual_calls": actual_calls,
        "estimated_calls": estimated_calls,
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
        "tokens_cache_hit": tokens_cache_hit,
        "tokens_reasoning": tokens_reasoning,
        "reasoning_calls": reasoning_calls,
        "tokens_out_reporting": tokens_out_reporting,
        "tokens_cache_read": tokens_cache_read,
        "tokens_cache_write": tokens_cache_write,
        "api_calls": api_calls,
        "errors": errors,
        "error_rate": round(errors / api_calls, 4) if api_calls > 0 else 0.0,
        "cache_hit_rate": _cache_hit_rate(tokens_in, tokens_cache_hit, tokens_cache_read, tokens_cache_write),
        "rate_limited": ext["rate_limited"],
        "outages": ext["outages"],
        "free_calls": ext["free_calls"],
        "free_rate": ext["free_rate"],
        "avg_latency": ext["avg_latency"],
        "p95_latency": ext["p95_latency"],
        "throughput_tok_s": ext["throughput_tok_s"],
        "avg_prompt_tokens": ext["avg_prompt_tokens"],
        "avg_request_msgs": ext["avg_request_msgs"],
        "unpriced_calls": unpriced_calls,
    }


def _compute_totals(records: list[dict]) -> dict:
    """Aggregate totals for a set of records (pure).

    Returns cost, tokens_in, tokens_out, tokens_cache_hit, api_calls,
    errors, error_rate, cache_hit_rate, blended_rate ($ per 1M tokens),
    plus the capture-only extended metrics (rate_limited, outages,
    free_calls, free_rate, avg_latency, p95_latency, throughput_tok_s,
    avg_prompt_tokens, avg_request_msgs).
    ``errors`` counts calls with HTTP status >= 400; ``error_rate`` is the
    share of api_calls that errored.
    """
    return _totals_from_facts(_facts(records))


def _unpriced_from_facts(facts: list[tuple]) -> int:
    """Number of calls with no known rate."""
    return sum(1 for f in facts if f[F_CAT] == CAT_UNPRICED)


def _status_class(status: int) -> str:
    """4xx / 5xx bucket key for an error status ('' for non-errors)."""
    try:
        s = int(status)
    except (TypeError, ValueError):
        return ""
    return f"{s // 100}xx" if s >= 400 else ""


#: Reliability looks at only the most recent N calls for a (provider, app)
#: pair, not the whole selected period — classifying over a full month means
#: almost every pair with any error at all eventually shows a later success
#: and gets stuck reading "flaky" forever, which carries no signal about
#: current health. A fixed recent-call window answers "is this healthy right
#: now" instead.
RELIABILITY_WINDOW = 20


def _classify_reliability(records: list[dict]) -> str:
    """Classify reliability for a set of records (one provider, app pair).

    Only the most recent RELIABILITY_WINDOW records (by ts) are considered —
    see RELIABILITY_WINDOW for why. Returns one of "ok", "flaky", "down":
    - "down": the recent window contains at least one error AND zero
      non-error records after the last error's timestamp within it.
    - "flaky": the recent window contains at least one error but does not
      meet the "down" condition (a successful call came after the last error).
    - "ok": no errors in the recent window.
    """
    records = sorted(records, key=lambda r: r["ts"])[-RELIABILITY_WINDOW:]
    errors = [r for r in records if _is_error(r.get("status"))]
    if not errors:
        return "ok"

    # Parse timestamps to find the last error's timestamp
    last_error_ts = max(_rec_dt(e) for e in errors)

    # Check if any non-error records exist after the last error
    successes_after_last_error = [
        r for r in records
        if not _is_error(r.get("status")) and _rec_dt(r) > last_error_ts
    ]
    if successes_after_last_error:
        return "flaky"
    return "down"


def _compute_error_breakdown(records: list[dict]) -> dict:
    """Per-status-code and per-provider×app error breakdown (pure).

    Returns::

        {
          "by_status":          {401: n, 503: n, ...},       # error calls only
          "by_status_class":    {"4xx": n, "5xx": n},        # error calls only
          "by_provider":        {Provider: n, ...},
          "by_provider_status": {Provider: {401: n, 503: n}},
          "by_app":             {app: n, ...},
          "top_provider_app":   [{"provider", "app", "model", "status", "count",
                                  "pair_calls", "pair_rate", "first_ts", "last_ts"}, ...],  # desc
        }

    Only records with status >= 400 contribute. ``by_provider_status`` lets
    the frontend rebuild the status donut for a provider-filtered view;
    ``top_provider_app`` feeds the top-failing table: one row per provider, app,
    model (prefixed name, as in ``models[].name``) and status. ``pair_calls`` and
    ``pair_rate`` are per provider + app + model: all calls of that model for that
    app and provider, and ``count`` over that number. (``reliability`` stays per
    provider + app.)
    """
    by_status: dict[int, int] = {}
    by_status_class: dict[str, int] = {"4xx": 0, "5xx": 0}
    by_provider: dict[str, int] = {}
    by_provider_status: dict[str, dict[int, int]] = {}
    by_app: dict[str, int] = {}
    by_provider_app_status: dict[tuple[str, str, str, int], dict] = {}
    by_provider_app: dict[tuple[str, str], list[dict]] = defaultdict(list)
    calls_by_model: dict[tuple[str, str, str], int] = {}
    names: dict[tuple[str, str], str] = {}
    for r in records:
        provider = r.get("provider") or "unknown"
        app = r.get("app") or "unknown"
        raw_model = r.get("model") or "unknown"
        model = names.get((provider, raw_model)) or names.setdefault((provider, raw_model), _prefixed_name(provider, raw_model))
        by_provider_app[(provider, app)].append(r)
        calls_by_model[(provider, app, model)] = calls_by_model.get((provider, app, model), 0) + 1
        if not _is_error(r.get("status")):
            continue
        status = int(r.get("status") or 0)
        cls = _status_class(status)
        by_status[status] = by_status.get(status, 0) + 1
        if cls:
            by_status_class[cls] = by_status_class.get(cls, 0) + 1
        by_provider[provider] = by_provider.get(provider, 0) + 1
        ps = by_provider_status.setdefault(provider, {})
        ps[status] = ps.get(status, 0) + 1
        by_app[app] = by_app.get(app, 0) + 1
        key = (provider, app, model, status)
        dt = _rec_dt(r)
        event = by_provider_app_status.setdefault(key, {"count": 0, "first": dt, "last": dt})
        event["count"] += 1
        event["first"] = min(event["first"], dt)
        event["last"] = max(event["last"], dt)

    # Compute reliability for each provider, app pair
    reliability = {}
    for (provider, app), pair_records in by_provider_app.items():
        reliability[f"{provider}|{app}"] = _classify_reliability(pair_records)

    top = sorted(
        (
            {
                "provider": p, "app": a, "model": m, "status": s, "count": event["count"],
                "pair_calls": calls_by_model[(p, a, m)],
                "pair_rate": round(event["count"] / calls_by_model[(p, a, m)], 4),
                "first_ts": event["first"].isoformat(timespec="seconds") + "Z",
                "last_ts": event["last"].isoformat(timespec="seconds") + "Z",
            }
            for (p, a, m, s), event in by_provider_app_status.items()
        ),
        key=lambda e: (-e["count"], e["provider"], e["app"], e["model"], e["status"]),
    )
    return {
        "by_status": dict(sorted(by_status.items())),
        "by_status_class": {k: by_status_class.get(k, 0) for k in ("4xx", "5xx")},
        "by_provider": dict(sorted(by_provider.items(), key=lambda kv: (-kv[1], kv[0]))),
        "by_provider_status": {p: dict(sorted(s.items())) for p, s in sorted(by_provider_status.items())},
        "by_app": dict(sorted(by_app.items(), key=lambda kv: (-kv[1], kv[0]))),
        "top_provider_app": top,
        "reliability": reliability,
    }


def _sparklines_from_facts(facts: list[tuple], bucket: str) -> dict:
    """``_compute_sparklines`` over precomputed facts: 12-point sparkline series (cost,
    requests, tokens, cache_rate), evenly sampling non-empty buckets."""
    bucket_of = _bucket_fn(bucket)
    buckets: dict[str, list[tuple]] = {}
    for f in facts:
        bk = bucket_of(f[F_DT])
        group = buckets.get(bk)
        if group is None:
            buckets[bk] = [f]
        else:
            group.append(f)

    sorted_buckets = sorted(buckets)
    if not sorted_buckets:
        return {"cost": [], "requests": [], "tokens": [], "cache_rate": []}

    step = max(1, len(sorted_buckets) // SPARKLINE_POINTS)
    sampled = sorted_buckets[::step][:SPARKLINE_POINTS]
    if len(sampled) < 2 and len(sorted_buckets) > 1:
        sampled = [sorted_buckets[0], sorted_buckets[-1]]

    costs: list[float] = []
    requests: list[int] = []
    tokens: list[int] = []
    cache_rates: list[float] = []
    for bk in sampled:
        recs = buckets[bk]
        tin = sum([f[F_TIN] for f in recs])
        ch = sum([f[F_HIT] for f in recs])
        cr = sum([f[F_READ] for f in recs])
        cw = sum([f[F_WRITE] for f in recs])
        costs.append(round(sum([f[F_COST] for f in recs]), 4))
        requests.append(len(recs))
        tokens.append(tin)
        cache_rates.append(_cache_hit_rate(tin, ch, cr, cw))

    return {"cost": costs, "requests": requests, "tokens": tokens, "cache_rate": cache_rates}


def _compute_sparklines(records: list[dict], bucket: str) -> dict:
    """Compute 12-point sparkline series (cost, requests, tokens, cache_rate)
    from already-window-filtered records, evenly sampling non-empty buckets."""
    return _sparklines_from_facts(_facts(records), bucket)


def _new_model_entry(name: str, provider: str, model: str, r: dict) -> dict:
    """Accumulator of one ``_compute_models`` group (key order = output order)."""
    return {
        "name": name,
        "cost": 0.0,
        **dict.fromkeys(COST_PARTS, 0.0),
        "actual_cost": 0.0,
        "estimated_cost": 0.0,
        "actual_calls": 0,
        "estimated_calls": 0,
        "tokens": 0,
        "tokens_in": 0,
        "tokens_in_uncached": 0,
        "tokens_out": 0,
        "tokens_cache_hit": 0,
        "tokens_reasoning": 0,
        "reasoning_calls": 0,
        "tokens_out_reporting": 0,
        "tokens_cache_read": 0,
        "tokens_cache_write": 0,
        "api_calls": 0,
        "errors": 0,
        "errors_4xx": 0,
        "errors_5xx": 0,
        "provider": provider,
        "source": r.get("source") or "mitm",
        "_lat_sum": 0.0,
        "_lat_count": 0,
        "_lat_vals": [],
        "_tp_sum": 0.0,
        "_tp_count": 0,
        "_prompt_sum": 0,
        "_msgs_sum": 0,
        "_m_out": 0.0, "_m_dur": 0.0, "_meas": 0,
        "_tps_vals": [], "_mlat_vals": [],
        "_slow": 0, "_b_s_out": 0.0, "_b_s_dur": 0.0,
        "_b_m_out": 0.0, "_b_m_dur": 0.0, "_b_l_out": 0.0, "_b_l_dur": 0.0,
        "_raw_model": model, "_raw_provider": provider, "_raw_ts": r.get("ts"),
        "rate_limited": 0,
        "outages": 0,
        "free_calls": 0,
        "unpriced_calls": 0,
        "incomplete_calls": 0,
    }


def _models_from_facts(facts: list[tuple]) -> list[dict]:
    """``_compute_models`` over precomputed facts: per-model breakdown keyed by
    prefixed name, sorted by cost desc."""
    agg: dict[str, dict] = {}
    for (r, provider, model, name, _app, record_cost, tin, tout, hit, reas, read, write, lat, msgs,
         err, cls, rl, outage, category, free, parts, _dt, tp, meas, incomplete) in facts:
        e = agg.get(name)
        if e is None:
            e = agg[name] = _new_model_entry(name, provider, model, r)
        e["cost"] += record_cost
        e["cost_in"] += parts[0]
        e["cost_out"] += parts[1]
        e["cost_cache_read"] += parts[2]
        e["cost_cache_write"] += parts[3]
        e["cost_unsplit"] += parts[4]
        if category == CAT_ACTUAL:
            e["actual_cost"] += record_cost
            e["actual_calls"] += 1
        elif category == CAT_ESTIMATED:
            e["estimated_cost"] += record_cost
            e["estimated_calls"] += 1
        e["tokens"] += tin + tout
        e["tokens_in"] += tin
        # tokens_in is already the uncached input for every provider (parser).
        e["tokens_in_uncached"] += tin
        e["tokens_out"] += tout
        e["tokens_cache_hit"] += hit
        e["tokens_reasoning"] += reas
        if reas > 0 or r.get("reasoning_reported"):
            e["reasoning_calls"] += 1
            e["tokens_out_reporting"] += tout
        e["tokens_cache_read"] += read
        e["tokens_cache_write"] += write
        e["api_calls"] += 1
        e["_lat_sum"] += lat
        e["_lat_count"] += 1
        e["_lat_vals"].append(lat)
        if tp is not None:
            e["_tp_sum"] += tp
            e["_tp_count"] += 1
        e["_prompt_sum"] += tin + read + write
        e["_msgs_sum"] += msgs
        if meas:
            e["_meas"] += 1
            e["_m_out"] += tout
            e["_m_dur"] += lat
            e["_mlat_vals"].append(lat)
            if tout > 0:
                e["_tps_vals"].append(tout / lat)
            if lat > 15.0:
                e["_slow"] += 1
            if tout < 200:
                e["_b_s_out"] += tout
                e["_b_s_dur"] += lat
            elif tout <= 1000:
                e["_b_m_out"] += tout
                e["_b_m_dur"] += lat
            else:
                e["_b_l_out"] += tout
                e["_b_l_dur"] += lat
        if rl:
            e["rate_limited"] += 1
        if outage:
            e["outages"] += 1
        if free:
            e["free_calls"] += 1
        if category == CAT_UNPRICED:
            e["unpriced_calls"] += 1
        # Incomplete: streamed-200 whose usage chunk never arrived —
        # a real request (tokens_in > 0) with no usable output (tokens_out
        # == 0) on a non-error status. /models probes (model null) are
        # filtered by the parser, so tin > 0 excludes them.
        if incomplete:
            e["incomplete_calls"] += 1
        if err:
            e["errors"] += 1
            if cls == "4xx":
                e["errors_4xx"] += 1
            else:
                e["errors_5xx"] += 1
    for e in agg.values():
        e["cost"] = round(e["cost"], 4)
        for k in COST_PARTS:
            e[k] = round(e[k], 6)
        e["actual_cost"] = round(e["actual_cost"], 4)
        e["estimated_cost"] = round(e["estimated_cost"], 4)
        tp_c = e.pop("_tp_count")
        tp_sum = e.pop("_tp_sum")
        lat_c = e.pop("_lat_count")
        lat_sum = e.pop("_lat_sum")
        lat_vals = e.pop("_lat_vals")
        prompt_sum = e.pop("_prompt_sum")
        msgs_sum = e.pop("_msgs_sum")
        m_out = e.pop("_m_out")
        m_dur = e.pop("_m_dur")
        meas = e.pop("_meas")
        tps_vals = sorted(e.pop("_tps_vals"))
        mlat = sorted(e.pop("_mlat_vals"))
        slow = e.pop("_slow")
        b_s_out = e.pop("_b_s_out"); b_s_dur = e.pop("_b_s_dur")
        b_m_out = e.pop("_b_m_out"); b_m_dur = e.pop("_b_m_dur")
        b_l_out = e.pop("_b_l_out"); b_l_dur = e.pop("_b_l_dur")
        e["throughput_tok_s"] = round(tp_sum / tp_c, 4) if tp_c > 0 else 0.0
        e["avg_latency"] = round(lat_sum / lat_c, 4) if lat_c > 0 else 0.0
        e["p95_latency"] = round(_percentile(sorted(lat_vals), 0.95), 4) if lat_vals else 0.0
        e["requests"] = e["api_calls"]
        e["measurable"] = meas
        e["tps_overall"] = round(m_out / m_dur, 4) if m_dur > 0 else 0.0
        e["tps_median"] = round(_percentile(tps_vals, 0.5), 4) if tps_vals else 0.0
        e["tps_p95"] = round(_percentile(tps_vals, 0.95), 4) if tps_vals else 0.0
        e["tps_band_s"] = round(b_s_out / b_s_dur, 4) if b_s_dur > 0 else None
        e["tps_band_m"] = round(b_m_out / b_m_dur, 4) if b_m_dur > 0 else None
        e["tps_band_l"] = round(b_l_out / b_l_dur, 4) if b_l_dur > 0 else None
        e["lat_avg_ms"] = round(sum(mlat) / len(mlat) * 1000, 2) if mlat else 0.0
        e["lat_p50_ms"] = round(_percentile(mlat, 0.5) * 1000, 2) if mlat else 0.0
        e["lat_p90_ms"] = round(_percentile(mlat, 0.9) * 1000, 2) if mlat else 0.0
        e["lat_p95_ms"] = round(_percentile(mlat, 0.95) * 1000, 2) if mlat else 0.0
        e["lat_max_ms"] = round(max(mlat) * 1000, 2) if mlat else 0.0
        e["slow_rate"] = round(slow / meas, 4) if meas > 0 else 0.0
        e["total_out"] = int(m_out)
        e["total_dur_s"] = round(m_dur, 4)
        raw_model = e.pop("_raw_model")
        raw_provider = e.pop("_raw_provider")
        raw_ts = e.pop("_raw_ts")
        _rate = rate_for(raw_model, raw_provider, raw_ts)
        e["in_per_mtok"] = _rate[0] if _rate is not None else None
        e["out_per_mtok"] = _rate[1] if _rate is not None else None
        e["cache_read_per_mtok"] = _rate[2] if _rate is not None else None
        e["cache_write_per_mtok"] = _rate[3] if _rate is not None else None
        # Free (0-rate) models keep out_per_mtok = 0.0 so the frontend can
        # tell priced-free apart from unpriced (null); value is undefined.
        e["tps_per_dollar"] = (
            round(e["tps_overall"] * 1e6 / e["out_per_mtok"], 2)
            if e["out_per_mtok"] else None
        )
        e["avg_prompt_tokens"] = round(prompt_sum / e["api_calls"], 4) if e["api_calls"] > 0 else 0.0
        e["avg_request_msgs"] = round(msgs_sum / e["api_calls"], 4) if e["api_calls"] > 0 else 0.0
        e["incomplete_rate"] = round(e["incomplete_calls"] / e["api_calls"], 4) if e["api_calls"] > 0 else 0.0
        # Determine pricing source: "fixed" from static table, "autopriced" from
        # cache, or "unknown" if no match (out_per_mtok is None).
        e["price_source"] = price_source_for(raw_model, raw_provider, raw_ts)
        # Context length from OpenRouter (None if unknown or not from OR)
        e["context_length"] = autopricing.context_for(raw_model)
    return sorted(agg.values(), key=lambda e: (-e["cost"], e["name"]))


def _compute_models(records: list[dict]) -> list[dict]:
    """Per-model breakdown keyed by prefixed name, sorted by cost desc."""
    return _models_from_facts(_facts(records))


def _providers_from_facts(facts: list[tuple]) -> dict:
    """``_compute_providers`` over precomputed facts: per-provider totals keyed by
    provider name (sorted)."""
    agg: dict[str, dict] = {}
    for (_r, provider, _model, _name, _app, record_cost, tin, tout, _hit, _reas, read, write, lat, msgs,
         _err, _cls, rl, outage, category, free, _parts, _dt, tp, _meas, _incomplete) in facts:
        e = agg.get(provider)
        if e is None:
            e = agg[provider] = {
                "cost": 0.0,
                "actual_cost": 0.0, "estimated_cost": 0.0,
                "actual_calls": 0, "estimated_calls": 0, "unpriced_calls": 0,
                "tokens": 0, "api_calls": 0,
                "rate_limited": 0, "outages": 0, "free_calls": 0,
                "_lat_sum": 0.0, "_lat_count": 0,
                "_tp_sum": 0.0, "_tp_count": 0,
                "_prompt_sum": 0, "_msgs_sum": 0,
            }
        e["cost"] += record_cost
        if category == CAT_ACTUAL:
            e["actual_cost"] += record_cost
            e["actual_calls"] += 1
        elif category == CAT_ESTIMATED:
            e["estimated_cost"] += record_cost
            e["estimated_calls"] += 1
        else:
            e["unpriced_calls"] += 1
        e["tokens"] += tin + tout
        e["api_calls"] += 1
        e["_lat_sum"] += lat
        e["_lat_count"] += 1
        if tp is not None:
            e["_tp_sum"] += tp
            e["_tp_count"] += 1
        e["_prompt_sum"] += tin + read + write
        e["_msgs_sum"] += msgs
        if rl:
            e["rate_limited"] += 1
        if outage:
            e["outages"] += 1
        if free:
            e["free_calls"] += 1
    for e in agg.values():
        e["cost"] = round(e["cost"], 4)
        e["actual_cost"] = round(e["actual_cost"], 4)
        e["estimated_cost"] = round(e["estimated_cost"], 4)
        tp_c = e.pop("_tp_count")
        tp_sum = e.pop("_tp_sum")
        lat_c = e.pop("_lat_count")
        lat_sum = e.pop("_lat_sum")
        prompt_sum = e.pop("_prompt_sum")
        msgs_sum = e.pop("_msgs_sum")
        e["throughput_tok_s"] = round(tp_sum / tp_c, 4) if tp_c > 0 else 0.0
        e["avg_latency"] = round(lat_sum / lat_c, 4) if lat_c > 0 else 0.0
        e["avg_prompt_tokens"] = round(prompt_sum / e["api_calls"], 4) if e["api_calls"] > 0 else 0.0
        e["avg_request_msgs"] = round(msgs_sum / e["api_calls"], 4) if e["api_calls"] > 0 else 0.0
    return dict(sorted(agg.items()))


def _compute_providers(records: list[dict]) -> dict:
    """Per-provider totals keyed by provider name (sorted)."""
    return _providers_from_facts(_facts(records))


def _compute_request_matrix(records: list[dict]) -> list[dict]:
    """App × Provider × APIKey × Model request cube (pure).

    Returns a flat list of rows, one per distinct (app, provider, api_key,
    model) tuple, sorted by ``requests`` descending::

        [{"app", "provider", "api_key", "model", "requests", "errors",
          "cost", "tokens_in", "tokens_out", "latency_sum"}, ...]

    ``latency_sum`` sums ``latency_s`` over all rows of the cell (0 when
    absent, mirroring ``_extended_totals``) so clients can recompute an
    average as ``latency_sum / requests`` after filtering.

    ``api_key`` is the capture's ``key_fp`` auth fingerprint; records
    from before fingerprinting (or calls without auth) fall back to ``"--"``.
    """
    agg: dict[tuple[str, str, str, str], dict] = {}
    for r in records:
        app = r.get("app") or "unknown"
        provider = r.get("provider") or "unknown"
        api_key = r.get("key_fp") or "--"
        model = r.get("model") or "unknown"
        key = (app, provider, api_key, model)
        e = agg.setdefault(key, {
            "app": app, "provider": provider, "api_key": api_key, "model": model,
            "requests": 0, "errors": 0,
            "cost": 0.0, "tokens_in": 0, "tokens_out": 0, "latency_sum": 0.0,
        })
        e["requests"] += 1
        # Accumulate exact floats; round once below (like _compute_models).
        # Rounding per-record here drifted cell costs away from models[]
        # (e.g. 0.3835 vs 0.3840), which made the pulse $/req chart
        # disagree with the ledger.
        e["cost"] += float(r.get("cost") or 0.0)
        e["tokens_in"] += int(r.get("tokens_in") or 0)
        e["tokens_out"] += int(r.get("tokens_out") or 0)
        e["latency_sum"] += float(r.get("latency_s") or 0.0)
        if _is_error(r.get("status")):
            e["errors"] += 1
    for e in agg.values():
        e["cost"] = round(e["cost"], 4)
        e["latency_sum"] = round(e["latency_sum"], 4)
    return sorted(agg.values(), key=lambda e: (-e["requests"], e["app"], e["provider"], e["model"]))


def _new_daily_model(name: str, provider: str) -> dict:
    """Accumulator of one per-bucket model entry of ``daily[]`` (key order = output order)."""
    return {
        "name": name,
        "cost": 0.0,
        **dict.fromkeys(COST_PARTS, 0.0),
        "actual_cost": 0.0,
        "estimated_cost": 0.0,
        "actual_calls": 0,
        "estimated_calls": 0,
        "unpriced_calls": 0,
        "tokens_in": 0,
        "tokens_out": 0,
        "tokens_cache_hit": 0,
        "tokens_reasoning": 0,
        "tokens_cache_read": 0,
        "tokens_cache_write": 0,
        "api_calls": 0,
        "errors": 0,
        "errors_4xx": 0,
        "errors_5xx": 0,
        "provider": provider,
        "rate_limited": 0,
        "outages": 0,
        "free_calls": 0,
        "_lat_sum": 0.0, "_lat_count": 0,
        "_lat_vals": [],
        "_tp_sum": 0.0, "_tp_count": 0,
        "_prompt_sum": 0, "_msgs_sum": 0,
        "_slow": 0, "_meas": 0,
    }


def _group_by_bucket(facts: list[tuple], bucket: str) -> dict[str, list[tuple]]:
    """Facts grouped by bucket label, each group in record order."""
    bucket_of = _bucket_fn(bucket)
    buckets: dict[str, list[tuple]] = {}
    for f in facts:
        bk = bucket_of(f[F_DT])
        group = buckets.get(bk)
        if group is None:
            buckets[bk] = [f]
        else:
            group.append(f)
    return buckets


def _daily_from_facts(facts: list[tuple], period_name: str, now: datetime, granularity: str | None = None,
                      window: Window | None = None) -> list[dict]:
    """``_compute_daily`` over precomputed facts: zero-filled per-bucket timeline with
    per-bucket model breakdowns."""
    start, end, bucket = _get_period_bounds(period_name, now, granularity, window)
    timeline = _generate_complete_timeline(start, end, bucket)
    buckets = _group_by_bucket(facts, bucket)

    daily: list[dict] = []
    for ts in timeline:
        recs = buckets.get(ts, [])
        models_by_name: dict[str, dict] = {}
        lat_sum = 0.0
        tp_sum = 0.0
        tp_count = 0
        prompt_sum = 0
        msgs_sum = 0
        rate_limited = 0
        outages = 0
        free_calls = 0
        actual_cost = 0.0
        estimated_cost = 0.0
        actual_calls = 0
        estimated_calls = 0
        unpriced_calls = 0
        for (_r, provider, _model, name, _app, record_cost, tin, tout, hit, reas, read, write, lat, msgs,
             err, cls, rl, outage, category, free, parts, _dt, tp, meas, _incomplete) in recs:
            lat_sum += lat
            if tp is not None:
                tp_sum += tp
                tp_count += 1
            prompt = tin + read + write
            prompt_sum += prompt
            msgs_sum += msgs
            if rl:
                rate_limited += 1
            if outage:
                outages += 1
            if category == CAT_ACTUAL:
                actual_cost += record_cost
                actual_calls += 1
            elif category == CAT_ESTIMATED:
                estimated_cost += record_cost
                estimated_calls += 1
            else:
                unpriced_calls += 1
            if free:
                free_calls += 1
            e = models_by_name.get(name)
            if e is None:
                e = models_by_name[name] = _new_daily_model(name, provider)
            e["cost"] += record_cost
            e["cost_in"] += parts[0]
            e["cost_out"] += parts[1]
            e["cost_cache_read"] += parts[2]
            e["cost_cache_write"] += parts[3]
            e["cost_unsplit"] += parts[4]
            if category == CAT_ACTUAL:
                e["actual_cost"] += record_cost
                e["actual_calls"] += 1
            elif category == CAT_ESTIMATED:
                e["estimated_cost"] += record_cost
                e["estimated_calls"] += 1
            else:
                e["unpriced_calls"] += 1
            e["tokens_in"] += tin
            e["tokens_out"] += tout
            e["tokens_cache_hit"] += hit
            e["tokens_reasoning"] += reas
            e["tokens_cache_read"] += read
            e["tokens_cache_write"] += write
            e["api_calls"] += 1
            e["_lat_sum"] += lat
            e["_lat_count"] += 1
            e["_lat_vals"].append(lat)
            if tp is not None:
                e["_tp_sum"] += tp
                e["_tp_count"] += 1
            e["_prompt_sum"] += prompt
            e["_msgs_sum"] += msgs
            if meas:
                e["_meas"] += 1
                if lat > 15.0:
                    e["_slow"] += 1
            if rl:
                e["rate_limited"] += 1
            if outage:
                e["outages"] += 1
            if free:
                e["free_calls"] += 1
            if err:
                e["errors"] += 1
                if cls == "4xx":
                    e["errors_4xx"] += 1
                else:
                    e["errors_5xx"] += 1
        lat_count = len(recs)
        for e in models_by_name.values():
            e["cost"] = round(e["cost"], 4)
            for k in COST_PARTS:
                e[k] = round(e[k], 6)
            e["actual_cost"] = round(e["actual_cost"], 4)
            e["estimated_cost"] = round(e["estimated_cost"], 4)
            tp_c = e.pop("_tp_count")
            e["throughput_tok_s"] = round(e.pop("_tp_sum") / tp_c, 4) if tp_c > 0 else 0.0
            lat_c = e.pop("_lat_count")
            e["avg_latency"] = round(e.pop("_lat_sum") / lat_c, 4) if lat_c > 0 else 0.0
            e["p95_latency"] = round(_percentile(sorted(e["_lat_vals"]), 0.95), 4) if e["_lat_vals"] else 0.0
            e["avg_prompt_tokens"] = round(e.pop("_prompt_sum") / e["api_calls"], 4) if e["api_calls"] > 0 else 0.0
            e["avg_request_msgs"] = round(e.pop("_msgs_sum") / e["api_calls"], 4) if e["api_calls"] > 0 else 0.0
            _meas = e.pop("_meas")
            e["measurable"] = _meas
            e["slow_rate"] = round(e.pop("_slow") / _meas, 4) if _meas > 0 else 0.0
        daily.append({
            "ts": ts,
            "cost": round(sum([f[F_COST] for f in recs]), 4),
            **_parts_sums(recs),
            "actual_cost": round(actual_cost, 4),
            "estimated_cost": round(estimated_cost, 4),
            "actual_calls": actual_calls,
            "estimated_calls": estimated_calls,
            "unpriced_calls": unpriced_calls,
            "tokens_in": sum([f[F_TIN] for f in recs]),
            "tokens_out": sum([f[F_TOUT] for f in recs]),
            "tokens_cache_hit": sum([f[F_HIT] for f in recs]),
            "tokens_reasoning": sum([f[F_REAS] for f in recs]),
            "tokens_cache_read": sum([f[F_READ] for f in recs]),
            "tokens_cache_write": sum([f[F_WRITE] for f in recs]),
            "api_calls": lat_count,
            "errors": sum(1 for f in recs if f[F_ERR]),
            "errors_4xx": sum(1 for f in recs if f[F_CLS] == "4xx"),
            "errors_5xx": sum(1 for f in recs if f[F_CLS] == "5xx"),
            "rate_limited": rate_limited,
            "outages": outages,
            "free_calls": free_calls,
            "avg_latency": round(lat_sum / lat_count, 4) if lat_count > 0 else 0.0,
            "latency_sum_s": round(lat_sum, 4),
            "latency_count": lat_count,
            "throughput_tok_s": round(tp_sum / tp_count, 4) if tp_count > 0 else 0.0,
            "throughput_sum_tok_s": round(tp_sum, 4),
            "throughput_count": tp_count,
            "avg_prompt_tokens": round(prompt_sum / lat_count, 4) if lat_count > 0 else 0.0,
            "avg_request_msgs": round(msgs_sum / lat_count, 4) if lat_count > 0 else 0.0,
            "models": sorted(models_by_name.values(), key=lambda e: (-e["cost"], e["name"])),
        })
    return daily


def _compute_daily(records: list[dict], period_name: str, now: datetime, granularity: str | None = None,
                   window: Window | None = None) -> list[dict]:
    """Zero-filled per-bucket timeline with per-bucket model breakdowns."""
    return _daily_from_facts(_facts(records), period_name, now, granularity, window)


def _previous_daily_slim(records: list[dict], period_name: str, now: datetime, granularity: str | None = None,
                         window: Window | None = None) -> list[dict]:
    """Reference timeline reduced to what the burn-up chart reads: per bucket only
    ``ts``, ``cost`` and ``api_calls`` (same values and rounding as ``_compute_daily``).
    Skips the per-model breakdown of the full timeline."""
    start, end, bucket = _get_period_bounds(period_name, now, granularity, window)
    timeline = _generate_complete_timeline(start, end, bucket)
    bucket_of = _bucket_fn(bucket)
    costs: dict[str, list[float]] = {}
    for r in records:
        bk = bucket_of(_rec_dt(r))
        group = costs.get(bk)
        if group is None:
            costs[bk] = [float(r.get("cost") or 0.0)]
        else:
            group.append(float(r.get("cost") or 0.0))
    return [
        {"ts": ts, "cost": round(sum(costs.get(ts, ())), 4), "api_calls": len(costs.get(ts, ()))}
        for ts in timeline
    ]


def _compute_top_requests(records: list[dict], limit: int = 50) -> list[dict]:
    """Most expensive single calls in a period, cost desc (cost page).

    One row per record (no prompt text ever)::

        [{"ts", "app", "provider", "model", "status", "tokens_in",
          "tokens_out", "latency_s", "cost"}, ...]

    Only records with cost > 0 are eligible; capped at *limit*.
    """
    ranked = heapq.nsmallest(  # same order as a full stable sort, rows built for the winners only
        limit,
        ((-round(cost, 6), r.get("ts") or "", i, r) for i, r in enumerate(records)
         if (cost := float(r.get("cost") or 0.0)) > 0),
        key=lambda t: t[:3],
    )
    return [
        {
            "ts": r.get("ts"),
            "app": r.get("app") or "unknown",
            "provider": r.get("provider") or "unknown",
            "model": r.get("model") or "unknown",
            "status": r.get("status"),
            "tokens_in": int(r.get("tokens_in") or 0),
            "tokens_out": int(r.get("tokens_out") or 0),
            "latency_s": round(float(r.get("latency_s") or 0.0), 3),
            "cost": -neg_cost,
        }
        for neg_cost, _ts, _i, r in ranked
    ]


_prev_cache: dict = {}  # (period, comparison bounds, cache_key) -> previous_period dict


def _comparison_timestamp(value: datetime | None) -> str | None:
    """Format an exclusive comparison boundary as an inspectable UTC instant."""
    return value.isoformat(timespec="seconds") + "Z" if value is not None else None


def _compute_previous_period(records: list[dict], period_name: str, now: datetime,
                             window: Window | None = None, cache_key: object = None) -> dict:
    """Totals for the comparison window immediately before the selected period.

    Calendar offset zero compares the same elapsed UTC duration from the
    previous calendar start. Historical calendar offsets compare two complete
    calendar periods. Rolling windows retain their existing equal-length
    comparison.

    With a *cache_key* (filters + the store generation from the server) the result
    is memoised per request-invariant key. Rolling: ``now`` is ceiled to
    min(60s, period/120) so the key is stable across polls, which shifts the
    baseline window by at most that much. Calendar: both comparison bounds
    are in the key, including the moving end of the elapsed reference. No key
    -> always recomputed.
    """
    if cache_key is not None:
        if window is not None:
            key = (period_name, window, cache_key)
        else:
            start0, _, _ = _get_period_bounds(period_name, now)
            step = max(1, min(60, int((now - start0).total_seconds() // 120)))
            epoch = int(now.replace(tzinfo=timezone.utc).timestamp())
            now = datetime.fromtimestamp(-(-epoch // step) * step, timezone.utc).replace(tzinfo=None)
            key = (period_name, now, cache_key)
        hit = _prev_cache.get(key)
        if hit is not None:
            return dict(hit)
        if len(_prev_cache) >= 64:
            _prev_cache.clear()
        _prev_cache[key] = result = _compute_previous_period(records, period_name, now, window)
        return dict(result)
    start, _, _ = _get_period_bounds(period_name, now, None, window)
    comparison = None
    if window is not None:
        prev_start = window[2]
        if window[1] == now:
            elapsed = window[1] - window[0]
            prev_end = prev_start + elapsed
            if prev_end <= start:
                comparison = {
                    "mode": "elapsed",
                    "current_start": _comparison_timestamp(start),
                    "current_end": _comparison_timestamp(window[1]),
                    "reference_start": _comparison_timestamp(prev_start),
                    "reference_end": _comparison_timestamp(prev_end),
                }
            else:
                # Do not extend a short prior calendar window into the current
                # one (e.g. February vs March, or a DST-shortened day/week).
                comparison = {
                    "mode": "unavailable",
                    "reason": "previous_calendar_period_too_short",
                    "current_start": _comparison_timestamp(start),
                    "current_end": _comparison_timestamp(window[1]),
                    "reference_start": _comparison_timestamp(prev_start),
                    "reference_end": None,
                }
                prev_start = start
        else:
            comparison = {
                "mode": "calendar",
                "current_start": _comparison_timestamp(start),
                "current_end": _comparison_timestamp(window[1]),
                "reference_start": _comparison_timestamp(prev_start),
                "reference_end": _comparison_timestamp(start),
            }
    else:
        prev_start = start - (now - start)
    if comparison is not None and comparison["mode"] == "elapsed":
        prev_end_dt = window[2] + (window[1] - window[0])
        prev_records = [r for r in records if prev_start <= (r.get("_dt") or _rec_dt(r)) < prev_end_dt]
    else:
        prev_records = [r for r in records if prev_start <= (r.get("_dt") or _rec_dt(r)) < start]
    pf = _facts(prev_records)
    tokens_in = sum([f[F_TIN] for f in pf])
    cache = sum([f[F_HIT] for f in pf])
    cache_read = sum([f[F_READ] for f in pf])
    cache_write = sum([f[F_WRITE] for f in pf])
    ext = _ext_from_facts(pf)
    result = {
        "total_cost": round(sum([f[F_COST] for f in pf]), 4),
        "total_tokens": sum([f[F_TIN] + f[F_TOUT] for f in pf]),
        "tokens_in": tokens_in,
        "tokens_out": sum([f[F_TOUT] for f in pf]),
        "api_calls": len(prev_records),
        "errors": sum(1 for f in pf if f[F_ERR]),
        "cache_hit_rate": _cache_hit_rate(tokens_in, cache, cache_read, cache_write),
        "rate_limited": ext["rate_limited"],
        "outages": ext["outages"],
        "free_calls": ext["free_calls"],
        "avg_latency": ext["avg_latency"],
        "avg_prompt_tokens": ext["avg_prompt_tokens"],
        "throughput_tok_s": ext["throughput_tok_s"],
        "estimated_cost": round(sum([f[F_COST] for f in pf if f[F_CAT] == CAT_ESTIMATED]), 4),
    }
    if comparison is not None:
        result["comparison"] = comparison
    return result


def _compute_activity_heatmap(records: list[dict]) -> list[list[int]]:
    """7x24 matrix of request counts by weekday and hour (display timezone, config.TIMEZONE).

    [weekday][hour], weekday 0=Monday per datetime.weekday(). Converts each
    record's ts to config.TIMEZONE — never raw UTC hour, per
    the AGENTS.md timezone convention (frontend renders the same zone).
    """
    heatmap = [[0 for _ in range(24)] for _ in range(7)]
    tz = ZoneInfo(TIMEZONE)
    for r in records:
        ts_str = r.get("ts")
        if not ts_str:
            continue
        dt_local = _rec_dt(r).replace(tzinfo=timezone.utc).astimezone(tz)
        heatmap[dt_local.weekday()][dt_local.hour] += 1
    return heatmap


def _scorecard_from_facts(facts: list[tuple]) -> dict:
    """``_app_scorecard`` over precomputed facts."""
    latencies = sorted([f[F_LAT] for f in facts if f[F_MEAS]])
    speeds = sorted([f[F_TP] for f in facts if f[F_MEAS] and f[F_TOUT] > 0])
    incomplete = sum(1 for f in facts if f[F_INCOMP])
    return {
        "measurable": len(latencies),
        "lat_avg_ms": round(sum(latencies) / len(latencies) * 1000, 2) if latencies else None,
        "lat_p95_ms": round(_percentile(latencies, 0.95) * 1000, 2) if latencies else None,
        "tps_median": round(_percentile(speeds, 0.5), 4) if speeds else None,
        "slow_rate": round(sum(lat > 15 for lat in latencies) / len(latencies), 4) if latencies else None,
        "incomplete_calls": incomplete,
    }


def _app_scorecard(records: list[dict]) -> dict:
    """Success-only speed metrics for an app, computed from its individual calls."""
    return _scorecard_from_facts(_facts(records))


SERIES_COLS: tuple[str, ...] = (
    "ts", "app", "provider", "model", "api_calls", "errors", "cost",
    "tokens_in", "tokens_out", "tokens_cache_read", "tokens_cache_hit",
    "tokens_cache_write", "tokens_reasoning", "latency_sum_s", "latency_count",
    "reasoning_calls", "tokens_out_reporting", "stop_known", "stop_cut", "stop_refusal",
    "break_calls", "break_resent", "break_extra",
)


RATES_COLS: tuple[str, ...] = (
    "ts", "provider", "model", "rate_in", "rate_out", "rate_cache_read", "rate_cache_write", "weight",
)


#: ``rate_for`` results by call arguments, kept across requests (the same calls are re-read by each one):
#: ``[price state, {args: rate}]``, emptied when the price state (price cache file, overrides file) moves.
_rate_memo: list = [None, {}]
_RATE_MEMO_MAX = 500_000


def _rate_memo_for_state() -> dict:
    from monitok import pricing
    pricing.load_overrides()
    state = (autopricing.cache_key(), pricing._ov_cache and pricing._ov_cache[0])
    if _rate_memo[0] != state:
        _rate_memo[:] = [state, {}]
    return _rate_memo[1]


def _rates_from_facts(facts: list[tuple], bucket: str) -> dict:
    """List rates in force per (bucket, provider, model): ``{"cols": [...RATES_COLS], "rows": [...]}``.

    ``rate_for`` needs the *bare* model (``F_MODEL``), the call's own timestamp
    and its own prompt size (``prompt_size``: uncached in + cache read + cache
    write): the OpenRouter/Nous dated cache is keyed on the
    bare id, and peak/off-peak, prompt-size tiers and an override's
    ``effective_from`` all flip inside one bucket. A bucket therefore carries
    the    token-weighted mean of its calls' rates, ``weight`` = tokens in + out +
    cache read + cache write, not the rate of the bucket's first hour. A bucket
    whose calls carry no tokens at all (a 429, say) falls back to their plain
    mean: the rate in force is still a fact, $0 would be a lie. Calls with no
    rate (an unpriced model) contribute nothing: a pair with no priced call
    gets no row, and a pair mixing priced and unpriced calls averages only the
    priced ones, so ``weight`` means "the tokens behind this rate", not "all
    tokens of the bucket". The row's ``model`` is the prefixed name the series
    uses (``F_NAME``), so a consumer joins both tables on ts+provider+model.
    """
    bucket_of = _bucket_fn(bucket)
    memo = _rate_memo_for_state()
    acc: dict[tuple[str, str, str], list] = {}
    for f in facts:
        dt = f[F_DT]
        if dt is None:
            continue
        args = (f[F_MODEL], f[F_PROV], f[F_REC].get("ts"), prompt_size(f[F_TIN], f[F_HIT] + f[F_READ], f[F_WRITE]))
        rate = memo.get(args, memo)
        if rate is memo:
            if len(memo) >= _RATE_MEMO_MAX:
                memo.clear()
            rate = memo[args] = rate_for(*args)
        if rate is None:
            continue
        weight = f[F_TIN] + f[F_TOUT] + f[F_READ] + f[F_WRITE]
        key = (bucket_of(dt), f[F_PROV], f[F_NAME])
        e = acc.get(key)
        if e is None:  # 4 weighted sums, weight, 4 plain sums, count
            e = acc[key] = [0.0, 0.0, 0.0, 0.0, 0, 0.0, 0.0, 0.0, 0.0, 0]
        for k in range(4):
            e[k] += rate[k] * weight
            e[5 + k] += rate[k]
        e[4] += weight
        e[9] += 1
    rows = []
    for key in sorted(acc):
        e = acc[key]
        weight, count = e[4], e[9]
        if weight:  # token-weighted mean over the bucket
            rates = [round(e[k] / weight, 6) for k in range(4)]
        else:  # token-less calls only (a 429): plain mean, the rate in force is still a fact
            rates = [round(e[5 + k] / count, 6) for k in range(4)]
        rows.append([key[0], key[1], key[2], *rates, weight])
    return {"cols": list(RATES_COLS), "rows": rows}


def _compute_rates(records: list[dict], bucket: str) -> dict:
    """``_rates_from_facts`` over records (public wrapper, mirroring ``_compute_series``)."""
    return _rates_from_facts(_facts(records), bucket)


def _series_break(r: dict) -> tuple[int, float] | None:
    """``(resent, extra_cost)`` when *r* is a ``partial`` or ``miss`` cache break (same rule as
    ``cache_breaks``; ``new`` and unbroken calls give None). A missing rate counts as 0 extra."""
    try:
        if int(r.get("status")) >= 400:
            return None
    except (TypeError, ValueError):
        pass
    tin = int(r.get("tokens_in") or 0)
    read = int(r.get("tokens_cache_read") or 0)
    hit = int(r.get("tokens_cache_hit") or 0)
    write = int(r.get("tokens_cache_write") or 0)
    prompt = tin + read + write
    if prompt <= 0 or (read + hit) / prompt >= CACHE_BREAK_SHARE:
        return None
    if read == 0 and int(r.get("request_msgs") or 0) <= CACHE_BREAK_NEW_MSGS:
        return None
    rate = rate_for(r.get("model") or "unknown", r.get("provider") or "unknown", r.get("ts"), prompt)
    extra = 0.0
    if rate is not None:
        extra = round(((write * rate[3] + tin * rate[0]) - (write + tin) * rate[2]) / 1e6, 6)
    return tin + write, extra


def _series_from_facts(facts: list[tuple], bucket: str) -> dict:
    """``_compute_series`` over precomputed facts."""
    bucket_of = _bucket_fn(bucket)
    acc: dict[tuple[str, str, str, str], list] = {}
    for (_r, provider, _model, name, app, cost, tin, tout, hit, reas, read, write, lat, _msgs,
         err, _cls, _rl, _outage, _cat, _free, _parts, dt, _tp, _meas, _incomplete) in facts:
        key = (bucket_of(dt), app, provider, name)
        e = acc.get(key)
        if e is None:
            e = acc[key] = [0, 0, 0.0, 0, 0, 0, 0, 0, 0, 0.0, 0, 0, 0, 0, 0, 0, 0, 0, 0.0]
        e[0] += 1
        if err:
            e[1] += 1
        e[2] += cost
        e[3] += tin
        e[4] += tout
        e[5] += read
        e[6] += hit
        e[7] += write
        e[8] += reas
        e[9] += lat
        e[10] += 1
        if reas > 0 or _r.get("reasoning_reported"):
            e[11] += 1
            e[12] += tout
        if not err and _r.get("stop_class") and 200 <= (_r.get("status") or 0) < 300:
            e[13] += 1
            if _r["stop_class"] == "cut":
                e[14] += 1
            elif _r["stop_class"] == "refusal":
                e[15] += 1
        brk = _series_break(_r)
        if brk is not None:
            e[16] += 1
            e[17] += brk[0]
            e[18] += brk[1]
    rows = []
    for key in sorted(acc):
        e = acc[key]
        e[2] = round(e[2], 6)
        e[18] = round(e[18], 6)
        e[9] = round(e[9], 4)
        rows.append([*key, *e])
    return {"cols": list(SERIES_COLS), "rows": rows}


STOP_CLASSES = ("end", "cut", "tool", "refusal", "other")


def _empty_stops() -> dict:
    return {"ok_calls": 0, "known": 0, "unknown": 0, "by_class": dict.fromkeys(STOP_CLASSES, 0),
            "models": [], "errors": 0, "error_types": {}, "error_types_unknown": 0, "by_status_type": {}}


def _stops_from_facts(facts: list[tuple]) -> dict:
    """Stop classes of the successful calls and error types of the failed ones (additive counters).

    ``known`` = successful (2xx) calls that carry a ``stop_class``; ``unknown`` = the other successful
    calls (captured before the capture kept it), left out of every share. ``models`` = one row per
    (provider, model) with the counts per class. ``error_types`` counts the failed calls by raw
    ``error_type`` (``unknown`` when absent) and ``by_status_type`` splits them by HTTP status.
    """
    out = _empty_stops()
    by_class = out["by_class"]
    models: dict[tuple[str, str], dict] = {}
    types: dict[str, int] = {}
    by_status: dict[int, dict[str, int]] = {}
    for f in facts:
        r = f[0]
        if f[F_ERR]:
            out["errors"] += 1
            t = r.get("error_type") or "unknown"
            types[t] = types.get(t, 0) + 1
            st = by_status.setdefault(int(r.get("status") or 0), {})
            st[t] = st.get(t, 0) + 1
            continue
        status = r.get("status") or 0
        if not 200 <= status < 300:
            continue
        out["ok_calls"] += 1
        cls = r.get("stop_class")
        if not cls:
            out["unknown"] += 1
            continue
        out["known"] += 1
        by_class[cls] = by_class.get(cls, 0) + 1
        m = models.get((f[1], f[3]))
        if m is None:
            m = models[(f[1], f[3])] = {"name": f[3], "provider": f[1], "known": 0, **dict.fromkeys(STOP_CLASSES, 0)}
        m["known"] += 1
        m[cls] = m.get(cls, 0) + 1
    out["models"] = sorted(models.values(), key=lambda m: (-(m["cut"] + m["refusal"]), -m["known"], m["name"]))
    out["error_types"] = dict(sorted((k, v) for k, v in types.items() if k != "unknown"))
    out["error_types_unknown"] = types.get("unknown", 0)
    out["by_status_type"] = {s: dict(sorted(t.items())) for s, t in sorted(by_status.items())}
    return out


def _compute_series(records: list[dict], bucket: str) -> dict:
    """Additive series table: one row per non-empty (bucket, app, provider, model).

    Returns {"cols": [...SERIES_COLS], "rows": [[...], ...]}. Every column after
    ``model`` is a plain sum, so a consumer can regroup rows by any key (and the
    presenter can merge buckets) without losing exactness; means are rebuilt from
    the sums (``latency_sum_s / latency_count``). ``model`` is the prefixed name
    used by ``daily[].models[].name``. Rows are sorted by (ts, app, provider, model).
    """
    return _series_from_facts(_facts(records), bucket)


def _apps_from_facts(facts: list[tuple]) -> dict:
    """``_compute_apps`` over precomputed facts."""
    by_app: dict[str, list[tuple]] = {}
    for f in facts:
        group = by_app.get(f[F_APP])
        if group is None:
            by_app[f[F_APP]] = [f]
        else:
            group.append(f)
    return {
        app: {
            "totals": _totals_from_facts(app_facts),
            "scorecard": _scorecard_from_facts(app_facts),
            "models": _models_from_facts(app_facts),
            "providers": _providers_from_facts(app_facts),
        }
        for app, app_facts in sorted(by_app.items())
    }


def _compute_apps(records: list[dict]) -> dict:
    """Per-app breakdown keyed by app name (pure).

    Returns {app: {totals, scorecard, models[], providers{}}} — the same shapes
    as the period-level aggregates but restricted to each app's records.
    Feeds the frontend app filter so an app selection recomputes exact
    per-app numbers everywhere (tables, charts, donuts) instead of just
    hiding shared models/providers. The per-app timeline is the ``series``
    table (``_compute_series``), not a copy of ``daily`` per app.
    """
    return _apps_from_facts(_facts(records))


def _compute_period(records: list[dict], period_name: str, now: datetime, granularity: str | None = None,
                    window: Window | None = None, prev_cache_key: object = None) -> dict:
    """Aggregate one period into the API shape:

    {totals, daily[], models[], providers{}, sparklines, previous_period, series, rates}

    The per-app timeline is the ``series`` table (``_compute_series``) and the
    per-bucket list rates are the ``rates`` table; ``previous_daily`` carries only
    ``ts``, ``cost`` and ``api_calls`` per bucket.

    The pricing overrides file is checked once for the whole computation, not once
    per record (``pricing.overrides_snapshot``).
    """
    with overrides_snapshot():
        return _compute_period_body(records, period_name, now, granularity, window, prev_cache_key)


def _compute_period_body(records: list[dict], period_name: str, now: datetime, granularity: str | None,
                         window: Window | None, prev_cache_key: object) -> dict:
    start, _, bucket = _get_period_bounds(period_name, now, granularity, window)
    if window is not None:
        reference_start = window[2]
        if window[1] == now:
            reference_end = reference_start + (window[1] - window[0])
            if reference_end > start:
                reference_start = reference_end = start
        else:
            reference_end = start
    else:
        reference_start = start - (now - start)
        reference_end = start
    # One pass: split the window and its comparison window (each keeps record order).
    period_end = window[1] if window is not None else None
    period_records: list[dict] = []
    reference_records: list[dict] = []
    for r in records:
        dt = r.get("_dt") or _rec_dt(r)
        if dt >= start:
            if period_end is None or dt < period_end:
                period_records.append(r)
        if reference_start <= dt < reference_end:
            reference_records.append(r)
    reference_daily = []
    if reference_records:
        reference_window = (reference_start, reference_end, reference_start - (reference_end - reference_start))
        reference_daily = _previous_daily_slim(
            reference_records, period_name, now, granularity, reference_window)
    if not period_records:
        return {
            "totals": {
                "cost": 0.0,
                **dict.fromkeys(COST_PARTS, 0.0),
                "actual_cost": 0.0, "estimated_cost": 0.0,
                "actual_calls": 0, "estimated_calls": 0,
                "tokens_in": 0, "tokens_out": 0,
                "tokens_cache_hit": 0, "tokens_reasoning": 0,
                "reasoning_calls": 0, "tokens_out_reporting": 0,
                "tokens_cache_read": 0, "tokens_cache_write": 0,
                "api_calls": 0, "errors": 0,
                "error_rate": 0.0, "cache_hit_rate": 0.0,
                "rate_limited": 0, "outages": 0, "free_calls": 0, "free_rate": 0.0,
                "avg_latency": 0.0, "p95_latency": 0.0, "throughput_tok_s": 0.0,
                "avg_prompt_tokens": 0.0, "avg_request_msgs": 0.0,
                "unpriced_calls": 0,
            },
            "daily": [],
            "previous_daily": reference_daily,
            "models": [],
            "providers": {},
            "request_matrix": [],
            "top_requests": [],
            "apps": {},
            "series": {"cols": list(SERIES_COLS), "rows": []},
            "rates": {"cols": list(RATES_COLS), "rows": []},
            "stops": _empty_stops(),
            "error_breakdown": {
                "by_status": {}, "by_status_class": {"4xx": 0, "5xx": 0},
                "by_provider": {}, "by_provider_status": {}, "by_app": {},
                "top_provider_app": [], "reliability": {},
            },
            "sparklines": {"cost": [], "requests": [], "tokens": [], "cache_rate": []},
            # Zero baseline in the full shape (same keys as a populated period).
            "previous_period": _compute_previous_period([], period_name, now, window),
            "activity_heatmap": [[0 for _ in range(24)] for _ in range(7)],
        }
    facts = _facts(period_records)  # derived once, shared by every aggregate below
    return {
        "totals": _totals_from_facts(facts),
        "daily": _daily_from_facts(facts, period_name, now, granularity, window),
        "previous_daily": reference_daily,
        "models": _models_from_facts(facts),
        "providers": _providers_from_facts(facts),
        "request_matrix": _compute_request_matrix(period_records),
        "top_requests": _compute_top_requests(period_records),
        "apps": _apps_from_facts(facts),
        "series": _series_from_facts(facts, bucket),
        "rates": _rates_from_facts(facts, bucket),
        "stops": _stops_from_facts(facts),
        "error_breakdown": _compute_error_breakdown(period_records),
        "sparklines": _sparklines_from_facts(facts, bucket),
        "previous_period": _compute_previous_period(records, period_name, now, window, prev_cache_key),
        "activity_heatmap": _compute_activity_heatmap(period_records),
    }


def compute_buckets(records: list[dict], now: datetime | None = None, granularity: str | dict[str, str] | None = None) -> dict:
    """Pure: bucket records into every configured period.

    Returns {period_name: period_dict} for month, week, day, h3, h1.
    """
    if now is None:
        now = datetime.now(timezone.utc).replace(tzinfo=None)
    if isinstance(granularity, str):
        granularity = {p: granularity for p in PERIODS}
    gmap = granularity or {}
    return {p: _compute_period(records, p, now, gmap.get(p)) for p in PERIODS}


class Aggregator:
    """Incremental aggregator over MITM unified records.

    The instance keeps its own copy of the records (empty when none are given):
    feed new batches via ``bucket()`` and the whole result is recomputed each
    time, so idle timelines extend to now.
    """

    def __init__(self, records: list[dict] | None = None) -> None:
        self._store = list(records or [])

    def bucket(self, records: list[dict] | None = None) -> dict:
        """Add records (optional) and compute all periods.

        Returns {period_name: {...}} with keys month, week, day, h3, h1.
        """
        if records:
            self._store.extend(records)
        return compute_buckets(self._store)
