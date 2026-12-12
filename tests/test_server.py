"""server.py HTTP server tests.

Spins the real server module in-process on an ephemeral port with temp
LOG_DIR (monkeypatched), plus one subprocess test that
proves graceful SIGTERM shutdown.
"""

import http.client
import json
import os
import signal
import socket
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent


def _today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


def _capture_line(
    ts: str,
    model: str = "deepseek-v4-flash",
    provider: str = "deepseek",
    tokens_in: int = 10,
    tokens_out: int = 20,
    cost: float = 0.001,
    app: str = "test",
    reported_cost_usd: float | None = None,
    reported_cost_source: str | None = None,
) -> str:
    """One capture-log JSONL line (monitok_capture.py shape)."""
    line = {
        "ts": ts,
        "host": "api.deepseek.com",
        "provider": provider,
        "app": app,
        "method": "POST",
        "path": "/chat/completions",
        "status": 200,
        "latency_s": 0.5,
        "model": model,
        "request_msgs": 1,
        "prompt_preview": "hello",
        "prompt_tokens": tokens_in,
        "completion_tokens": tokens_out,
        "total_tokens": tokens_in + tokens_out,
        "total_cost_usd": cost,
        "input_cost_usd": 0.0,
        "output_cost_usd": 0.0,
        "cost_source": "test",
    }
    if reported_cost_source is not None:
        line["reported_cost_usd"] = reported_cost_usd
        line["reported_cost_source"] = reported_cost_source
    return json.dumps(line)


def _request(port: int, path: str) -> tuple[int, dict, bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request("GET", path)
        resp = conn.getresponse()
        body = resp.read()
        return resp.status, dict(resp.getheaders()), body
    finally:
        conn.close()


@pytest.fixture()
def server_ctx(dashboard_server):
    """Alias of the shared ``dashboard_server`` factory (see tests/conftest.py).

    ``_start(files) -> port`` — writes the given capture-log
    files (name -> content) into a temp LOG_DIR, seeds, and serves.
    """
    return dashboard_server


def _default_files() -> dict[str, str]:
    return {
        f"{_today()}.jsonl": (
            _capture_line(_now_iso())
            + "\n"
            + _capture_line(
                _now_iso(), model="stepfun/step-3.7-flash:free", provider="nous", cost=0.0
            )
            + "\n"
        )
    }


def test_api_returns_valid_json_with_mitm_meta(server_ctx):
    """AC: GET /api/mitm-dashboard?period=day returns JSON, meta.sources == ['mitm']."""
    port = server_ctx(_default_files())
    status, headers, body = _request(port, "/api/mitm-dashboard?period=day")

    assert status == 200
    assert "application/json" in headers["Content-Type"]
    # No Origin header (curl, CLI): no CORS header; cross-origin rules are in test_cors.py.
    assert "Access-Control-Allow-Origin" not in headers
    assert headers["Vary"] == "Origin"

    data = json.loads(body)
    assert data["meta"]["sources"] == ["mitm"]
    assert data["meta"]["period"] == "day"
    assert data["meta"]["total_records"] == 2
    # Data flows end-to-end: the day bucket counted both seeded records.
    assert data["periods"]["day"]["totals"]["api_calls"] == 2


def test_api_echoes_requested_period(server_ctx):
    """AC: ?period=h1 echoes back in meta and data is bucketed."""
    port = server_ctx(_default_files())
    status, _, body = _request(port, "/api/mitm-dashboard?period=h1")
    assert status == 200
    data = json.loads(body)
    assert data["meta"]["period"] == "h1"
    assert "h1" in data["periods"]


def test_legacy_pages_are_gone(server_ctx):
    """The old dashboards (v2, v3, legacy index) are removed: 404 everywhere."""
    port = server_ctx(_default_files())
    for path in ("/legacy", "/legacy.html", "/index.html", "/analytics", "/analytics-v3", "/v3/core.js"):
        status, _, _ = _request(port, path)
        assert status == 404, path


def test_only_web_dir_is_served(server_ctx):
    """Python sources of the package and the web/ folder name itself are not URLs."""
    port = server_ctx(_default_files())
    for path in ("/server.py", "/config.py", "/__init__.py", "/web/v4/app.js"):
        status, _, _ = _request(port, path)
        assert status == 404, path
    status, _, body = _request(port, "/v4/app.js")
    assert status == 200
    assert b"/*__DASHBOARD_COLORS__*/" not in body


def test_page_titles_name_monitok(server_ctx):
    port = server_ctx(_default_files())
    for path, name in (("/scope", "Scope"), ("/money", "Money"), ("/health", "Health"), ("/pricing", "Pricing")):
        _, _, body = _request(port, path)
        assert f"<title>{name} — Monitok</title>".encode() in body, path


def test_scope_serves_v4_scope_page(server_ctx):
    """GET /scope (and .html alias) serves the promoted v4 scope page as text/html."""
    port = server_ctx(_default_files())
    for path in ("/scope", "/scope.html", "/scope?period=day"):
        status, headers, body = _request(port, path)
        assert status == 200, path
        assert "text/html" in headers["Content-Type"], path
        assert b"/v4/app.js" in body, path


def test_money_serves_v4_money_page(server_ctx):
    """GET /money (and .html alias) serves the money page shell as text/html."""
    port = server_ctx(_default_files())
    for path in ("/money", "/money.html", "/money?period=week"):
        status, headers, body = _request(port, path)
        assert status == 200, path
        assert "text/html" in headers["Content-Type"], path
        assert b"/v4/app.js" in body and b"active: \"money\"" in body, path


def test_health_serves_v4_health_page(server_ctx):
    """GET /health (and .html alias) serves the health page shell as text/html."""
    port = server_ctx(_default_files())
    for path in ("/health", "/health.html", "/health?period=week"):
        status, headers, body = _request(port, path)
        assert status == 200, path
        assert "text/html" in headers["Content-Type"], path
        assert b"/v4/app.js" in body and b"active: \"health\"" in body, path


def test_removed_pages_return_404(server_ctx):
    """Removed pages: GET /cost and /pulse no longer exist."""
    port = server_ctx(_default_files())
    for path in ("/cost", "/cost.html", "/pulse", "/pulse.html"):
        status, _, _ = _request(port, path)
        assert status == 404


def test_dashboard_api_shape_has_monitor_fields(server_ctx):
    """Dashboard API contract: totals/previous_period/models carry every field
    the monitor KPIs and charts read, so a backend refactor can't silently
    blank a page (totals.cache_hit_rate, previous_period, model
    lat_p50_ms/lat_p95_ms, request_matrix cost+requests, daily cost)."""
    port = server_ctx(_default_files())
    status, _, body = _request(port, "/api/mitm-dashboard?period=day")
    assert status == 200
    day = json.loads(body)["periods"]["day"]
    t = day["totals"]
    for key in ("cost", "api_calls", "tokens_in", "tokens_out",
                "tokens_cache_hit", "cache_hit_rate", "errors"):
        assert key in t, key
    prev = day["previous_period"]
    for key in ("total_cost", "api_calls", "errors", "cache_hit_rate"):
        assert key in prev, key
    assert day["models"], "expected seeded models in day period"
    for key in ("name", "provider", "cost", "api_calls",
                "lat_p50_ms", "lat_p95_ms", "avg_latency"):
        assert key in day["models"][0], key
    assert day["request_matrix"], "expected seeded request_matrix rows"
    for key in ("app", "provider", "model", "cost", "requests"):
        assert key in day["request_matrix"][0], key
    assert day["daily"], "expected day buckets for burn chart"
    assert "cost" in day["daily"][0]
    # month daily buckets feed the trailing-7d burn line
    status, _, body = _request(port, "/api/mitm-dashboard?period=month")
    assert status == 200
    month = json.loads(body)["periods"]["month"]
    assert month["daily"], "expected month buckets for burn line"
    assert "cost" in month["daily"][0]


def test_dashboard_filter_preserves_actual_estimated_split(server_ctx):
    files = {
        f"{_today()}.jsonl": (
            _capture_line(
                _now_iso(), model="unknown-openrouter-model", provider="openrouter",
                cost=0.0, app="actual-app", reported_cost_usd=0.004,
                reported_cost_source="openrouter.usage.cost",
            )
            + "\n"
            + _capture_line(
                _now_iso(), model="deepseek-v4-flash", provider="deepseek",
                cost=0.002, app="estimated-app",
            )
            + "\n"
            + _capture_line(
                _now_iso(), model="unknown-mystery-model", provider="mystery",
                cost=None, app="unpriced-app",
            )
            + "\n"
        )
    }
    port = server_ctx(files)

    def totals_for(app: str) -> dict:
        status, _, body = _request(port, f"/api/mitm-dashboard?period=day&apps={app}")
        assert status == 200
        return json.loads(body)["periods"]["day"]["totals"]

    actual = totals_for("actual-app")
    assert (actual["actual_cost"], actual["estimated_cost"]) == (0.004, 0.0)
    assert (actual["actual_calls"], actual["estimated_calls"], actual["unpriced_calls"]) == (1, 0, 0)

    estimated = totals_for("estimated-app")
    assert (estimated["actual_cost"], estimated["estimated_cost"]) == (0.0, 0.002)
    assert (estimated["actual_calls"], estimated["estimated_calls"], estimated["unpriced_calls"]) == (0, 1, 0)

    unpriced = totals_for("unpriced-app")
    assert (unpriced["actual_calls"], unpriced["estimated_calls"], unpriced["unpriced_calls"]) == (0, 0, 1)


def test_dashboard_api_previous_period_is_populated(server_ctx):
    """Regression: previous_period must reflect prior-window records, not be
    silently zeroed by the period-window bisect optimization.

    Seeds one record inside the current "day" window (last 24h) and one
    inside the immediately preceding 24h window (24h-48h ago, excluded from
    the current window but required by _compute_previous_period). If the
    server pre-narrows records to only ``ts >= start`` before calling
    compute_buckets, the prior-window record never reaches
    _compute_previous_period and every previous_period field comes back
    zeroed even though prior-window data exists.
    """
    from datetime import timedelta

    now = datetime.now(timezone.utc)
    current_ts = now.strftime("%Y-%m-%dT%H:%M:%S")
    prev_ts = (now - timedelta(hours=30)).strftime("%Y-%m-%dT%H:%M:%S")
    # Both timestamps may fall on today's or yesterday's UTC date depending
    # on wall-clock time; write each into its own dated log file so ingest_all
    # (which globs by date) picks up both regardless of the split.
    files = {
        f"{now.strftime('%Y-%m-%d')}.jsonl": _capture_line(current_ts) + "\n",
        f"{(now - timedelta(hours=30)).strftime('%Y-%m-%d')}.jsonl": (
            _capture_line(prev_ts, cost=0.5) + "\n"
        ),
    }
    port = server_ctx(files)
    status, _, body = _request(port, "/api/mitm-dashboard?period=day")
    assert status == 200
    day = json.loads(body)["periods"]["day"]
    assert day["totals"]["api_calls"] == 1  # only the current-window record
    prev = day["previous_period"]
    assert prev["api_calls"] == 1
    assert prev["total_cost"] > 0



def test_unknown_path_returns_404(server_ctx):
    port = server_ctx(_default_files())
    status, _, _ = _request(port, "/nope/not-here")
    assert status == 404


def test_incremental_parse_picks_up_new_lines(server_ctx, tmp_path):
    """Cursor persists: records appended after startup are ingested on next poll."""
    port = server_ctx(_default_files())
    _, _, body = _request(port, "/api/mitm-dashboard?period=day")
    assert json.loads(body)["meta"]["total_records"] == 2

    log_path = tmp_path / "logs" / f"{_today()}.jsonl"
    with open(log_path, "a") as f:
        f.write(_capture_line(_now_iso(), model="nvidia/nemotron-3:free", provider="openrouter") + "\n")

    _, _, body = _request(port, "/api/mitm-dashboard?period=day")
    data = json.loads(body)
    assert data["meta"]["total_records"] == 3
    assert data["periods"]["day"]["totals"]["api_calls"] == 3


def test_historical_files_seeded_at_startup(server_ctx, monkeypatch):
    """Every LOG_DIR/*.jsonl is indexed at startup."""
    from monitok import server
    files = {
        "2026-08-01.jsonl": _capture_line("2026-08-01T10:00:00") + "\n",
        "2026-08-02.jsonl": _capture_line("2026-08-02T10:00:00") + "\n",
        f"{_today()}.jsonl": _capture_line(_now_iso()) + "\n",
    }
    port = server_ctx(files)
    _, _, body = _request(port, "/api/mitm-dashboard?period=day")
    data = json.loads(body)
    # All three files counted (the two historical ones fall outside the
    # day window but still count toward meta.total_records).
    assert data["meta"]["total_records"] == 3
    assert data["meta"]["sources"] == ["mitm"]


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_for_server(port: int, proc: subprocess.Popen, timeout: float = 10.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"server exited early with code {proc.returncode}")
        try:
            status, _, _ = _request(port, "/api/mitm-dashboard?period=day")
            if status == 200:
                return
        except OSError:
            pass
        time.sleep(0.1)
    raise TimeoutError(f"server on port {port} did not start")


def test_graceful_shutdown_on_sigterm(tmp_path):
    """AC: SIGTERM → clean exit (returncode 0), no hang."""
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    (log_dir / f"{_today()}.jsonl").write_text(_capture_line(_now_iso()) + "\n")

    port = _free_port()
    env = os.environ.copy()
    env["PYTHONPATH"] = str(REPO_ROOT)
    env["MONITOK_LOG_DIR"] = str(log_dir)
    env["MONITOK_PORT"] = str(port)

    proc = subprocess.Popen(
        [sys.executable, "-m", "monitok.server"],
        cwd=str(REPO_ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    try:
        _wait_for_server(port, proc)
        status, _, _ = _request(port, "/api/mitm-dashboard?period=day")
        assert status == 200

        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=10)
        assert proc.returncode == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


@pytest.mark.parametrize("key", ["apps", "providers", "models"])
def test_empty_filter_param_means_none_absent_means_all(server_ctx, key):
    """Absent param = all data; present but empty (or only commas) = none, on both
    endpoints, previous_period included, with the normal response shape."""
    from datetime import timedelta
    prev = (datetime.now(timezone.utc) - timedelta(hours=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
    files = {
        f"{_today()}.jsonl": (
            _capture_line(_now_iso(), app="alpha", provider="deepseek", model="deepseek-v4-flash") + "\n"
            + _capture_line(_now_iso(), app="beta", provider="nous",
                            model="stepfun/step-3.7-flash:free", cost=0.0) + "\n"
            + _capture_line(prev, app="alpha", provider="deepseek", model="deepseek-v4-flash") + "\n"
        )
    }
    port = server_ctx(files)

    def day(qs: str) -> dict:
        status, _, body = _request(port, f"/api/mitm-dashboard?period=day{qs}")
        assert status == 200
        return json.loads(body)["periods"]["day"]

    full = day("")
    assert full["totals"]["api_calls"] == 2
    assert full["previous_period"]["api_calls"] == 1

    for qs in (f"&{key}=", f"&{key}=,"):
        empty = day(qs)
        assert empty["totals"]["api_calls"] == 0
        assert empty["totals"]["cost"] == 0
        assert empty["previous_period"]["api_calls"] == 0
        assert empty["previous_period"].get("total_cost", 0) == 0
        # same shape as the full response: zero totals, empty lists, no missing keys
        assert set(empty) == set(full)
        assert set(empty["totals"]) == set(full["totals"])
        assert set(empty["previous_period"]) == set(full["previous_period"])
        assert empty["models"] == [] and empty["apps"] == {} and empty["providers"] == {}

    # an empty group must not leak into other params: period default still applies
    status, _, body = _request(port, "/api/mitm-dashboard?period=&offset=0")
    assert status == 200


@pytest.mark.parametrize("paris_now", [
    "2026-03-10 23:30",  # winter, just before Paris midnight (UTC date = Paris date)
    "2026-03-11 00:30",  # winter, just after Paris midnight (UTC date = previous day)
    "2026-07-10 23:30",  # summer (UTC+2)
    "2026-07-11 00:30",
    "2026-03-11 12:00",
])
def test_offset_param_selects_calendar_window(server_ctx, monkeypatch, paris_now):
    """?offset=1&period=day -> previous Paris day only; offset=0 -> today only; bad offset -> 400.

    ``now`` is frozen (server clock) and the records are placed from the same
    ``calendar_window`` the server uses, so the result does not depend on the hour.
    """
    from datetime import timedelta
    from zoneinfo import ZoneInfo

    from monitok import server
    from monitok.aggregator import calendar_window

    now = (datetime.strptime(paris_now, "%Y-%m-%d %H:%M")
           .replace(tzinfo=ZoneInfo("Europe/Paris")).astimezone(timezone.utc).replace(tzinfo=None))

    class _FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.replace(tzinfo=timezone.utc).astimezone(tz) if tz else now

    monkeypatch.setattr(server, "datetime", _FrozenDatetime)
    start, end, _ = calendar_window("day", 1, now)
    back = start + (end - start) / 2  # middle of the previous local day
    # UTC file names: both records can land in the same file around Paris midnight.
    files: dict[str, str] = {}
    for ts, n in ((now - timedelta(minutes=1), 1), (back, 2)):
        name = f"{ts.strftime('%Y-%m-%d')}.jsonl"
        files[name] = files.get(name, "") + (_capture_line(ts.strftime("%Y-%m-%dT%H:%M:%S")) + "\n") * n
    port = server_ctx(files)
    d0 = json.loads(_request(port, "/api/mitm-dashboard?period=day&offset=0")[2])
    d1 = json.loads(_request(port, "/api/mitm-dashboard?period=day&offset=1")[2])
    assert d0["periods"]["day"]["totals"]["api_calls"] == 1
    assert d1["periods"]["day"]["totals"]["api_calls"] == 2
    assert d1["meta"]["offset"] == 1
    assert d1["meta"]["window_start"] < d1["meta"]["window_end"] <= d0["meta"]["window_start"]
    assert d1["previous_period"]["api_calls"] == 0
    assert d0["previous_period"]["comparison"]["mode"] == "elapsed"
    assert d0["previous_period"]["comparison"]["current_start"] == d0["meta"]["window_start"]
    assert d0["previous_period"]["comparison"]["current_end"] == d0["meta"]["window_end"]
    assert d1["previous_period"]["comparison"]["mode"] == "calendar"
    # No offset param -> unchanged rolling behaviour, no window meta.
    roll = json.loads(_request(port, "/api/mitm-dashboard?period=day")[2])
    assert "window_start" not in roll["meta"]
    # h1 ignores offset (rolling).
    assert "window_start" not in json.loads(_request(port, "/api/mitm-dashboard?period=h1&offset=1")[2])["meta"]
    for bad in ("-1", "x"):
        assert _request(port, f"/api/mitm-dashboard?period=day&offset={bad}")[0] == 400


def test_meta_last_call_ts_is_max_ts_of_scoped_records(server_ctx):
    now = datetime.now(timezone.utc).replace(microsecond=0)
    older = (now - timedelta(minutes=20)).strftime("%Y-%m-%dT%H:%M:%S")
    newest = (now - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%S")
    files = {
        f"{_today()}.jsonl": (
            _capture_line(older, provider="nous", app="a") + "\n"
            + _capture_line(newest, provider="deepseek", app="b") + "\n"
        )
    }
    port = server_ctx(files)

    def meta(qs: str) -> dict:
        status, _, body = _request(port, f"/api/mitm-dashboard?{qs}")
        assert status == 200
        return json.loads(body)["meta"]

    assert meta("period=day")["last_call_ts"] == newest + "Z"
    assert meta("period=day&providers=Nous")["last_call_ts"] == older + "Z"
    assert meta("period=day&providers=nobody")["last_call_ts"] is None
    assert meta("from=2020-01-01&to=2020-01-02")["last_call_ts"] is None
    status, _, body = _request(port, "/api/prices?period=day")
    assert json.loads(body)["meta"]["last_call_ts"] == newest + "Z"


def test_shared_model_keeps_one_apps_entry_per_app(server_ctx):
    """A model used by two apps: periods[p].apps[app] carries each app's own call count
    (the model tables are keyed by provider+model only and merge both apps)."""
    ts = _now_iso()
    lines = [_capture_line(ts, app="hermes") for _ in range(30)]
    lines += [_capture_line(ts, app="opencode") for _ in range(12)]
    port = server_ctx({f"{_today()}.jsonl": "\n".join(lines) + "\n"})
    status, _, body = _request(port, "/api/mitm-dashboard?period=day")
    assert status == 200
    day = json.loads(body)["periods"]["day"]
    assert {a: v["totals"]["api_calls"] for a, v in day["apps"].items()} == {"hermes": 30, "opencode": 12}
    assert sum(m["api_calls"] for m in day["models"]) == 42


def test_meta_version_matches_package_version_on_both_apis(server_ctx):
    """meta.version is monitok.__version__ on /api/mitm-dashboard and /api/prices."""
    import monitok

    port = server_ctx(_default_files())
    for path in ("/api/mitm-dashboard?period=day", "/api/prices?period=day"):
        status, _, body = _request(port, path)
        assert status == 200, path
        assert json.loads(body)["meta"]["version"] == monitok.__version__, path
