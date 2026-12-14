"""Series table: additive rows, one per non-empty (ts, app, provider, model).

The sum of the table per (ts, app) must equal a per-app ``_compute_daily`` timeline
(full resolution), before and after the presenter resamples the timeline, and with
an ``apps=`` filter. There is one response shape: no per-app ``daily`` copies.
"""

import json
import random
from bisect import bisect_right
from datetime import datetime, timedelta, timezone

import pytest

from monitok.aggregator import SERIES_COLS, _prefixed_name, _compute_daily, _compute_period, _compute_series
from monitok.presenter import _group_starts, to_api_response

APPS = ["alpha", "beta", "gamma"]
MODELS = [("DeepSeek", "deepseek-v4-flash"), ("OpenRouter", "vendor/model-x"), ("Anthropic", "claude-x")]


def _records(now: datetime, days: float, n: int, seed: int = 7) -> list[dict]:
    rng = random.Random(seed)
    out = []
    for _ in range(n):
        provider, model = rng.choice(MODELS)
        ts = now - timedelta(seconds=rng.uniform(0, days * 86400))
        out.append({
            "ts": ts.strftime("%Y-%m-%dT%H:%M:%SZ"), "app": rng.choice(APPS), "provider": provider, "model": model,
            "status": rng.choice([200, 200, 200, 429, 500]), "latency_s": round(rng.uniform(0.2, 9), 3),
            "tokens_in": rng.randint(1, 900), "tokens_out": rng.randint(0, 300),
            "tokens_cache_read": rng.randint(0, 50), "tokens_cache_hit": rng.randint(0, 50),
            "tokens_cache_write": rng.randint(0, 20), "tokens_reasoning": rng.randint(0, 10),
            "cost": round(rng.uniform(0, 0.05), 6),
        })
    return out


def _by_ts_app(series: dict, col: str) -> dict:
    ix = {c: i for i, c in enumerate(series["cols"])}
    out: dict = {}
    for row in series["rows"]:
        k = (row[ix["ts"]], row[ix["app"]])
        out[k] = out.get(k, 0) + row[ix[col]]
    return out


def _check_equal(period: str, granularity: str, apps: set[str] | None) -> None:
    now = datetime(2026, 11, 17, 1, 6, 6)
    days = {"month": 29, "week": 6, "day": 0.9}[period]
    recs = _records(now, days, 1500)
    if apps is not None:
        recs = [r for r in recs if r["app"] in apps]
    new = to_api_response({"periods": {period: _compute_period(recs, period, now, granularity)}}, period)
    np_ = new["periods"][period]
    app_names = sorted({r["app"] for r in recs})
    # per-app timelines at full resolution, computed straight from the records
    per_app = {app: _compute_daily([r for r in recs if r["app"] == app], period, now, granularity) for app in app_names}

    assert all("daily" not in a for a in np_["apps"].values())
    assert sorted(np_["apps"]) == app_names

    assert np_["series"]["cols"] == list(SERIES_COLS)
    for col, old_key in (("cost", "cost"), ("api_calls", "api_calls"), ("tokens_in", "tokens_in"),
                         ("errors", "errors"), ("latency_count", "latency_count"),
                         ("latency_sum_s", "latency_sum_s")):
        got = _by_ts_app(np_["series"], col)
        # the per-app daily is full resolution: regroup it onto the resampled daily[] timeline by ts
        starts = sorted(b["ts"] for b in np_["daily"])
        expect: dict = {}
        for app, daily in per_app.items():
            for b in daily:
                if b["api_calls"]:
                    k = (starts[bisect_right(starts, b["ts"]) - 1], app)
                    expect[k] = expect.get(k, 0) + b[old_key]
        assert got.keys() == expect.keys(), (period, col)
        for k, v in expect.items():
            assert got[k] == pytest.approx(v, abs=2e-3 if col in ("cost", "latency_sum_s") else 0), (period, col, k)
    # the table covers every record: row sums equal the period totals
    assert sum(_by_ts_app(np_["series"], "api_calls").values()) == np_["totals"]["api_calls"]


@pytest.mark.parametrize("period,granularity", [
    ("month", "4h"),   # 181 buckets: not resampled
    ("month", "2h"),   # 361 buckets: resampled by 2
    ("week", "15m"),   # 673 buckets: resampled by 4
    ("day", "2m"),     # 721 buckets: resampled by 4
])
def test_series_sums_equal_per_app_daily(period, granularity):
    _check_equal(period, granularity, None)


def test_series_sums_with_apps_filter():
    _check_equal("month", "2h", {"alpha", "gamma"})
    _check_equal("week", "15m", {"beta"})


def test_series_rows_are_one_per_non_empty_key_and_sorted():
    now = datetime(2026, 11, 17, 1, 6, 6)
    recs = _records(now, 3, 200)
    table = _compute_series(recs, "1h")
    keys = [tuple(r[:4]) for r in table["rows"]]
    assert keys == sorted(set(keys))
    assert sum(r[table["cols"].index("api_calls")] for r in table["rows"]) == 200
    assert all(r[table["cols"].index("api_calls")] > 0 for r in table["rows"])
    # model is the prefixed name used by daily[].models[].name
    assert {r[3] for r in table["rows"]} == {_prefixed_name(p, m) for p, m in MODELS}


def test_series_regroup_uses_the_daily_group_starts():
    timeline = [f"t{i:03d}" for i in range(601)]
    starts = _group_starts(timeline, 200)
    assert starts["t000"] == starts["t003"] == "t000" and starts["t004"] == "t004"   # ceil(601 / 200) = 4 per group
    assert _group_starts(timeline[:150], 200) == {t: t for t in timeline[:150]}


def test_empty_period_has_empty_series():
    now = datetime(2026, 11, 17, 1, 6, 6)
    resp = to_api_response({"periods": {"day": _compute_period([], "day", now)}}, "day")
    assert resp["periods"]["day"]["series"] == {"cols": list(SERIES_COLS), "rows": []}


def test_server_series_param(dashboard_server, monkeypatch):
    from tests.test_server import _capture_line, _request

    from monitok import server
    from monitok.aggregator import calendar_window

    # Frozen Wednesday noon (UTC): the week window then always holds 5 hourly slots,
    # whatever weekday or hour the suite runs at (a real clock breaks this on Mondays).
    now = datetime(2026, 11, 18, 12, 0, 0)

    class _FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.replace(tzinfo=timezone.utc).astimezone(tz) if tz else now

    monkeypatch.setattr(server, "datetime", _FrozenDatetime)
    window = calendar_window("week", 0, now)
    assert window is not None
    start = window[0]
    lines = []
    for k in range(1, 6):
        ts = (start + timedelta(hours=2 * k)).strftime("%Y-%m-%dT%H:%M:%S")
        for app in ("a1", "a2"):
            lines.append((ts[:10], _capture_line(ts, app=app)))
    files: dict[str, str] = {}
    for day, line in lines:
        files[f"{day}.jsonl"] = files.get(f"{day}.jsonl", "") + line + "\n"
    port = dashboard_server(files)

    p = json.loads(_request(port, "/api/mitm-dashboard?period=week&offset=0&granularity=1h")[2])["periods"]["week"]
    assert "daily" not in p["apps"]["a1"]
    assert sum(_by_ts_app(p["series"], "api_calls").values()) == 10
    assert {k[1] for k in _by_ts_app(p["series"], "api_calls")} == {"a1", "a2"}

    only = json.loads(_request(port, "/api/mitm-dashboard?period=week&offset=0&granularity=1h&apps=a2")[2])["periods"]["week"]
    assert {k[1] for k in _by_ts_app(only["series"], "api_calls")} == {"a2"}
    # ?series= is accepted and ignored: same body with or without it
    for q in ("&series=1", "&series=0"):
        assert json.loads(_request(port, "/api/mitm-dashboard?period=week&offset=0&granularity=1h" + q)[2])["periods"]["week"]["series"] == p["series"]


# -- browser: the v4 pages read the series table ---------------------------------------------------------------

def _scope_page(port: int, body_js: str, path: str = "/scope?period=day&scopeBy=app,provider,model"):
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--disable-dev-shm-usage", "--disable-gpu"])
        try:
            page = browser.new_page(viewport={"width": 1400, "height": 900})
            errors: list[str] = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.goto(f"http://127.0.0.1:{port}{path}", wait_until="networkidle")
            page.wait_for_function("() => !document.querySelector('#main').classList.contains('busy')", timeout=15000)
            result = page.evaluate(body_js)
            assert errors == []
            return result
        finally:
            browser.close()


@pytest.mark.e2e
def test_scope_requests_series_and_drift_is_rebuilt_from_sums(dashboard_server, capture_line):
    ts = (datetime.now(timezone.utc) - timedelta(seconds=30)).strftime("%Y-%m-%dT%H:%M:%S")  # clear of the exclusive window end
    port = dashboard_server({ts[:10] + ".jsonl": capture_line(ts, app="alpha") + "\n"})
    result = _scope_page(port, """() => {
      const cols = ["ts", "app", "provider", "model", "api_calls", "latency_sum_s", "latency_count", "cost"];
      const ts = [...Array(8).keys()].map(i => `2026-11-15 0${i}:00`);
      const rows = [];
      // first half: m1 1 call x 1 s, m2 3 calls x 3 s -> bucket mean 10 / 4 = 2.5 s (an average of averages would say 2)
      // second half: m1 1 call x 1 s, m2 3 calls x 1 s -> bucket mean 4 / 4 = 1 s
      ts.forEach((t, i) => { rows.push([t, "alpha", "DeepSeek", "DE-m1", 1, 1, 1, 0.1]); rows.push([t, "alpha", "DeepSeek", "DE-m2", 3, i < 4 ? 9 : 3, 3, 0.1]); });
      const totals = { api_calls: 32, errors: 0, cost: 1.6, tokens_in: 100, tokens_out: 100, tokens_cache_read: 0, tokens_cache_hit: 0, tokens_cache_write: 0, avg_prompt_tokens: 10, unpriced_calls: 0, free_calls: 0 };
      const model = (name, calls) => ({ name, provider: "DeepSeek", api_calls: calls, errors: 0, cost: 0.8, lat_avg_ms: 1000, lat_p95_ms: 2000, tps_median: 50, slow_rate: 0, price_source: "direct", in_per_mtok: 1, out_per_mtok: 2, tokens_in: 10, tokens_out: 10 });
      P = { daily: ts.map(t => ({ ts: t })), totals, models: [], providers: {},
        apps: { alpha: { totals, scorecard: { measurable: 32, lat_avg_ms: 1000, lat_p95_ms: 2000, tps_median: 50, slow_rate: 0 }, models: [model("DE-m1", 8), model("DE-m2", 24)] } },
        series: { cols, rows } };
      const box = document.createElement("div"); document.body.appendChild(box);
      chartAppModelTable(box, { bare: true, allowAppView: true, dims: ["app"] });
      const appRow = box.querySelector('tr[data-app="alpha"]').textContent.match(/[▲▼] \\d+%/);
      box.innerHTML = ""; chartAppModelTable(box, { bare: true, allowAppView: true, dims: ["app", "provider", "model"] });
      const m2 = [...box.querySelectorAll('tr[data-m="DE-m2"]')].map(r => (r.textContent.match(/[▲▼] \\d+%/) || [null])[0]);
      return { appRow: appRow && appRow[0], m2, query: query(true) };
    }""")
    assert result["appRow"] == "▼ 60%"
    assert result["m2"] == ["▼ 67%"]   # m2 alone: 3 s -> 1 s
    assert "series" not in result["query"]


@pytest.mark.e2e
def test_spend_by_app_and_grouped_daily_read_the_series_table(dashboard_server, capture_line):
    ts = (datetime.now(timezone.utc) - timedelta(seconds=30)).strftime("%Y-%m-%dT%H:%M:%S")  # clear of the exclusive window end
    port = dashboard_server({ts[:10] + ".jsonl": capture_line(ts, app="alpha") + "\n"})
    result = _scope_page(port, """() => {
      const cols = ["ts", "app", "provider", "model", "api_calls", "cost"];
      const t = ["2026-11-15 10:00", "2026-11-15 10:15", "2026-11-15 10:30"];
      P = { daily: t.map(x => ({ ts: x, models: [] })), totals: { cost: 6, api_calls: 6 }, models: [], providers: {},
        apps: { a: { totals: { cost: 4, api_calls: 4 } }, b: { totals: { cost: 2, api_calls: 2 } } },
        series: { cols, rows: [[t[0], "a", "P", "m1", 1, 1], [t[0], "a", "P", "m2", 1, 1], [t[2], "a", "P", "m1", 2, 2], [t[1], "b", "P", "m1", 2, 2]] } };
      const g = groupedDaily("app", MEAS.cost), c = groupedDaily("app", MEAS.calls);
      const byKey = (grp, k) => grp.entities.find(e => e.key === k).values;
      return { buckets: g.buckets.map(b => b.ts), costA: byKey(g, "a"), costB: byKey(g, "b"), callsA: byKey(c, "a"), callsB: byKey(c, "b") };
    }""")
    assert result["buckets"] == ["2026-11-15 10:00", "2026-11-15 10:15", "2026-11-15 10:30"]
    assert result["costA"] == [2, 0, 2] and result["costB"] == [0, 2, 0]
    assert result["callsA"] == [2, 0, 2] and result["callsB"] == [0, 2, 0]


@pytest.mark.e2e
def test_money_spend_by_app_sums_the_series_cost(dashboard_server, capture_line):
    ts = (datetime.now(timezone.utc) - timedelta(seconds=30)).strftime("%Y-%m-%dT%H:%M:%S")  # clear of the exclusive window end
    port = dashboard_server({ts[:10] + ".jsonl": capture_line(ts, app="alpha") + "\n"})
    result = _scope_page(port, """() => {
      const cols = ["ts", "app", "provider", "model", "api_calls", "cost"];
      const t = ["2026-11-15 10:00", "2026-11-15 10:15", "2026-11-15 10:30"];
      P = { daily: t.map(x => ({ ts: x, models: [] })), totals: { cost: 6, api_calls: 6 }, models: [], providers: {},
        apps: { a: { totals: { cost: 4, api_calls: 4 } }, b: { totals: { cost: 2, api_calls: 2 } } },
        series: { cols, rows: [[t[0], "a", "P", "m1", 1, 1], [t[0], "a", "P", "m2", 1, 1], [t[2], "a", "P", "m1", 2, 2], [t[1], "b", "P", "m1", 2, 2]] } };
      S.period = "h3";
      return spBuckets("app").map(b => ({ cost: b.cost, by: b.by }));
    }""", "/money?period=day")
    assert [b["cost"] for b in result] == [2, 2, 2]
    assert [b["by"] for b in result] == [{"a": 2}, {"b": 2}, {"a": 2}]


@pytest.mark.e2e
def test_spend_over_time_keeps_empty_buckets_for_model_and_provider(dashboard_server, capture_line):
    ts = (datetime.now(timezone.utc) - timedelta(seconds=30)).strftime("%Y-%m-%dT%H:%M:%S")  # clear of the exclusive window end
    port = dashboard_server({ts[:10] + ".jsonl": capture_line(ts, app="alpha") + "\n"})
    result = _scope_page(port, """() => {
      const t = ["2026-11-15 10:00", "2026-11-15 10:15", "2026-11-15 10:30"];
      const m = { name: "P-m1", provider: "P", cost: 2 };
      P = { daily: [{ ts: t[0], models: [] }, { ts: t[1], models: [m] }, { ts: t[2], models: [] }], totals: { cost: 2, api_calls: 1 },
        models: [], providers: {}, apps: {}, series: { cols: ["ts", "app", "provider", "model", "cost"], rows: [[t[1], "alpha", "P", "P-m1", 2]] } };
      S.period = "h3";
      const costs = dim => spBuckets(dim).map(b => b.cost);
      return { model: costs("model"), provider: costs("provider") };
    }""", "/money?period=day")
    assert result["model"] == [0, 2, 0]
    assert result["provider"] == [0, 2, 0]
