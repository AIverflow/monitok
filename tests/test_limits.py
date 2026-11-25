"""Subscription limits in the dashboard: the parser keeps only valid ``limits``, the
series per (provider, window), the API table and latest reads, the format monitor,
and the browser check that the card shows with reads and does not exist without them."""

from __future__ import annotations

import json
import re
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from monitok import aggregator, config, parser_mitm, presenter, server

NOW = datetime(2026, 11, 25, 12, 0, 0)


def _epoch(dt: datetime) -> int:
    return int(dt.replace(tzinfo=timezone.utc).timestamp())


def _stamp(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%S")


def _window(name: str = "5h", used: float = 27.0, resets: datetime | None = None) -> dict:
    return {"window": name, "used_pct": used, **({"resets_at": _epoch(resets)} if resets else {})}


@pytest.fixture()
def line(capture_line):
    """One capture line, with ``limits`` when given."""
    def _line(ts: datetime, limits=None, provider: str = "anthropic", **kw) -> str:
        kw.setdefault("model", "claude-sonnet-5-5" if provider == "anthropic" else "gpt-6-luna")
        raw = json.loads(capture_line(_stamp(ts), provider=provider, **kw))
        if limits is not None:
            raw["limits"] = limits
        return json.dumps(raw)
    return _line


def _record(ts: datetime, limits=None, provider: str = "Anthropic", tokens_out: int = 20, status: int = 200) -> dict:
    return {"ts": _stamp(ts), "provider": provider, "tokens_out": tokens_out, "status": status,
            **({"limits": limits} if limits else {})}


# -- parser ------------------------------------------------------------------


def test_parser_keeps_valid_limits(tmp_path, line):
    windows = [{"window": "5h", "used_pct": 27.0, "resets_at": 1795643071, "window_min": 300},
               {"window": "7d", "used_pct": 15, "status": "allowed_warning"}]
    path = tmp_path / "2026-11-25.jsonl"
    path.write_text(line(NOW, windows) + "\n")
    (record,), _ = parser_mitm.parse(str(path))
    assert record["limits"] == windows


@pytest.mark.parametrize("limits", [
    None, [], {}, "5h", 5, [None, 1, "x"],
    [{"used_pct": 5}], [{"window": "5h"}], [{"window": 5, "used_pct": 5}],
    [{"window": "<b>", "used_pct": 5}], [{"window": "5h", "used_pct": "5"}],
    [{"window": "5h", "used_pct": True}], [{"window": "5h", "used_pct": -1}],
    [{"window": "5h", "used_pct": 1001}], [{"window": "5h", "used_pct": float("nan")}],
    [{"window": "5h", "used_pct": 10 ** 400}], [{"window": "5h" + "_x" * 40, "used_pct": 5}],
])
def test_parser_drops_invalid_limits_without_a_key(tmp_path, line, limits):
    raw = json.loads(line(NOW))
    raw["limits"] = limits
    path = tmp_path / "2026-11-25.jsonl"
    path.write_text(json.dumps(raw) + "\n" + line(NOW) + "\n")
    records, _ = parser_mitm.parse(str(path))
    assert len(records) == 2
    assert all("limits" not in r for r in records)
    assert records[0] == records[1]


def test_parser_drops_bad_fields_and_windows_only(tmp_path, line):
    path = tmp_path / "2026-11-25.jsonl"
    path.write_text(line(NOW, [
        {"window": "5h", "used_pct": 5, "resets_at": None, "window_min": -3, "status": "a b", "secret": "x"},
        {"window": "7d", "used_pct": "no"},
        {"window": "5h", "used_pct": 9},
    ]) + "\n")
    (record,), _ = parser_mitm.parse(str(path))
    assert record["limits"] == [{"window": "5h", "used_pct": 5}]


# -- series ------------------------------------------------------------------


def test_series_are_ts_ordered_per_provider_and_window():
    late, early = NOW, NOW - timedelta(hours=1)
    records = [
        _record(late, [_window("5h", 40, NOW), _window("7d", 11)]),
        _record(early, [_window("5h", 30, NOW)]),
        _record(early, [_window("5h", 2)], provider="OpenAI"),
        _record(late),
    ]
    snapshot = [{k: v for k, v in r.items()} for r in records]
    series, latest = aggregator.limits_series(records)
    assert series[("Anthropic", "5h")] == [(_stamp(early), 30, _epoch(NOW)), (_stamp(late), 40, _epoch(NOW))]
    assert series[("Anthropic", "7d")] == [(_stamp(late), 11, None)]
    assert latest[("Anthropic", "5h")] == (_stamp(late), 40, _epoch(NOW))
    assert latest[("OpenAI", "5h")] == (_stamp(early), 2, None)
    assert [{k: v for k, v in r.items() if k != "_dt"} for r in records] == snapshot


@pytest.mark.parametrize("window, age, resets_in, expired", [
    ("5h", 1, 60, False), ("5h", 1, 0, True), ("5h", 90, -1, True),
    ("5h", 299, None, False), ("5h", 300, None, True), ("7d_opus", 300, None, False), ("90m", 91, None, True),
])
def test_latest_expired(window, age, resets_in, expired):
    resets = None if resets_in is None else _epoch(NOW + timedelta(minutes=resets_in))
    point = (_stamp(NOW - timedelta(minutes=age)), 50, resets)
    assert aggregator.limit_expired(window, point, NOW) is expired


# -- resampling --------------------------------------------------------------


def _month_points(jitter: int = 0) -> list[tuple]:
    """A month of one 5h window, a read every 3 minutes; *jitter* shifts every other reset time."""
    start = NOW - timedelta(days=30)
    points = []
    for i in range(30 * 24 * 20):
        ts = start + timedelta(minutes=3 * i)
        period = i // 100                                   # 100 reads = one 5h period
        resets = _epoch(start + timedelta(hours=5 * (period + 1))) + (jitter if i % 2 else 0)
        points.append((_stamp(ts), i % 100, resets))
    return points


@pytest.mark.parametrize("jitter", [0, 2, -config.LIMITS_RESET_JITTER_S])
def test_resample_keeps_the_last_read_of_each_slot_and_period(jitter):
    points = _month_points(jitter)
    out = presenter.resample_limit_points(points, NOW - timedelta(days=30), NOW, 200)
    periods = len(points) // 100
    assert 200 <= len(out) <= 200 + periods
    assert set(out) <= set(points)                          # reads as they were: nothing averaged
    assert out == sorted(out)
    assert set(points[99::100]) <= set(out)                 # every period keeps its last read and reset time
    slot = timedelta(days=30) / 200
    keys = [(int((datetime.fromisoformat(ts) - (NOW - timedelta(days=30))) / slot), (resets - jitter // 2) // 18000)
            for ts, _used, resets in out]
    assert len(set(keys)) == len(out)


def test_resample_leaves_a_short_series_alone():
    points = _month_points()[:200]
    assert presenter.resample_limit_points(points, NOW - timedelta(days=30), NOW, 200) is points


def test_resample_missing_reset_times_make_one_period():
    points = [(_stamp(NOW - timedelta(minutes=500 - i)), i, None) for i in range(500)]
    out = presenter.resample_limit_points(points, NOW - timedelta(minutes=500), NOW, 10)
    assert [used for _ts, used, _resets in out] == list(range(49, 500, 50))


def test_reset_jitter_is_the_same_in_the_page():
    js = (Path(presenter.__file__).parent / "web" / "v4" / "charts" / "limits.js").read_text()
    (value,) = re.findall(r"const LIMIT_RESET_JITTER_S = (\d+);", js)
    assert int(value) == config.LIMITS_RESET_JITTER_S


# -- API ---------------------------------------------------------------------


def _get(port: int, query: str = "period=day") -> dict:
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/mitm-dashboard?{query}", timeout=30) as resp:
        return json.load(resp)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


def _log(lines: list[str]) -> dict[str, str]:
    return {_utcnow().strftime("%Y-%m-%d") + ".jsonl": "\n".join(lines) + "\n"}


def test_api_adds_no_limits_key_without_reads(dashboard_server, line):
    port = dashboard_server(_log([line(_utcnow() - timedelta(minutes=2))]))
    for period in config.PERIODS:
        body = _get(port, f"period={period}")
        assert "limits" not in body["periods"][period]
        assert "limits_latest" not in body["meta"] and "limits_alert_rows" not in body["meta"]
        assert body["meta"]["limits_alerts"] == 0


def test_api_table_scoped_by_provider_pills_only(dashboard_server, line):
    now = _utcnow()
    port = dashboard_server(_log([
        line(now - timedelta(minutes=30), [_window("5h", 20, now - timedelta(minutes=10))], app="a"),
        line(now - timedelta(minutes=5), [_window("5h", 3, now + timedelta(hours=4))], app="b"),
        line(now - timedelta(minutes=20), [_window("7d", 44, now - timedelta(minutes=1))], provider="openai", app="a"),
    ]))
    body = _get(port)
    table = body["periods"]["day"]["limits"]
    assert table["cols"] == ["ts", "provider", "window", "used_pct", "resets_at"]
    assert [row[1:4] for row in table["rows"]] == [["Anthropic", "5h", 20.0], ["OpenAI", "7d", 44.0], ["Anthropic", "5h", 3.0]]
    latest = {(x["provider"], x["window"]): x for x in body["meta"]["limits_latest"]}
    assert latest[("Anthropic", "5h")]["used_pct"] == 3.0 and latest[("Anthropic", "5h")]["expired"] is False
    assert latest[("OpenAI", "7d")]["expired"] is True
    # app and model pills leave the account's limits alone; provider pills scope them
    assert _get(port, "period=day&apps=b")["periods"]["day"]["limits"] == table
    assert _get(port, "period=day&models=nothing")["periods"]["day"]["limits"] == table
    only = _get(port, "period=day&providers=OpenAI")
    assert [row[1] for row in only["periods"]["day"]["limits"]["rows"]] == ["OpenAI"]
    assert [x["provider"] for x in only["meta"]["limits_latest"]] == ["OpenAI"]
    none = _get(port, "period=day&providers=DeepSeek")
    assert "limits" not in none["periods"]["day"] and "limits_latest" not in none["meta"]


def test_api_past_window_reports_the_newest_read(dashboard_server, line):
    now = _utcnow()
    old = now - timedelta(hours=10)
    port = dashboard_server(_log([
        line(old, [_window("7d", 10, now + timedelta(days=3))]),
        line(now - timedelta(minutes=1), [_window("7d", 60, now + timedelta(days=3))]),
    ]))
    z = lambda dt: dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    body = _get(port, f"from={z(old - timedelta(hours=1))}&to={z(old + timedelta(hours=1))}")
    (table,) = [p["limits"] for p in body["periods"].values()]
    assert [row[3] for row in table["rows"]] == [10.0]
    assert [x["used_pct"] for x in body["meta"]["limits_latest"]] == [60.0]


def test_api_thins_the_table_but_not_the_latest_read(dashboard_server, line):
    now = _utcnow()
    resets = now + timedelta(hours=1)
    reads = [line(now - timedelta(seconds=1200 - 2 * i), [_window("5h", i / 10, resets)]) for i in range(500)]
    body = _get(dashboard_server(_log(reads)), "period=h1")
    rows = body["periods"]["h1"]["limits"]["rows"]
    assert 50 < len(rows) <= 70                              # 500 reads in 20 min, slots of 18 s
    assert rows[-1][3] == 49.9
    (latest,) = body["meta"]["limits_latest"]
    assert (latest["used_pct"], latest["ts"]) == (49.9, rows[-1][0])


# -- format monitor ------------------------------------------------------------


def _gaps(records: list[dict]) -> list[tuple]:
    rows = aggregator.limit_gaps(records, NOW, timedelta(days=7), timedelta(hours=24))
    return [(r["provider"], r["window"]) for r in rows]


def test_alert_silent_window_fires_and_clears():
    read = _record(NOW - timedelta(hours=30), [_window()])
    chat = _record(NOW - timedelta(hours=1))
    assert _gaps([read, chat]) == [("Anthropic", "5h")]
    assert _gaps([read, chat, _record(NOW - timedelta(minutes=5), [_window()])]) == []
    assert _gaps([read]) == []                                    # the provider was not used
    assert _gaps([read, _record(NOW - timedelta(hours=1), provider="OpenAI")]) == []
    assert _gaps([read, _record(NOW - timedelta(hours=25))]) == []  # no chat in the silent span
    assert _gaps([_record(NOW - timedelta(days=8), [_window()]), chat]) == []  # too old to expect more


@pytest.mark.parametrize("tokens_out, status", [(0, 200), (20, 429), (20, 500)])
def test_alert_ignores_calls_that_are_not_chats(tokens_out, status):
    read = _record(NOW - timedelta(hours=30), [_window()])
    assert _gaps([read, _record(NOW - timedelta(hours=1), tokens_out=tokens_out, status=status)]) == []


def test_alert_counts_websocket_chats_without_status():
    read = _record(NOW - timedelta(hours=30), [_window()])
    assert _gaps([read, _record(NOW - timedelta(hours=1), status=0)]) == [("Anthropic", "5h")]


def _skipped(day: str, unparsed: dict, host: str = "api.anthropic.com") -> str:
    return json.dumps({"day": day, "skipped": {}, "limits_watch": {host: {"seen": 1, "missing": 0, "unparsed": unparsed}}})


def test_alert_unparsed_names_from_the_last_two_files(tmp_path, monkeypatch):
    (tmp_path / "skipped-2026-11-22.json").write_text(_skipped("2026-11-22", {"too-old-reset": 9}))
    (tmp_path / "skipped-2026-11-24.json").write_text(_skipped("2026-11-24", {
        "anthropic-ratelimit-unified-5h-usage": 2, "anthropic-ratelimit-unified-fallback": 5, "zero-reset": 0}))
    (tmp_path / "skipped-2026-11-25.json").write_text(_skipped("2026-11-25", {
        "anthropic-ratelimit-unified-5h-usage": 3, "anthropic-ratelimit-unified-grace-status": 1,
        "anthropic-ratelimit-unified-grace-5h-utilization": 1,
        "anthropic-ratelimit-unified-grace-7d-utilization": 1}))
    assert server._unparsed_limit_names(str(tmp_path)) == [
        {"host": "api.anthropic.com", "name": "anthropic-ratelimit-unified-5h-usage", "count": 5,
         "days": ["2026-11-24", "2026-11-25"]},
        {"host": "api.anthropic.com", "name": "anthropic-ratelimit-unified-grace-7d-utilization", "count": 1,
         "days": ["2026-11-25"]},
    ]


def test_alert_ignores_names_in_the_ignore_list(tmp_path):
    (tmp_path / "skipped-2026-11-25.json").write_text(json.dumps({"day": "2026-11-25", "skipped": {}, "limits_watch": {
        "api.anthropic.com": {"seen": 1, "missing": 0, "unparsed": {
            name: 4 for name in config.LIMITS_ALERT_IGNORED if name.startswith("anthropic-")}},
        "chatgpt.com": {"seen": 1, "missing": 0, "unparsed": {
            name: 4 for name in config.LIMITS_ALERT_IGNORED if name.startswith("x-codex-")}},
    }}))
    assert server._unparsed_limit_names(str(tmp_path)) == []


@pytest.mark.parametrize("content", [
    b"", b"{not json", b"\xff\xfe", b"[1]", b"null", b'{"day": "x", "skipped": {"a": 1}}',
    b'{"limits_watch": 3}', b'{"limits_watch": {"h": 1}}', b'{"limits_watch": {"h": {"unparsed": [1]}}}',
    b'{"limits_watch": {"h": {"unparsed": {"a-reset": "2", "b-reset": true, "c-reset": -1}}}}',
    b"[" * 100000,
])
def test_alert_survives_bad_skipped_files(tmp_path, content):
    (tmp_path / "skipped-2026-11-25.json").write_bytes(content)
    (tmp_path / "skipped-2026-11-24.json").mkdir()
    assert server._unparsed_limit_names(str(tmp_path)) == []
    assert server._unparsed_limit_names(str(tmp_path / "missing")) == []


def test_api_alert_count_and_rows(dashboard_server, line, tmp_path):
    now = _utcnow()
    files = _log([line(now - timedelta(hours=30), [_window()]), line(now - timedelta(minutes=2))])
    files["skipped-2026-11-25.json"] = _skipped("2026-11-25", {"x-new-reset": 1})
    port = dashboard_server(files)
    meta = _get(port, "period=h1&providers=DeepSeek")["meta"]   # a monitor: window and pills do not matter
    assert meta["limits_alerts"] == 2
    assert [r["kind"] for r in meta["limits_alert_rows"]] == ["silent", "unparsed"]


# -- browser -----------------------------------------------------------------


def _browse(port: int, path: str, check) -> None:
    sync_api = pytest.importorskip("playwright.sync_api")
    with sync_api.sync_playwright() as p:  # sync_playwright: conftest tags this e2e
        browser = p.chromium.launch(args=["--disable-gpu", "--disable-dev-shm-usage"])
        try:
            page = browser.new_page(viewport={"width": 1400, "height": 900})
            errors: list[str] = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.goto(f"http://127.0.0.1:{port}{path}", wait_until="networkidle")
            check(page)
            assert errors == []
        finally:
            browser.close()


@pytest.mark.e2e
def test_limits_card_renders_with_reads(dashboard_server, line):
    now = _utcnow()
    soon, later = now + timedelta(hours=2, minutes=14, seconds=50), now + timedelta(days=3, minutes=30)
    jitter = timedelta(seconds=2)
    codex_later = later + timedelta(hours=5, minutes=6)   # the two accounts reset their week at different times
    port = dashboard_server(_log([
        line(now - timedelta(minutes=50), [_window("5h", 80, now - timedelta(minutes=30)), _window("7d", 20, later)]),
        line(now - timedelta(minutes=40), [_window("5h", 90, now - timedelta(minutes=30)), _window("7d", 21, later + jitter)]),
        line(now - timedelta(minutes=20), [_window("5h", 4, soon)]),
        line(now - timedelta(minutes=6, seconds=5), [_window("5h", 27, soon - jitter)]),
        line(now - timedelta(minutes=25), [_window("5h", 66, now - timedelta(minutes=5))], provider="openai"),
        line(now - timedelta(minutes=3, seconds=5), [_window("7d", 15, codex_later)], provider="openai"),
    ]))

    def check(page):
        card = page.locator("#limitsCard")
        card.wait_for()
        claude_line, codex_line = card.locator(".limit-line").all_text_contents()
        # one read age per line, the older of the windows' (Claude 7d 40 min, 5h 6 min)
        assert claude_line.split() == ("Claude 5h 27 %, resets in 2 h 14 min 7d 21 %, resets in 3 d 0 h "
                                       "· read 40 min ago").split()
        assert codex_line.split() == "Codex 5h reset, not read since 7d 15 %, resets in 3 d 5 h · read 25 min ago".split()
        for width in (1280, 1400):   # one text row per provider in the half-width card
            page.set_viewport_size({"width": width, "height": 900})
            page.wait_for_function("() => document.querySelector('#limitsCard svg.limit-chart').getBoundingClientRect().width"
                                   " <= document.querySelector('#limitsCard').clientWidth")
            assert all(box < 24 for box in card.locator(".limit-line").evaluate_all(
                "els => els.map(e => e.getBoundingClientRect().height)")), width
        half, full = card.bounding_box()["width"], page.locator("#money").bounding_box()["width"]
        assert half == pytest.approx((full - 12) / 2, abs=2)
        # right column of the Burn-up row, under "Spend over time"
        assert page.locator("#row-burnup > .card > h3").evaluate_all("els => els.map(e => e.childNodes[0].textContent)") == [
            "Burn-up — cumulative spend vs previous period", "Subscription limits"]
        burnup, own = page.locator("#row-burnup > .card").first.bounding_box(), card.bounding_box()
        assert own["y"] == pytest.approx(burnup["y"], abs=1) and own["x"] == pytest.approx(burnup["x"] + burnup["width"] + 12, abs=2)
        assert card.locator(".limit-who").first.evaluate("e => getComputedStyle(e).color") == page.evaluate(
            "() => { const p = document.createElement('i'); p.style.color = 'var(--muted)'; document.body.appendChild(p);"
            " return getComputedStyle(p).color; }")
        # source switches: a click hides a source (line and curves), and the choice survives a reload
        card.locator('#limitSeg button[data-src="Codex"]').click()
        assert card.locator(".limit-line").count() == 1 and card.locator('[data-limit^="Codex"]').count() == 0
        page.reload(wait_until="networkidle")
        card.locator("line.limit-week").first.wait_for(state="attached")
        assert card.locator('#limitSeg button[data-src="Codex"]').get_attribute("aria-pressed") == "false"
        assert card.locator(".limit-line").count() == 1
        card.locator('#limitSeg button[data-src="Codex"]').click()
        assert card.locator(".limit-line").count() == 2 and card.locator('[data-limit^="Codex"]').count() == 2
        # week counter: one line per source with a 7-day window, each in its own colour and ending at its own reset
        week = lambda src: card.locator(f'line.limit-week[data-week="{src}"]')
        assert week("Claude").count() >= 1 and week("Codex").count() >= 1 and "Week" not in card.locator(".limit-lines").inner_text()
        colour = lambda src: week(src).first.get_attribute("stroke")
        assert colour("Claude") != colour("Codex") and colour("Claude") == page.evaluate("() => providerColor('Anthropic')")
        card.locator(".limit-hit").hover()
        tip = page.locator("body").inner_text()
        assert "Claude week elapsed" in tip and "Codex week elapsed" in tip
        # a source switched off loses its week line too
        card.locator('#limitSeg button[data-src="Codex"]').click()
        assert week("Codex").count() == 0 and week("Claude").count() >= 1
        card.locator('#limitSeg button[data-src="Codex"]').click()
        assert week("Codex").count() >= 1
        claude = card.locator('[data-limit="Claude 5h"]')
        assert claude.locator(".limit-reset").count() == 1
        assert claude.locator("path.limit-run").count() == 2   # one path per period: nothing crosses the reset
        # a reset time that moves by a few seconds is the same period
        weekly = card.locator('[data-limit="Claude 7d"]')
        assert weekly.locator(".limit-reset").count() == 0 and weekly.locator("path.limit-run").count() == 1
        assert "100 %" in card.locator("svg.limit-chart text").all_text_contents()

    _browse(port, "/money?period=day", check)


@pytest.mark.e2e
def test_limits_card_absent_without_reads(dashboard_server, line):
    port = dashboard_server(_log([line(_utcnow() - timedelta(minutes=2))]))

    def check(page):
        page.locator("#row-burnup .card").first.wait_for()
        assert page.locator("#limitsCard").count() == 0
        # Burn-up keeps one column, the right one stays empty
        assert page.locator("#row-burnup > *").count() == 1
        burnup, full = page.locator("#row-burnup > .card").bounding_box(), page.locator("#money").bounding_box()
        assert burnup["width"] == pytest.approx((full["width"] - 12) / 2, abs=2) and burnup["x"] == pytest.approx(full["x"], abs=1)
        assert page.get_by_text("Subscription limits").count() == 0

    _browse(port, "/money?period=day", check)


@pytest.mark.e2e
def test_limits_alert_listed_on_health(dashboard_server, line):
    now = _utcnow()
    port = dashboard_server(_log([line(now - timedelta(hours=30), [_window()]), line(now - timedelta(minutes=2))]))

    def check(page):
        page.locator("#limitAlertsCard").wait_for()
        (row,) = page.locator("#limitAlertsCard .limit-alert").all_text_contents()
        assert "Claude 5h" in row and "No limit read since" in row

    _browse(port, "/health?period=day", check)


@pytest.mark.e2e
def test_limits_alert_card_empty_with_reads_and_absent_without(dashboard_server, line):
    now = _utcnow()
    port = dashboard_server(_log([line(now - timedelta(minutes=2), [_window("5h", 5, now + timedelta(hours=1))])]))

    def empty(page):
        page.locator("#limitAlertsCard").wait_for()
        assert page.locator("#limitAlertsCard .limit-alert").count() == 0
        assert "No alert." in page.locator("#limitAlertsCard").inner_text()

    _browse(port, "/health?period=day", empty)

    def absent(page):
        page.locator("#row-a .card").first.wait_for()
        assert page.locator("#limitAlertsCard").count() == 0

    _browse(port, "/health?period=day&providers=DeepSeek", absent)


@pytest.mark.e2e
def test_week_starts_at_each_sources_own_reset(dashboard_server, line):
    now = _utcnow()
    port = dashboard_server(_log([line(now - timedelta(minutes=2))]))

    def check(page):
        page.locator("#row-burnup .card").first.wait_for()
        r = page.evaluate("""() => {
            const week = 7 * 864e5, iso = ms => new Date(ms).toISOString().slice(0, 16);
            const claude = Date.UTC(2026, 10, 29, 11, 0) / 1000, codex = Date.UTC(2026, 10, 30, 19, 6) / 1000;   // Sun 11:00Z, Mon 19:06Z
            const mk = (...resets) => resets.map(resets_at => ({ resets_at }));
            const a = limitWeeks(mk(claude - 7 * 86400 - 1, claude - 7 * 86400, claude, claude + 1), null);   // jitter = one period
            const b = limitWeeks(mk(codex - 7 * 86400, codex), { resets_at: codex });
            const none = limitWeeks([{ resets_at: null }], null);
            return { a: a.map(w => [iso(w.start), iso(w.end)]), b: b.map(w => [iso(w.start), iso(w.end)]), none,
                     pct: limitWeekPct(b, b[1].start + week / 4), outside: limitWeekPct(b, b[1].end),
                     win: ["7d", "7d_x", "5h", "1440m"].map(limitIsWeek) };
        }""")
        assert r["a"] == [["2026-11-15T11:00", "2026-11-22T11:00"], ["2026-11-22T11:00", "2026-11-29T11:00"]]
        assert r["b"] == [["2026-11-16T19:06", "2026-11-23T19:06"], ["2026-11-23T19:06", "2026-11-30T19:06"]]
        assert r["none"] == [] and r["pct"] == pytest.approx(25) and r["outside"] is None
        assert r["win"] == [True, True, False, False]

    _browse(port, "/money?period=day", check)


@pytest.mark.e2e
def test_no_week_line_without_a_seven_day_window(dashboard_server, line):
    now = _utcnow()
    soon = now + timedelta(hours=2)
    port = dashboard_server(_log([
        line(now - timedelta(minutes=30), [_window("5h", 10, soon)]),
        line(now - timedelta(minutes=20), [_window("1440m", 5, now + timedelta(hours=5))], provider="openai"),
    ]))

    def check(page):
        card = page.locator("#limitsCard")
        card.wait_for()
        card.locator('#limitSeg button[data-src="Images"]').click()   # Images is off by default
        card.locator('[data-limit="Images 24h"]').wait_for(state="attached")
        assert card.locator("line.limit-week").count() == 0 and card.locator("path.limit-week-area").count() == 0

    _browse(port, "/money?period=day", check)
