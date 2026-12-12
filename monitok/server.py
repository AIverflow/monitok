"""Monitok — HTTP server.

Serves on ``config.PORT`` (8487):

- ``GET /api/mitm-dashboard?period=day``  → JSON (presenter.to_api_response)
- ``GET /`` and ``GET /index.html``        → the dashboard HTML
- any other existing file under the package dir → static assets

Pattern copied from hermes-analytics server.py: stdlib ``http.server``
(HTTPServer + BaseHTTPRequestHandler — fastapi/uvicorn are NOT installed on
this machine), a quiet ``log_message``, class-level
cursor state for incremental parsing, and graceful SIGINT/SIGTERM shutdown.

Log ingestion: the ``LOG_DIR`` day files are indexed into SQLite (``store.ingest``, its own per-day
cursors) at boot and again at the start of every ``/api/*`` GET; each request then reads its window
from the index (``_records_from`` -> ``store.records_since``). No record is kept in memory between requests.
"""

from __future__ import annotations

import bisect
import hashlib
import json
import os
import posixpath
import re
import signal
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from monitok import __version__, config
from monitok.aggregator import (
    _prefixed_name, _compute_period, PERIOD_BUCKETS,
    calendar_window, custom_window,
)
from monitok import aggregator, autopricing, logfiles, pricing, store
from monitok.presenter import resample_limit_points, to_api_response

#: Resolved at import time; env vars let tests isolate from the real store.
LOG_DIR = config.LOG_DIR
PORT = config.PORT
HOST = "127.0.0.1"  # local-only tool
#: Root of every URL the browser can load: only this folder is served, never the .py files.
WEB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")

#: Response cache of ``/api/mitm-dashboard`` and ``/api/prices``: a body is reused for
#: this many seconds (env ``MONITOK_RESPONSE_CACHE_S``, 0 = off) even when new records have
#: arrived, so a page change or a second tab does not recompute the same period.
RESPONSE_CACHE_TTL = config.RESPONSE_CACHE_S
DEBUG_JSON = config.DEBUG_JSON  # pretty-printed JSON replies
RESPONSE_CACHE_MAX = 32  # entries; the oldest is dropped first
#: Time source of the cache (monotonic seconds); tests replace it to move time without sleeping.
_clock = time.monotonic
#: ``path?query`` -> (stored_at, body, etag). Single-process, not thread-safe like the rest.
_response_cache: dict[str, tuple[float, bytes, str]] = {}


def clear_response_cache() -> None:
    """Drop every cached response (an override changed, so prices and costs moved)."""
    _response_cache.clear()


def _cache_lookup(key: str) -> tuple[bytes, str] | None:
    """Body and ETag cached under *key* when younger than ``RESPONSE_CACHE_TTL``, else None."""
    hit = _response_cache.get(key)
    if hit is None:
        return None
    if _clock() - hit[0] >= RESPONSE_CACHE_TTL:
        del _response_cache[key]
        return None
    return hit[1], hit[2]


def _cache_store(key: str, body: bytes, etag: str) -> None:
    """Keep a 200 response; expired entries go first, then the oldest, past ``RESPONSE_CACHE_MAX``."""
    if RESPONSE_CACHE_TTL <= 0:
        return
    now = _clock()
    for k in [k for k, v in _response_cache.items() if now - v[0] >= RESPONSE_CACHE_TTL]:
        del _response_cache[k]
    _response_cache.pop(key, None)
    while len(_response_cache) >= RESPONSE_CACHE_MAX:
        del _response_cache[next(iter(_response_cache))]
    _response_cache[key] = (now, body, etag)


_CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
}


def _csv_set(values: list[str] | None) -> set[str] | None:
    """Parse a repeated/comma-separated query param into a set.

    Returns ``None`` when the param is absent (= no filtering, all data),
    mirroring the frontend's ``null`` = all-active pill state. A param that is
    present but empty (``providers=``, ``providers=,``) gives an EMPTY set:
    "none selected", which matches no record. The caller must parse with
    ``keep_blank_values=True`` or blank values never reach this function.
    """
    if values is None:
        return None
    return {v.strip() for part in values for v in part.split(",") if v.strip()}


def _fkey(f: set[str] | None) -> tuple | None:
    """Hashable filter-set key for aggregator.previous_period memoisation."""
    return tuple(sorted(f)) if f is not None else None


def _colors_js() -> str:
    """JS constants for the ``/*__DASHBOARD_COLORS__*/`` placeholder (config.py is the only source)."""
    return (
        "const MODEL_COLORS = %s;\n"
        "const PROVIDER_COLORS = %s;\n"
        "const APP_COLORS = %s;\n"
        "const COLOR_PALETTE = %s;\n"
        "const DEFAULT_COLOR = %s;\n"
        "const DASHBOARD_EDITION = %s;\n"
        "const DASHBOARD_TZ = %s;\n"
        "const DASHBOARD_DATE_FORMAT = %s;"
        % (
            json.dumps(config.MODEL_COLORS, indent=2),
            json.dumps(config.PROVIDER_COLORS, indent=2),
            json.dumps(config.APP_COLORS, indent=2),
            json.dumps(config.COLOR_PALETTE, indent=2),
            json.dumps(config.DEFAULT_COLOR),
            json.dumps(config.EDITION),
            json.dumps(config.TIMEZONE),
            json.dumps(config.DATE_FORMAT),
        )
    )


#: Widest window read so far by the request being served: ``(store generation, start, records)``. A later
#: read of the same request that starts no earlier (rate gaps: 30 days, limit alerts: 7 days) is cut from
#: it instead of read again. Dropped at the end of every request (``_end_request``): no record outlives it.
_window_memo: tuple | None = None


def _malloc_trim() -> Callable[[], object] | None:
    """glibc ``malloc_trim(0)``, None elsewhere (no glibc, or ctypes unusable)."""
    try:
        import ctypes
        import ctypes.util

        libc = ctypes.CDLL(ctypes.util.find_library("c") or "libc.so.6")
        trim = libc.malloc_trim
    except (OSError, AttributeError, ImportError):
        return None
    return lambda: trim(0)


#: A request that read a window frees its records at the end, but glibc keeps the freed heap (each
#: request runs in its own thread, so its own malloc arena): without a trim the process stays at the
#: peak of the biggest window ever served. One trim costs a few ms.
_TRIM = _malloc_trim()


def _end_request() -> None:
    global _window_memo
    read = _window_memo is not None
    _window_memo = None
    if read and _TRIM is not None:
        _TRIM()


def _records_from(start: datetime) -> list[dict]:
    """Records with ``ts >= start`` (naive UTC), ordered by (ts_epoch, day, seq): the one entry point
    for every window read, from the SQLite index (``store.records_since``)."""
    global _window_memo
    gen = store.generation()
    memo = _window_memo
    if memo is not None and memo[0] == gen and memo[1] <= start:
        recs = memo[2]
        return recs[bisect.bisect_left(recs, start, key=aggregator._rec_dt):]
    recs = store.records_since(start)
    _window_memo = (gen, start, recs)
    return recs


#: Wide rolling reads (rate gaps: 30 days, limit alerts: 7 days) keep only a few rows; the SQL-filtered rows
#: are memoised per reader: ``name -> (store.generation(), start, records)``. *start* is floored to the UTC
#: hour so the memo serves every request of that hour; each reader then bisects to its exact bound, so the
#: answer is the one an unfiltered read would give.
_wide_memo: dict[str, tuple[int, datetime, list[dict]]] = {}


def _wide_records(name: str, since: datetime, where: str, params: tuple = ()) -> list[dict]:
    """Records with ``ts >= since`` matching the SQL *where* (``store.records_where``), memoised as above."""
    gen = store.generation()
    memo = _wide_memo.get(name)
    if memo is None or memo[0] != gen or memo[1] > since or memo[1] < since - timedelta(hours=1):
        start = since.replace(minute=0, second=0, microsecond=0)
        memo = _wide_memo[name] = (gen, start, store.records_where(start, where, params))
    recs = memo[2]
    return recs[bisect.bisect_left(recs, since, key=aggregator._rec_dt):]


#: ``cost_breakdown`` results of the rate-gap rows, by call arguments; valid for one price state
#: ``(autopricing.cache_key(), overrides file signature)``: ``[state, {args: result}]``.
_breakdown_memo: list = [None, {}]
_BREAKDOWN_MEMO_MAX = 200_000


def _memo_breakdown(*args):
    memo = _breakdown_memo[1]
    hit = memo.get(args)
    if hit is None:
        if len(memo) >= _BREAKDOWN_MEMO_MAX:
            memo.clear()
        hit = memo[args] = aggregator.cost_breakdown(*args)
    return hit


def rate_gap_status() -> dict:
    """``pricing_status.rate_gaps``: rolling-window gaps between our rate and the reported cost.
    Our cost of each row is memoised while the price tables and the overrides stay the same, so a
    request re-prices only the rows new since the last one."""
    since = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=config.PRICE_GAP_DAYS)
    recs = _wide_records("rate_gaps", since, store.WHERE_ACTUAL_COST)
    with pricing.overrides_snapshot():
        state = (autopricing.cache_key(), pricing._ov_cache and pricing._ov_cache[0])
        if _breakdown_memo[0] != state:
            _breakdown_memo[:] = [state, {}]
        rows = aggregator.rate_gaps(recs, since, _memo_breakdown)
    for row in rows:
        gap = row["gap_pct"]
        row["alert"] = (gap is not None and row["calls"] >= config.PRICE_GAP_MIN_CALLS
                        and abs(gap) > config.PRICE_GAP_ALERT_PCT)
    return {"days": config.PRICE_GAP_DAYS, "alert_pct": config.PRICE_GAP_ALERT_PCT,
            "min_calls": config.PRICE_GAP_MIN_CALLS, "rows": rows}


# One lock around the whole handling of every /api/* request (ingest, overrides sync,
# response cache, compute): module state (the shared SQLite connection, caches, _window_memo)
# needs no finer lock. HTML pages and static files do not take it, so they never wait for a slow answer.
_STATE_LOCK = threading.Lock()

_SKIPPED_FILE_RE = re.compile(r"skipped-(\d{4}-\d{2}-\d{2})\.json")


def _unparsed_limit_names(log_dir: str) -> list[dict]:
    """Limit-looking names the capture could not read, from ``limits_watch`` in the
    newest ``config.LIMITS_ALERT_SKIPPED_FILES`` ``skipped-<day>.json`` files:
    ``[{host, name, count, days}]``, counts added up, ignored names left out.

    A missing folder, an unreadable or corrupt file, a file without
    ``limits_watch`` and any value of an unexpected type give no row. Never raises.
    """
    try:
        names = os.listdir(log_dir)
    except OSError:
        return []
    files = sorted((m for m in map(_SKIPPED_FILE_RE.fullmatch, names) if m),
                   key=lambda m: m.group(1), reverse=True)[:config.LIMITS_ALERT_SKIPPED_FILES]
    found: dict[tuple[str, str], dict] = {}
    for match in reversed(files):  # oldest first, so ``days`` is in date order
        path = os.path.join(log_dir, match.group(0))
        try:
            if not os.path.isfile(path):
                continue
            with open(path, encoding="utf-8") as fh:
                watch = json.load(fh)["limits_watch"]
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            continue
        if not isinstance(watch, dict):
            continue
        for host, entry in watch.items():
            unparsed = entry.get("unparsed") if isinstance(entry, dict) else None
            if not isinstance(unparsed, dict):
                continue
            for name, count in unparsed.items():
                if type(count) is not int or count <= 0 or name in config.LIMITS_ALERT_IGNORED:
                    continue
                row = found.setdefault((host, name), {"host": host, "name": name, "count": 0, "days": []})
                row["count"] += count
                row["days"].append(match.group(1))
    return [found[key] for key in sorted(found)]


def limits_alerts(now: datetime) -> list[dict]:
    """Rows of the limit format monitor (all traffic, whatever the window and pills):
    ``kind`` "silent" (``aggregator.limit_gaps``) or "unparsed" (``_unparsed_limit_names``)."""
    recent = timedelta(days=config.LIMITS_ALERT_RECENT_DAYS)
    silent = timedelta(hours=config.LIMITS_ALERT_SILENT_HOURS)
    # limit_gaps reads limit reads over *recent* and chat calls over *silent* only: every other row is
    # dropped in SQL (chat bound one hour wider, so the hourly memo still holds every chat call).
    chats_from = store._as_epoch(now - silent - timedelta(hours=1))
    recs = _wide_records("limits_alerts", now - recent, "limits IS NOT NULL OR ts_epoch >= ?", (chats_from,))
    gaps = aggregator.limit_gaps(recs, now, recent, silent)
    return ([{"kind": "silent", **row} for row in gaps]
            + [{"kind": "unparsed", **row} for row in _unparsed_limit_names(LOG_DIR)])


def _limits_payload(records: list[dict], start: datetime, end: datetime | None,
                    providers: set[str] | None, now: datetime) -> tuple[dict, list[dict]] | None:
    """``(periods[p].limits table, meta.limits_latest)`` for ``[start, end)``, None without a read.

    *records* holds everything since *start* or earlier, without any pill filter:
    limits belong to an account, so only the provider pills scope them. The table
    lists the reads of the window, thinned per (provider, window) to the timeline cap
    (``presenter.resample_limit_points``). ``limits_latest``, from the raw reads, has the same (provider, window)
    pairs, each with its newest read of all (after *end* too): a past window must
    not pass an old percent off as the current one.
    """
    since = [r for r in records if "limits" in r and aggregator._rec_dt(r) >= start
             and (providers is None or (r.get("provider") or "unknown") in providers)]
    shown = [r for r in since if end is None or aggregator._rec_dt(r) < end]
    if not shown:
        return None
    series, _ = aggregator.limits_series(shown)
    _, latest = aggregator.limits_series(since)
    cap = config.MAX_POINTS["model_stacked"]
    rows = [[ts, provider, window, used, resets_at]
            for (provider, window), points in series.items()
            for ts, used, resets_at in resample_limit_points(points, start, end or now, cap)]
    rows.sort(key=lambda row: row[:3])
    latest_rows = [
        {"provider": provider, "window": window, "used_pct": point[1], "resets_at": point[2], "ts": point[0],
         "expired": aggregator.limit_expired(window, point, now)}
        for (provider, window), point in ((key, latest[key]) for key in sorted(series))
    ]
    return {"cols": list(aggregator.LIMITS_COLS), "rows": rows}, latest_rows


def _last_call_ts(recs: list[dict], start: datetime, end: datetime | None) -> str | None:
    """UTC ISO ``Z`` ts of the newest record in ``[start, end)``, None when empty.

    ``recs`` is the already-selected, ts-sorted list; scans from the newest end
    and stops at the first record inside the window (or the first one before it).
    """
    for r in reversed(recs):
        dt = aggregator._rec_dt(r)
        if end is not None and dt >= end:
            continue
        if dt < start:
            return None
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    return None


class DashboardHandler(BaseHTTPRequestHandler):
    """HTTP handler for the Monitok dashboard."""

    #: Response-cache key of the request being served (set by do_GET for the two cached
    #: endpoints; ``_send_json`` stores a 200 body under it), else None.
    _cache_key: str | None = None

    # -- ingestion --------------------------------------------------------

    @staticmethod
    def ingest() -> int:
        """Catch the SQLite index up with ``LOG_DIR`` (new lines, new days, rewritten days), then re-price
        the rows whose prices changed since they were stored (a new model may trigger a refresh)."""
        added = store.ingest(LOG_DIR)
        DashboardHandler.sync_prices()
        return added

    # -- manual price overrides -------------------------------------

    @staticmethod
    def sync_overrides() -> int:
        """Pick up an overrides change (API write or hand edit; ``load_overrides`` re-reads on mtime
        change, so no restart is needed) and rewrite the stored costs of the changed (provider, model)
        pairs (``store.apply_overrides``, never an ``actual`` row). Clears the previous-period memo and
        the response cache. Returns the number of rows whose cost or label changed.
        """
        with pricing.overrides_snapshot():
            changed, n = store.apply_overrides(pricing.load_overrides())
        if not changed:
            return 0
        aggregator._prev_cache.clear()  # keyed by store.generation() too; cleared for memory
        clear_response_cache()  # /api/prices shows the override itself
        return n

    #: Price cache identity (``autopricing.cache_key``, None when there is no cache file) last handled
    #: by ``sync_prices``; a fresh ``object()`` = not yet.
    _prices_seen: object = object()

    @classmethod
    def sync_prices(cls) -> int:
        """After a price table refresh (boot, or ``note_model`` during an ingest), re-price the stored
        rows of the (provider, model) pairs whose price fingerprint changed (``store.reprice_changed``).
        Runs once per price cache version (the first call of a process always runs: the static tables may
        have changed with the code). Returns the number of rows changed."""
        key = autopricing.cache_key()
        if key == cls._prices_seen:
            return 0
        with pricing.overrides_snapshot():
            n = store.reprice_changed()
        cls._prices_seen = key
        if n:
            aggregator._prev_cache.clear()
            clear_response_cache()
        return n

    # -- same-origin policy ------------------------------------------------

    def _own_origin(self, origin: str) -> bool:
        """True when *origin* is this dashboard itself, not another local page.

        The server is local-only, so its own origin is ``http://`` plus a loopback name
        (``localhost``, ``127.0.0.1``, ``[::1]``) or the bound host, on the server port, or
        on the port the page was reached through (``Host`` header, e.g. a port forward).
        A name that only resolves to 127.0.0.1 (DNS rebinding) or another local port is foreign.
        """
        try:
            u = urlparse(origin)
            port = u.port
        except ValueError:
            return False
        if u.scheme != "http" or not u.hostname or u.path or u.username or u.query or u.fragment:
            return False
        bound, server_port = self.server.server_address[:2]
        if u.hostname not in ("localhost", "127.0.0.1", "::1", str(bound).lower()):
            return False
        return (port or 80) == server_port or u.netloc.lower() == (self.headers.get("Host") or "").strip().lower()

    # -- host check (DNS rebinding) ---------------------------------------

    #: ``Host`` names this dashboard answers to, besides the bound host.
    _LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1", "[::1]")

    def _host_allowed(self) -> bool:
        """Gate for every request; sends the refusal and returns False when not allowed.

        The server only listens on loopback, but a page on the web can point its own
        name at 127.0.0.1 (DNS rebinding) and then read ``/api/*`` same-origin. So the
        ``Host`` must be a loopback name or the bound host. The port is ignored (a
        ``ssh -L 9000:localhost:8487`` forward arrives as ``localhost:9000``), and a
        request with no ``Host`` (HTTP/1.0, some tools) passes.
        """
        host = (self.headers.get("Host") or "").strip().lower()
        if not host:
            return True
        if host.startswith("["):  # bracketed IPv6 literal, with or without port
            name = host.split("]", 1)[0] + "]"
        elif host.count(":") == 1:
            name = host.split(":", 1)[0]
        else:
            name = host  # bare IPv6 literal (two or more colons)
        bound, _port = self.server.server_address[:2]
        if name in self._LOCAL_HOSTS or name == str(bound).lower():
            return True
        sys.stderr.write("[mitm-dashboard] refused request: Host=%r\n" % (host,))
        self._send_json(403, {"error": "foreign Host header refused"})
        return False

    def _write_allowed(self) -> bool:
        """Gate for POST/DELETE; sends the refusal and returns False when not allowed.

        A request without ``Origin`` (curl, the CLI, tests) passes. One with a foreign
        ``Origin`` is refused (403), whatever its Content-Type: a ``text/plain`` POST is
        CORS-safelisted and reaches the server without a preflight. The body must declare
        ``application/json`` (415), which a cross-site form or simple request cannot do.
        """
        origin = self.headers.get("Origin")
        if origin and not self._own_origin(origin):
            sys.stderr.write("[mitm-dashboard] refused write: Origin=%r Host=%r\n" % (origin, self.headers.get("Host")))
            self._send_json(403, {"error": "cross-origin writes are refused"})
            return False
        if self.headers.get_content_type() != "application/json":
            self._send_json(415, {"error": "Content-Type must be application/json"})
            return False
        return True

    # -- response plumbing -------------------------------------------------

    def _send(
        self,
        status: int,
        body: bytes,
        content_type: str,
        extra_headers: dict[str, str] | None = None,
        cache_control: str = "no-cache, no-store, must-revalidate",
    ) -> None:
        """Write a response with cache headers and, for the dashboard's own origin, CORS.

        *cache_control* defaults to the conservative "never cache" value used
        by HTML pages and static assets. JSON API responses
        (``_send_json``) pass a revalidation-friendly value instead so
        ETag/304 conditional-GET actually works.
        """
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        # CORS is decided per request from its Origin (cached and 304 replies pass
        # through here too, so they never carry another origin's header).
        origin = self.headers.get("Origin")
        if origin and self._own_origin(origin):
            self.send_header("Access-Control-Allow-Origin", origin)
        self.send_header("Vary", "Origin")
        self.send_header("Cache-Control", cache_control)
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _send_json(self, status: int, payload: dict) -> None:
        """Write a JSON response with compact encoding + ETag/304 support.

        Pretty-printing (``indent=2``) is opt-in via ``MONITOK_DEBUG_JSON=1``
        for local debugging; the default is compact JSON since this is a
        machine-consumed polling API.

        For 200 responses, an ETag (md5 of the body minus meta.total_records) is computed
        and compared against the request's ``If-None-Match``. A match short-
        circuits to ``304 Not Modified`` with no body, so an unchanged 30s
        poll ships nothing but headers. ``Cache-Control`` is set to
        "no-cache" (revalidate-before-use, not "never cache") so the
        browser's own HTTP cache performs that revalidation automatically.
        """
        indent = 2 if DEBUG_JSON else None
        body = json.dumps(payload, indent=indent, default=str).encode("utf-8")
        # ETag hashes the payload WITHOUT volatile meta (total_records moves
        # with unrelated ingest) so an unchanged dataset revalidates to 304.
        meta = payload.get("meta") if isinstance(payload, dict) else None
        if isinstance(meta, dict):
            stable = dict(payload, meta={k: v for k, v in meta.items()
                                         if k != "total_records"})
            hbody = json.dumps(stable, default=str).encode("utf-8")
        else:
            hbody = body
        etag = '"%s"' % hashlib.md5(hbody).hexdigest()

        if status == 200:
            if self._cache_key is not None:
                _cache_store(self._cache_key, body, etag)
            inm = self.headers.get("If-None-Match")
            if inm and inm == etag:
                self._send(304, b"", "application/json; charset=utf-8",
                            extra_headers={"ETag": etag}, cache_control="no-cache")
                return
            self._send(status, body, "application/json; charset=utf-8",
                        extra_headers={"ETag": etag}, cache_control="no-cache")
            return

        self._send(status, body, "application/json; charset=utf-8", cache_control="no-cache")

    def _send_cached(self, body: bytes, etag: str) -> None:
        """Serve a cached JSON body: 304 when the client already holds this ETag."""
        inm = self.headers.get("If-None-Match")
        if inm and inm == etag:
            self._send(304, b"", "application/json; charset=utf-8",
                       extra_headers={"ETag": etag}, cache_control="no-cache")
            return
        self._send(200, body, "application/json; charset=utf-8",
                   extra_headers={"ETag": etag}, cache_control="no-cache")

    # -- routes ------------------------------------------------------------

    def _api_dashboard(
        self,
        period: str,
        filt_apps: set[str] | None = None,
        filt_providers: set[str] | None = None,
        filt_models: set[str] | None = None,
        granularity: str | None = None,
        offset: int | None = None,
        custom: tuple[str, str] | None = None,
        cache_hits: bool = False,
    ) -> None:
        self.ingest()
        # Canonicalize to a valid period name up front (mirrors the fallback
        # presenter.to_api_response applies internally for an unknown/missing
        # period) — needed now that we compute only the ONE requested period
        # below instead of all 5, so the dict key we build must already be
        # one compute_buckets would have produced.
        period = period if period in PERIOD_BUCKETS else "day"
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        custom_win = None
        if custom is not None:
            # Free from/to window: second precision keeps the cache key stable
            # while the window is clamped to now; offset and period are ignored.
            now = now.replace(microsecond=0)
            try:
                custom_win, period = custom_window(custom[0], custom[1], now)
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            granularity = _custom_granularity(period, granularity, custom_win)
        else:
            granularity = _canonical_granularity(period, granularity)
        p = PERIOD_BUCKETS[period]
        # Filter records by period and active pill filters so the API
        # response only contains data the user is allowed to see.
        if custom is None and offset is not None and period in ("day", "week", "month"):
            # Capture timestamps have one-second precision. Truncate only
            # calendar navigation bounds so their cache key advances at the
            # same resolution without changing rolling API behavior.
            now = now.replace(microsecond=0)
        if "days" in p:
            start = now - timedelta(days=p["days"])
        else:
            start = now - timedelta(hours=p["hours"])
        # Bounded period-window lookup: an indexed range read in SQL.
        # Widened to `prev_start` (not `start`) because _compute_period's
        # _compute_previous_period needs the equal-length window immediately
        # BEFORE `start` too (the "vs previous period" comparison) — passing
        # only records >= start would silently zero out every
        # previous_period field. The read is still bounded to ~2x the
        # requested period's record count, not all-time history.
        period_len = now - start
        prev_start = start - period_len
        # Calendar window (v4 time navigation): only when ?offset= is present,
        # so index/v3 keep the rolling window. h1/h3 stay rolling.
        window = custom_win if custom is not None else (
            calendar_window(period, offset, now) if offset is not None else None)
        if window is not None:
            prev_start = window[2]
        period_recs = all_recs = _records_from(prev_start)
        if filt_apps is not None:
            period_recs = [r for r in period_recs if (r.get("app") or "unknown") in filt_apps]
        if filt_providers is not None:
            period_recs = [r for r in period_recs if (r.get("provider") or "unknown") in filt_providers]
        if filt_models is not None:
            period_recs = [r for r in period_recs
                if _prefixed_name(r.get("provider") or "unknown", r.get("model") or "unknown") in filt_models]
        # Compute only the requested period directly instead of
        # compute_buckets's loop over all 5 PERIODS — the other 4 would be
        # built from this same undersized/mis-windowed period_recs slice and
        # immediately discarded downstream (to_api_response only
        # reads aggregated["periods"][period]), so computing them
        # was pure waste.
        aggregated = {
            "periods": {period: _compute_period(
                period_recs, period, now, granularity, window,
                prev_cache_key=(store.generation(), _fkey(filt_apps), _fkey(filt_providers), _fkey(filt_models)))},
            "meta": {"total_records": store.count(), "granularity": granularity},
        }
        if window is not None:
            aggregated["meta"].update({
                **({} if custom is not None else {"offset": offset}),
                "window_start": window[0].strftime("%Y-%m-%dT%H:%M:%SZ"),
                "window_end": window[1].strftime("%Y-%m-%dT%H:%M:%SZ"),
            })
        response = _api_response(aggregated, period, granularity)
        if custom is not None:
            response["meta"]["custom"] = True
        response["meta"]["last_call_ts"] = _last_call_ts(period_recs, window[0] if window is not None else start,
                                                         window[1] if window is not None else None)
        response["meta"]["pricing_errors_recent"] = autopricing.errors_recent()
        response["meta"]["price_gap_alerts"] = sum(1 for r in rate_gap_status()["rows"] if r["alert"])
        # Subscription limits: the new keys go last and only when there is something to say.
        limits = _limits_payload(all_recs, window[0] if window is not None else start,
                                 window[1] if window is not None else None, filt_providers, now)
        if limits is not None:
            response["periods"][period]["limits"], response["meta"]["limits_latest"] = limits
        _cb_keep = (lambda r: ((filt_apps is None or (r.get("app") or "unknown") in filt_apps)
                               and (filt_providers is None or (r.get("provider") or "unknown") in filt_providers)
                               and (filt_models is None or _prefixed_name(r.get("provider") or "unknown", r.get("model") or "unknown") in filt_models)))
        _cb_start = window[0] if window is not None else start
        _cb_end = window[1] if window is not None else None
        response["periods"][period]["cache_breaks"] = aggregator.cache_breaks(all_recs, _cb_start, _cb_end, keep=_cb_keep)
        response["periods"][period]["cache_break_models"] = aggregator.cache_break_models(
            all_recs, _cb_start, _cb_end, keep=_cb_keep)
        if cache_hits:
            response["periods"][period]["cache_hits"] = aggregator.cache_hits(
                all_recs, _cb_start, _cb_end, keep=_cb_keep)
        alerts = limits_alerts(now)
        response["meta"]["limits_alerts"] = len(alerts)
        if alerts:
            response["meta"]["limits_alert_rows"] = alerts
        self._send_json(200, response)

    def _serve_page(self, filename: str, title: str) -> None:
        html_path = os.path.join(WEB_DIR, filename)
        if os.path.exists(html_path):
            with open(html_path, "r", encoding="utf-8") as f:
                html = f.read()
            # Inject the dashboard color constants (MODEL_COLORS, PROVIDER_COLORS,
            # COLOR_PALETTE, DEFAULT_COLOR) from config.py into the
            # /*__DASHBOARD_COLORS__*/ placeholder. Without this the frontend
            # references undefined globals and renders an empty UI.
            colors_js = _colors_js()
            html = html.replace("/*__DASHBOARD_COLORS__*/", colors_js)
            self._send(200, html.encode("utf-8"), "text/html; charset=utf-8")
        else:
            self._send(
                200,
                ("<html><body><h1>%s</h1>"
                 "<p>Dashboard HTML not yet created.</p></body></html>" % title).encode(),
                "text/html; charset=utf-8",
            )

    def _v4(self) -> None:
        """V4 design prototypes: the ``v4/*.html`` pilot mockups served
        read-only under ``/v4`` (this route is the gallery landing,
        ``v4/index.html``). Individual pages and assets
        (``/v4/v4-<name>.html``, ``/v4/shared.css``) are served by
        ``_serve_static``; these pages are self-contained and do NOT use the
        ``/*__DASHBOARD_COLORS__*/`` placeholder, so no color injection happens
        here. Pages link to each other with absolute ``/v4/...`` paths so both
        ``/v4`` and ``/v4/`` resolve their nav correctly."""
        self._serve_static("/v4/index.html")

    def _scope(self) -> None:
        """Scope page (home ``/`` and ``/scope``): promoted from ``v4/v4-scope.html``.
        Self-contained like the other v4 pages; filters go to the API server-side."""
        self._serve_static("/v4/v4-scope.html")

    def _cache(self) -> None:
        """Cache page: hit share and savings charts (``v4/v4-cache.html``)."""
        self._serve_static("/v4/v4-cache.html")

    def _money(self) -> None:
        """Money page: spend, price and value charts (``v4/v4-money.html``)."""
        self._serve_static("/v4/v4-money.html")

    def _to_improve(self) -> None:
        """To improve page (full edition): charts that still need work (``v4/v4-to-improve.html``)."""
        self._serve_static("/v4/v4-to-improve.html")

    def _health(self) -> None:
        """Health page: latency, errors, cache and speed charts (``v4/v4-health.html``)."""
        self._serve_static("/v4/v4-health.html")

    def _api_prices(self, period: str, offset: int | None, custom: tuple[str, str] | None = None) -> None:
        """Per (provider, model) pricing table for the selected window."""
        self.ingest()
        period = period if period in PERIOD_BUCKETS else "week"
        p = PERIOD_BUCKETS[period]
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        start = now - (timedelta(days=p["days"]) if "days" in p else timedelta(hours=p["hours"]))
        end = None
        window = calendar_window(period, offset, now) if offset is not None else None
        if custom is not None:
            now = now.replace(microsecond=0)
            try:
                window, period = custom_window(custom[0], custom[1], now)
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return
        if window is not None:
            start, end = window[0], window[1]
        recs = [r for r in _records_from(start) if end is None or aggregator._rec_dt(r) < end]
        groups: dict[tuple[str, str], dict] = {}
        for r in recs:
            model = r.get("model")
            if not model:
                continue
            provider = r.get("provider") or "unknown"
            g = groups.setdefault((provider, model), {
                "provider": provider, "model": model, "calls": 0, "tokens_in": 0,
                "tokens_out": 0, "tokens_cache": 0, "cost": 0.0, "errors": 0,
                "unpriced_calls": 0, "last_ts": r["ts"]})
            g["calls"] += 1
            g["tokens_in"] += int(r.get("tokens_in") or 0)
            g["tokens_out"] += int(r.get("tokens_out") or 0)
            g["tokens_cache"] += int(r.get("tokens_cache_read") or 0) + int(r.get("tokens_cache_hit") or 0)
            g["cost"] += float(r.get("cost") or 0.0)
            g["errors"] += 1 if aggregator._is_error(r.get("status")) else 0
            g["unpriced_calls"] += 1 if r.get("price_label") == "unpriced" else 0
            if r["ts"] > g["last_ts"]:
                g["last_ts"] = r["ts"]
        rows = []
        for (provider, model), g in groups.items():
            ts = g.pop("last_ts")
            rate = pricing.rate_for(model, provider, ts)
            src = pricing.price_source_for(model, provider, ts)
            if src == "autopriced":
                src = pricing.adapter_for(model, provider) or "catalog"
            elif src == "fixed":
                src = "static"
            ov = pricing.load_overrides().get((pricing.provider_key(provider), model))
            g.update({
                "cost": round(g["cost"], 6),
                "rate_in": rate[0] if rate else None,
                "rate_out": rate[1] if rate else None,
                "rate_cache": rate[2] if rate else None,
                "source": src,
                "override": ({k: ov[k] for k in ("in", "out", "cache_read", "effective_from") if k in ov}
                             if ov else None),
            })
            rows.append(g)
        rows.sort(key=lambda g: (-g["cost"], -g["calls"], g["provider"], g["model"]))
        meta = {"period": period, "version": __version__,
                "last_call_ts": _last_call_ts(recs, start, end)}
        if window is not None:
            meta.update({**({"custom": True} if custom is not None else {"offset": offset}),
                         "window_start": window[0].strftime("%Y-%m-%dT%H:%M:%SZ"),
                         "window_end": window[1].strftime("%Y-%m-%dT%H:%M:%SZ")})
        self._send_json(200, {"prices": rows, "meta": meta, "pricing_status": {**autopricing.pricing_status(), "rate_gaps": rate_gap_status()}})

    def _read_json_body(self) -> dict | None:
        """Parse a small JSON object body; sends a 400 and returns None when invalid."""
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0 or n > 65536:
                raise ValueError("body missing or too large")
            body = json.loads(self.rfile.read(n).decode("utf-8"))
            if not isinstance(body, dict):
                raise ValueError("body must be a JSON object")
            return body
        except (ValueError, UnicodeDecodeError) as exc:
            self._send_json(400, {"error": str(exc)})
            return None

    def do_POST(self) -> None:  # noqa: N802 — http.server API
        with _STATE_LOCK:
            self._do_post()

    def _do_post(self) -> None:
        if not self._host_allowed() or not self._write_allowed():
            return
        if urlparse(self.path).path != "/api/price-overrides":
            self._send_json(404, {"error": "Not found"})
            return
        body = self._read_json_body()
        if body is None:
            return
        try:
            clean = pricing.set_override(body)
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})
            return
        self._cache_key = None
        clear_response_cache()
        self._send_json(200, {"ok": True, "override": clean, "repriced": self.sync_overrides()})

    def do_DELETE(self) -> None:  # noqa: N802 — http.server API
        with _STATE_LOCK:
            self._do_delete()

    def _do_delete(self) -> None:
        if not self._host_allowed() or not self._write_allowed():
            return
        if urlparse(self.path).path != "/api/price-overrides":
            self._send_json(404, {"error": "Not found"})
            return
        body = self._read_json_body()
        if body is None:
            return
        provider, model = body.get("provider"), body.get("model")
        if not (isinstance(provider, str) and isinstance(model, str) and provider.strip() and model.strip()):
            self._send_json(400, {"error": "provider and model must be non-empty strings"})
            return
        if not pricing.delete_override(provider, model):
            self._send_json(404, {"error": "no override for this provider/model"})
            return
        self._cache_key = None
        clear_response_cache()
        self._send_json(200, {"ok": True, "repriced": self.sync_overrides()})

    def _serve_static(self, path: str) -> None:
        """Serve an existing file from ``WEB_DIR`` (dashboard assets)."""
        target = os.path.normpath(os.path.join(WEB_DIR, path.lstrip("/")))
        if not target.startswith(WEB_DIR + os.sep) or not os.path.isfile(target):
            self._send_json(404, {"error": "Not found"})
            return
        ext = os.path.splitext(target)[1].lower()
        with open(target, "rb") as f:
            body = f.read()
        if target.endswith(os.path.join("v4", "app.js")):
            # v4 core carries the colour placeholder (providers/apps keep stable colours)
            body = body.replace(b"/*__DASHBOARD_COLORS__*/", _colors_js().encode("utf-8"))
        self._send(200, body, _CONTENT_TYPES.get(ext, "application/octet-stream"))

    def do_GET(self) -> None:  # noqa: N802 — http.server API
        path = posixpath.normpath("/" + urlparse(self.path).path.lstrip("/"))
        if path.startswith("/api/"):
            with _STATE_LOCK:
                try:
                    self._do_get()
                finally:
                    _end_request()
        else:
            self._do_get()

    def _do_get(self) -> None:
        if not self._host_allowed():
            return
        parsed = urlparse(self.path)
        # Normalise before the edition check and routing: "/./x", "//x", "/a/../x"
        # must not slip past path_allowed(). A trailing slash keeps its meaning.
        path = posixpath.normpath("/" + parsed.path.lstrip("/"))
        if parsed.path.endswith("/") and path != "/":
            path += "/"
        params = parse_qs(parsed.query)
        # Filter keys keep blank values: absent = all, empty = none. The shared
        # `params` must not (``?period=`` would lose its default).
        fparams = parse_qs(parsed.query, keep_blank_values=True)
        period = params.get("period", ["day"])[0]
        if path.startswith("/api/"):
            self.sync_overrides()  # pick up hand edits of price_overrides.json
        elif not config.path_allowed(path):
            self._send_json(404, {"error": "Not found"})
            return

        self._cache_key = None
        if path in ("/api/mitm-dashboard", "/api/prices"):
            key = f"{path}?{parsed.query}"
            cached = _cache_lookup(key)
            if cached is not None:  # no ingest, no recompute: up to RESPONSE_CACHE_TTL s behind
                self._send_cached(*cached)
                return
            self._cache_key = key

        custom = None
        if path in ("/api/mitm-dashboard", "/api/prices"):
            # Free window: from and to travel together; offset is ignored.
            if "from" in fparams or "to" in fparams:
                if "from" not in fparams or "to" not in fparams:
                    self._send_json(400, {"error": "from and to must be given together"})
                    return
                custom = (fparams["from"][0], fparams["to"][0])

        if path == "/api/mitm-dashboard":
            offset = None
            if "offset" in params and custom is None:
                try:
                    offset = int(params["offset"][0])
                    if offset < 0:
                        raise ValueError
                except ValueError:
                    self._send_json(400, {"error": "offset must be an integer >= 0"})
                    return
            self._api_dashboard(period, _csv_set(fparams.get("apps")), _csv_set(fparams.get("providers")), _csv_set(fparams.get("models")), params.get("granularity", [None])[0], offset, custom,
                               params.get("cache_hits", [""])[0] == "1")  # ?series= is accepted and ignored (one response shape)
        elif path == "/api/prices":
            offset = None
            if "offset" in params and custom is None:
                try:
                    offset = int(params["offset"][0])
                    if offset < 0:
                        raise ValueError
                except ValueError:
                    self._send_json(400, {"error": "offset must be an integer >= 0"})
                    return
            self._api_prices(params.get("period", ["week"])[0], offset, custom)
        elif path == "/":
            self._scope()
        elif path in ("/scope", "/scope.html"):
            self._scope()
        elif path in ("/money", "/money.html"):
            self._money()
        elif path in ("/cache", "/cache.html"):
            self._cache()
        elif path in ("/to-improve", "/to-improve.html"):
            self._to_improve()
        elif path in ("/health", "/health.html"):
            self._health()
        elif path in ("/v4", "/v4/"):
            self._v4()
        elif path in ("/pricing", "/pricing.html"):
            self._serve_static("/v4/v4-pricing.html")
        elif path in ("/pricing-gaps", "/pricing-gaps.html"):
            self._send(302, b"", "text/plain", extra_headers={"Location": "/pricing"})
        else:
            self._serve_static(path)

    def log_message(self, format: str, *args) -> None:  # noqa: A002 — http.server API
        """Quiet logging — suppress routine dashboard poll noise."""
        if args and args[0] == "/api/mitm-dashboard":
            return
        sys.stderr.write("[mitm-dashboard] %s\n" % (args,))


def _canonical_granularity(period: str, granularity: str | None) -> str:
    """Validate ?granularity= against config; fall back to the default."""
    valid = config.GRANULARITY_OPTIONS.get(period, {})
    if granularity in valid:
        return granularity
    # legacy aggregator bucket aliases
    alias = {"5min": "5m", "1min": "1m", "15min": "15m", "hour": "1h"}
    if granularity in alias and alias[granularity] in valid:
        return alias[granularity]
    return config.DEFAULT_GRANULARITY.get(period, PERIOD_BUCKETS[period]["bucket"])


def _custom_granularity(period: str, granularity: str | None, window: aggregator.Window) -> str:
    """Granularity for a free window: validated like ``_canonical_granularity``.

    A window over ``CUSTOM_DAY_BUCKET_DAYS`` days without a valid explicit
    granularity defaults to one-day buckets instead of the base period's.
    """
    valid = config.GRANULARITY_OPTIONS.get(period, {})
    alias = {"5min": "5m", "1min": "1m", "15min": "15m", "hour": "1h"}
    explicit = granularity in valid or alias.get(granularity) in valid
    if not explicit and window[1] - window[0] > timedelta(days=aggregator.CUSTOM_DAY_BUCKET_DAYS):
        return "day"
    return _canonical_granularity(period, granularity)


def _api_response(aggregated: dict, period: str, granularity: str | None = None) -> dict:
    """Build the ``/api/mitm-dashboard`` response for the requested period.

    Delegates to ``presenter.to_api_response(aggregated, period, granularity)``
    """
    return to_api_response(aggregated, period, granularity)


class _Server(ThreadingHTTPServer):
    """Threaded server; the backlog is a class attribute because the constructor
    already calls listen() with it, so setting it on the instance would be too late."""

    daemon_threads = True
    request_queue_size = 64


def create_server(host: str = HOST, port: int = PORT) -> ThreadingHTTPServer:
    """Create (but don't run) the HTTPServer, catching the SQLite index up first.

    Compresses old days (``logfiles.housekeeping``), then indexes the ``LOG_DIR`` logs (plain or .gz)
    not indexed yet (``store.ingest``: only new lines and new or rewritten days are parsed). Kicks a stale autopricing cache refresh at boot
    (never raises; no-op when MONITOK_AUTOPRICING=0).
    """
    try:
        from monitok import autopricing

        autopricing.refresh_pricing_if_stale()
    except Exception:  # noqa: BLE001 — boot must never fail on pricing
        pass
    logfiles.housekeeping(LOG_DIR, *logfiles.settings_from_env())
    # Ingest first (a parser version change empties the index and its ``overrides_seen``), then rewrite
    # the rows of pairs whose override changed while the server was down. New rows are already priced
    # with the current overrides, so they are left as they are. Nothing is aggregated at boot.
    DashboardHandler.ingest()
    DashboardHandler.sync_overrides()
    return _Server((host, port), DashboardHandler)


def _handle_sigterm(signum, frame) -> None:  # noqa: ANN001 — signal API
    """Turn SIGTERM into KeyboardInterrupt for a clean, graceful exit."""
    raise KeyboardInterrupt


def start_server(host: str = HOST, port: int = PORT) -> None:
    """Start the blocking server with graceful SIGINT/SIGTERM shutdown."""
    server = create_server(host, port)
    print(f"Monitok → http://{host}:{port}")
    print(f"  Dashboard: http://{host}:{port}/")
    print(f"  API:       http://{host}:{port}/api/mitm-dashboard?period=day")
    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGTERM, _handle_sigterm)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down.")
    finally:
        server.server_close()


if __name__ == "__main__":
    start_server()
