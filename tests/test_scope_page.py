"""/scope page smoke: renders every chart from real API data with no JS error,
and a filter click + period switch re-render cleanly (server-side filtering, relative API URL)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

playwright = pytest.importorskip("playwright")  # graceful skip if not installed
from playwright.sync_api import sync_playwright

from monitok import config
from tests.conftest import DEV_PAGES, needs_dev_pages

LAUNCH_ARGS = ["--disable-dev-shm-usage", "--disable-gpu"]


def test_scope_pricing_states_are_explicit_in_ui_sources():
    root = Path(__file__).parent.parent
    filters = (root / "monitok/web/v4/filters.js").read_text()
    app = (root / "monitok/web/v4/app.js").read_text()
    table = (root / "monitok/web/v4/charts/app-model-table.js").read_text()
    scope = (root / "monitok/web/v4/v4-scope.html").read_text()
    pricing = (root / "monitok/web/v4/v4-pricing.html").read_text()

    assert "verified free models" in filters and "freeCalls === m.calls" in filters
    assert all(f"m.{field}" in filters for field in (
        "in_per_mtok", "out_per_mtok", "cache_read_per_mtok", "cache_write_per_mtok",
    ))
    assert "g.every(v => v != null)" in app and 'mark.textContent = "?"' in app
    assert 'r.freeCalls === r.calls ? "Free"' in table
    assert 'r.value == null ? "muted" : scoreCls(r.value)[0]' in table
    assert '"nil"' in table and "unpriced" in table
    assert "Verified free calls" in scope and "reported" in scope and "estimated" in scope
    assert 'r.unpriced_calls > 0 ? "unpriced"' in pricing
    assert '["unpriced_calls", "Unpriced calls", 1]' in pricing


def test_kpi_small_rate_change_and_zero_baseline(dashboard_server, capture_line):
    ts = (datetime.now(timezone.utc) - timedelta(seconds=30)).strftime("%Y-%m-%dT%H:%M:%S")
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d") + ".jsonl"
    port = dashboard_server({today: capture_line(ts, app="alpha", model="deepseek-v4-flash", provider="deepseek") + "\n"})
    with sync_playwright() as p:
        browser = p.chromium.launch(args=LAUNCH_ARGS)
        try:
            page = browser.new_page()
            page.goto(f"http://127.0.0.1:{port}/scope?period=day", wait_until="networkidle")
            page.wait_for_selector("#kpis .kpi")
            page.evaluate("""() => {
              P.totals.api_calls = 1000; P.totals.errors = 4; P.totals.error_rate = 0.004;
              P.previous_period = { ...P.previous_period, api_calls: 1000, errors: 0, total_cost: 0, comparison: {} };
              P.totals.cost = 1; kpis();
            }""")
            error = page.locator('#kpis .kpi').filter(has=page.locator('.l', has_text='Error rate'))
            spend = page.locator('#kpis .kpi').filter(has=page.locator('.l', has_text='Spend')).first
            assert error.locator('.d').inner_text() == '▲ 0.4 pt'
            assert page.locator('#kpis .kpi-group-title').count() == 0
            assert page.locator('#kpis .kpi .l').all_text_contents()[:6] == ['Spend', 'Cost per call', 'Calls', 'Uncached input', 'Error rate', 'Latency p95']
            assert spend.locator('.d').inner_text() == 'new'
        finally:
            browser.close()


def test_grouped_daily_dimensions_sum_and_align_by_timestamp(dashboard_server, capture_line):
    """App, provider and model charts retain the same bucket totals with sparse app buckets."""
    port = dashboard_server(_one_call_files(capture_line))
    with sync_playwright() as p:
        browser = p.chromium.launch(args=LAUNCH_ARGS)
        try:
            page = browser.new_page(viewport={"width": 1200, "height": 800})
            page.goto(f"http://127.0.0.1:{port}/scope?period=day", wait_until="networkidle")
            page.wait_for_function("() => !document.querySelector('#main').classList.contains('busy')", timeout=15000)
            result = page.evaluate("""() => {
              const t1 = "2026-11-15 10:00", t2 = "2026-11-15 10:15";
              const m1 = { name: "DE-same-model", provider: "DeepSeek", cost: 4, api_calls: 2 };
              const m2 = { name: "OA-same-model", provider: "OpenAI", cost: 2, api_calls: 1 };
              const m3 = { name: "DE-same-model", provider: "DeepSeek", cost: 1, api_calls: 1 };
              P = { daily: [{ ts: t1, cost: 6, api_calls: 3, models: [m1, m2] }, { ts: t2, cost: 1, api_calls: 1, models: [m3] }],
                totals: { cost: 7, api_calls: 4 },
                models: [{ ...m1, cost: 5, api_calls: 3 }, { ...m2 }],
                providers: { DeepSeek: { cost: 5, api_calls: 3 }, OpenAI: { cost: 2, api_calls: 1 } },
                apps: { hermes: { totals: { cost: 4, api_calls: 2 } }, cursor: { totals: { cost: 3, api_calls: 2 } } },
                series: { cols: ["ts", "app", "provider", "model", "api_calls", "cost"], rows: [
                  [t1, "hermes", "DeepSeek", "DE-same-model", 2, 4],
                  [t1, "cursor", "OpenAI", "OA-same-model", 1, 2],
                  [t2, "cursor", "DeepSeek", "DE-same-model", 1, 1]] } };
              return Object.fromEntries(["app", "provider", "model"].map(d => {
                const g = groupedDaily(d, MEAS.cost);
                return [d, { totals: g.entities.map(e => e.total).sort((a, b) => b - a),
                  buckets: g.buckets.map((_, i) => g.entities.reduce((s, e) => s + e.values[i], 0)),
                  sparseApp: d === "app" ? g.entities.find(e => e.key === "hermes").values : null }];
              }));
            }""")
        finally:
            browser.close()

    for dimension in ("app", "provider", "model"):
        assert result[dimension]["buckets"] == pytest.approx([6, 1])
        assert sum(result[dimension]["totals"]) == pytest.approx(7)
    assert result["app"]["sparseApp"] == [4, 0]
    assert result["model"]["totals"] == [5, 2]


def test_scope_renders_without_js_error(dashboard_server, capture_line):
    ts = (datetime.now(timezone.utc) - timedelta(seconds=30)).strftime("%Y-%m-%dT%H:%M:%S")  # clear of the exclusive window end
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d") + ".jsonl"
    lines = [capture_line(ts, app="hermes", model="deepseek-v4-flash", provider="deepseek", cost=0.01) for _ in range(3)]
    lines += [capture_line(ts, app="claude", model="claude-sonnet-5-5", provider="anthropic", cost=0.02) for _ in range(2)]
    port = dashboard_server({today: "\n".join(lines) + "\n"})

    with sync_playwright() as p:
        browser = p.chromium.launch(args=LAUNCH_ARGS)
        try:
            page = browser.new_page(viewport={"width": 1400, "height": 900})
            errors: list[str] = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
            api_urls: list[str] = []
            page.on("request", lambda r: api_urls.append(r.url) if "/api/mitm-dashboard" in r.url else None)

            page.goto(f"http://127.0.0.1:{port}/scope?period=day", wait_until="networkidle")
            # chart paths: "attached", not "visible". In the first hours of the local day a line has one
            # bucket, so its path is zero-size and Playwright never counts it as visible.
            for sel in ("#timeline path", "#costModel path", "#tokens path"):
                page.wait_for_selector(sel, state="attached", timeout=15000)
            for sel in ("#kpis .kpi", "#mx tr"):
                page.wait_for_selector(sel, timeout=15000)

            # no "Head to head" section any more; the scorecard is the shared table
            assert page.locator("#lineup").count() == 0 and "Head to head" not in page.inner_text("main")
            assert page.locator(".sec", has_text="Usage scorecard").count() == 1

            # 12 KPI tiles, each with a value
            assert page.locator("#kpis .kpi").count() == 12
            assert all(v.strip() for v in page.locator("#kpis .kpi .v").all_inner_texts())

            # "Where it goes": app -> provider -> model alluvial; nodes per dimension, hover tip, Cost | Calls switch
            page.wait_for_selector("#flow rect[data-node]", timeout=15000)
            for dim in ("app", "provider", "model"):
                assert page.locator(f'#flow rect[data-node^="{dim}:"]').count() >= 1, dim
            assert "$" in page.locator("#flow .sk-amt").first.text_content()
            page.hover("#flow rect[data-node]")
            assert "%" in page.locator("#tip").inner_text()
            page.mouse.move(0, 0)
            page.click('#flowSeg button[data-m="calls"]')
            assert "$" not in page.locator("#flow .sk-amt").first.text_content()
            page.reload(wait_until="networkidle")
            page.wait_for_selector("#flow .sk-amt", timeout=15000)
            assert "$" not in page.locator("#flow .sk-amt").first.text_content()
            page.click('#flowSeg button[data-m="cost"]')

            # folded by default; unfold persists (localStorage) across a reload
            assert page.evaluate("() => document.querySelector('#scope').classList.contains('collapsed')")
            page.click("#toggleScope")
            assert not page.evaluate("() => document.querySelector('#scope').classList.contains('collapsed')")
            page.reload(wait_until="networkidle")
            page.wait_for_selector("#col-apps .row", timeout=15000)
            assert not page.evaluate("() => document.querySelector('#scope').classList.contains('collapsed')")

            # filter: keep only one app -> server-side refetch carries the param, page re-renders
            before = len(api_urls)
            page.click('#col-apps .row:first-child .only', force=True)
            page.wait_for_function("n => performance.getEntriesByType('resource').filter(r => r.name.includes('apps=')).length > 0", arg=0, timeout=10000)
            page.wait_for_selector("#timeline path", state="attached", timeout=10000)
            assert len(api_urls) > before and any("apps=" in u for u in api_urls)

            # period switch re-renders
            page.click('#period button[data-p="week"]')
            page.wait_for_function("() => document.querySelector('#period button.on').dataset.p === 'week'")
            page.wait_for_selector("#timeline path", state="attached", timeout=10000)

            # shared header: nav keeps the query string, Month tab loads
            assert page.locator("header .nav a.on").inner_text() == "Scope"
            assert "period=" in page.locator('header .nav a:text("Money")').get_attribute("href")
            page.click('#period button[data-p="month"]')
            page.wait_for_function("() => document.querySelector('#period button.on').dataset.p === 'month'")
            page.wait_for_selector("#timeline path", state="attached", timeout=10000)

            # time nav: [>] disabled at offset 0, [<] refetches with offset=1, rolling periods hide it
            page.wait_for_function("() => document.querySelector('#tlabel').textContent === 'This month'", timeout=10000)
            assert page.locator("#tnext").is_disabled()
            page.click("#tprev")
            page.wait_for_function("() => document.querySelector('#tlabel').textContent !== 'This month' && document.querySelector('#tlabel').textContent !== ''", timeout=10000)
            assert any("offset=1" in u for u in api_urls) and "offset=1" in page.url
            assert page.locator("#tnext").is_enabled()
            # date picker -> offset (Paris calendar); future disabled via max; hidden for rolling periods
            page.click('#period button[data-p="day"]')
            page.wait_for_function("() => document.querySelector('#tlabel').textContent === 'Today'", timeout=10000)
            assert page.locator("#tdate").get_attribute("max") == page.evaluate("() => localYmd(new Date())")
            yest = page.evaluate("() => { const d = new Date(Date.now() - 864e5); return localYmd(d); }")
            page.fill("#tdate", yest)
            page.wait_for_function("() => location.search.includes('offset=1')", timeout=10000)
            assert page.evaluate("() => offsetForDate('2026-10-14', 'week', '2026-10-18')") == 0
            assert page.evaluate("() => offsetForDate('2026-10-11', 'week', '2026-10-18')") == 1
            assert page.evaluate("() => offsetForDate('2026-08-01', 'month', '2026-10-18')") == 2
            page.click('#period button[data-p="h1"]')
            page.wait_for_function("() => document.querySelector('#tnav').hidden")
            assert "offset" not in page.url

            assert all(u.startswith(f"http://127.0.0.1:{port}/") for u in api_urls), api_urls  # relative API URL
            assert errors == []
        finally:
            browser.close()


def test_scope_timeline_crosshairs_share_bucket(dashboard_server, capture_line):
    now = datetime.now(timezone.utc) - timedelta(seconds=30)  # clear of the exclusive window end
    today = now.strftime("%Y-%m-%d") + ".jsonl"
    lines = [capture_line((now - timedelta(minutes=5 * i)).strftime("%Y-%m-%dT%H:%M:%S"),
                          app="hermes", model="deepseek-v4-flash", provider="deepseek")
             for i in range(10)]
    port = dashboard_server({today: "\n".join(lines) + "\n"})

    with sync_playwright() as p:
        browser = p.chromium.launch(args=LAUNCH_ARGS)
        try:
            page = browser.new_page(viewport={"width": 1400, "height": 900})
            page.goto(f"http://127.0.0.1:{port}/scope?period=h1", wait_until="networkidle")
            page.wait_for_selector("#tokens rect[data-crosshair-hit]")
            assert page.locator("#timeline rect[data-crosshair]").count() == 1
            assert page.locator("#costModel rect[data-crosshair]").count() == 1
            assert page.locator("#tokens rect[data-crosshair]").count() == 1

            for source in ("timeline", "costModel", "tokens"):
                hit = page.locator(f"#{source} rect[data-crosshair-hit]")
                box = hit.bounding_box()
                assert box and box["width"] > 0
                for fraction, expected in ((0.01, 0), (0.99, None)):
                    hit.hover(position={"x": box["width"] * fraction, "y": box["height"] / 2})
                    indices = page.locator("rect[data-crosshair]").evaluate_all(
                        "nodes => nodes.map(node => node.getAttribute('data-index'))")
                    assert len(set(indices)) == 1 and indices[0] is not None, (source, fraction, indices)
                    if expected is not None:
                        assert indices[0] == str(expected)
                    elif fraction == 0.99:
                        assert all(page.locator(f"#{chart} rect[data-crosshair]").get_attribute("data-index") ==
                                   str(int(page.locator(f"#{chart} rect[data-crosshair]").get_attribute("data-count")) - 1)
                                   for chart in ("timeline", "costModel", "tokens"))
                    for chart, margin in (("timeline", 52), ("costModel", 52), ("tokens", 8)):
                        cross = page.locator(f"#{chart} rect[data-crosshair]")
                        x, width = float(cross.get_attribute("x")), float(cross.get_attribute("width"))
                        svg_width = page.locator(f"#{chart}").evaluate("node => node.clientWidth")
                        assert x >= margin and x + width <= svg_width + 0.01

            page.mouse.move(2, 2)
            assert page.locator("rect[data-crosshair][visibility='visible']").count() == 0
        finally:
            browser.close()


def test_scope_watch_errors_displays_episodes_and_filters_health(dashboard_server, capture_line):
    now = datetime.now(timezone.utc) - timedelta(seconds=30)  # clear of the exclusive window end
    today = now.strftime("%Y-%m-%d") + ".jsonl"
    lines = [
        capture_line((now - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%S"), app="alpha", provider="deepseek", status=503),
        capture_line((now - timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%S"), app="alpha", provider="deepseek", status=503),
        capture_line((now - timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%S"), app="alpha", provider="deepseek", status=200),
        capture_line((now - timedelta(minutes=20)).strftime("%Y-%m-%dT%H:%M:%S"), app="beta", provider="anthropic", status=429),
    ]
    port = dashboard_server({today: "\n".join(lines) + "\n"})

    with sync_playwright() as p:
        browser = p.chromium.launch(args=LAUNCH_ARGS)
        try:
            page = browser.new_page(viewport={"width": 1400, "height": 900})
            page.goto(f"http://127.0.0.1:{port}/scope?period=h3", wait_until="networkidle")
            rows = page.locator("#watchErrors tbody tr")
            assert rows.count() == 2
            first = rows.nth(0).locator("td").all_inner_texts()
            assert [first[0], first[1], first[3], first[4], first[5]] == ["alpha", "DeepSeek", "503 Service Unavailable", "2", "67%"]
            assert "deepseek-v4-flash" in first[2]   # Model column, after Provider
            assert page.locator("#watchErrors thead th").all_inner_texts()[:3] == ["App", "Provider", "Model"]
            assert first[-1].endswith("min ago")   # last error 30 min before the seed time
            assert rows.nth(1).locator("td").nth(0).inner_text() == "beta"
            assert rows.nth(1).locator("td").last.inner_text().endswith("min ago")
            rows.nth(1).click()
            page.wait_for_url("**/health?**")
            params = page.evaluate("Object.fromEntries(new URL(location.href).searchParams)")
            assert params["period"] == "h3" and params["apps"] == "beta" and params["providers"] == "Anthropic"
            assert params["models"] == "AN-deepseek-v4-flash"
        finally:
            browser.close()


@needs_dev_pages
def test_scope_token_model_bars_use_filtered_absolute_totals(dashboard_server, capture_line):
    now = datetime.now(timezone.utc) - timedelta(seconds=30)  # clear of the exclusive window end
    today = now.strftime("%Y-%m-%d") + ".jsonl"
    ts = now.strftime("%Y-%m-%dT%H:%M:%S")
    lines = [capture_line(ts, app="tokens", provider="deepseek", model=f"model-{i:02}",
                          tokens_in=1000 * (i + 1), tokens_out=100 * (i + 1),
                          cached_tokens=50 * (i + 1), cache_read_input_tokens=50 * (i + 1), cost=0.01 * (i + 1))
             for i in range(12)]
    port = dashboard_server({today: "\n".join(lines) + "\n"})

    with sync_playwright() as p:
        browser = p.chromium.launch(args=LAUNCH_ARGS)
        try:
            page = browser.new_page()
            for width, height in ((1400, 900), (390, 844)):
                page.set_viewport_size({"width": width, "height": height})
                for period in ("month", "week", "day", "h3", "h1"):
                    for model_filter in (None, "DE-model-11"):
                        query = f"period={period}" + (f"&models={model_filter}" if model_filter else "")
                        page.goto(f"http://127.0.0.1:{port}/to-improve?{query}", wait_until="networkidle")
                        page.wait_for_selector("#tokenModels svg[role=img]")
                        api_query = f"period={period}" + ("&offset=0" if period in ("month", "week", "day") else "")
                        if model_filter:
                            api_query += f"&models={model_filter}"
                        api_models = page.request.get(f"http://127.0.0.1:{port}/api/mitm-dashboard?{api_query}").json()["periods"][period]["models"]
                        totals = {m["name"]: [m["tokens_in_uncached"], m["tokens_out"],
                                   m["tokens_cache_read"] + m["tokens_cache_hit"], m["tokens_cache_write"]]
                                  for m in api_models}
                        costs = {m["name"]: sum(m.get(field, 0) for field in
                                 ("cost_in", "cost_out", "cost_cache_read", "cost_cache_write", "cost_unsplit")) for m in api_models}
                        expected = sorted(totals, key=lambda name: (-costs[name], -sum(totals[name]), name))
                        expected_top = expected[:10]
                        actual = page.locator("#tokenModels .token-count-table tbody tr").evaluate_all(
                            "rows => Object.fromEntries(rows.map(row => [row.dataset.model, "
                            "['input','output','cacheRead','cacheWrite','volume'].map(key => Number(row.dataset[key]))]))")
                        if model_filter:
                            assert list(actual) == [model_filter]
                        else:
                            assert list(actual) == expected_top + ["Other"]
                        for name in expected_top if not model_filter else [model_filter]:
                            values = totals[name]
                            assert actual[name][:4] == values
                            assert actual[name][4] == sum(values)
                        if len(expected) > 10 and not model_filter:
                            expected_other = [sum(totals[name][i] for name in expected[10:]) for i in range(4)]
                            assert actual["Other"][:4] == expected_other
                            assert actual["Other"][4] == sum(expected_other)
                        chart = page.locator("#tokenModels .token-model-chart g[data-model]").evaluate_all(
                            "rows => rows.map(row => ({name: row.dataset.model, cost: Number(row.dataset.cost), "
                            "tokenWidth: [...row.querySelectorAll('[data-measure=tokens]')].reduce((n, r) => n + Number(r.getAttribute('width')), 0), "
                            "costWidth: [...row.querySelectorAll('[data-measure=cost]')].reduce((n, r) => n + Number(r.getAttribute('width')), 0)}))")
                        expected_costs = [costs[name] for name in expected_top]
                        if len(expected) > 10:
                            expected_costs.append(sum(costs[name] for name in expected[10:]))
                        max_cost = max(expected_costs)
                        for row, cost in zip(chart, expected_costs):
                            assert row["cost"] == pytest.approx(cost)
                            assert row["tokenWidth"] == pytest.approx(220)
                            assert row["costWidth"] == pytest.approx(220 * cost / max_cost)
                        swatches = page.locator("#tokenModels .token-model-chart g[data-model] rect[data-swatch]").evaluate_all(
                            "rects => rects.map(r => r.getAttribute('fill'))")
                        assert len(swatches) == len(chart) and all(swatches)
                        assert page.locator("#tokenModels .token-count-table tbody tr td:first-child span").count() == len(chart)
                        if width < 700:
                            assert page.locator("#tokenModels .token-model-scroll").first.evaluate(
                                "el => el.scrollWidth > el.clientWidth")
                        assert "Reasoning" not in page.locator("#tokenModels .token-model-legend").inner_text()
        finally:
            browser.close()


def test_scope_added_blocks_cover_periods_filters_and_viewports(dashboard_server, capture_line):
    now = datetime.now(timezone.utc) - timedelta(seconds=30)  # clear of the exclusive window end
    today = now.strftime("%Y-%m-%d") + ".jsonl"
    ts = now.strftime("%Y-%m-%dT%H:%M:%S")
    lines = [
        capture_line(ts, app="alpha", provider="deepseek", model="deepseek-v4-flash", status=503,
                     tokens_in=1000, tokens_out=200, cached_tokens=100, cache_read_input_tokens=100, cost=0.01),
        capture_line(ts, app="beta", provider="anthropic", model="claude-sonnet-5-5", status=200,
                     tokens_in=500, tokens_out=100, cost=0.02),
    ]
    port = dashboard_server({today: "\n".join(lines) + "\n"})

    with sync_playwright() as p:
        browser = p.chromium.launch(args=LAUNCH_ARGS)
        try:
            page = browser.new_page()
            errors: list[str] = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            for width, height in ((1400, 900), (390, 844)):
                page.set_viewport_size({"width": width, "height": height})
                for period in ("month", "week", "day", "h3", "h1"):
                    for app_filter in (None, "alpha"):
                        query = f"period={period}" + ("&apps=alpha" if app_filter else "")
                        page.goto(f"http://127.0.0.1:{port}/scope?{query}", wait_until="networkidle")
                        page.wait_for_selector("#timeline rect[data-crosshair-hit]")
                        assert page.locator("#watchErrors").count() == 1
                        assert page.locator("#timeline rect[data-crosshair]").count() == 1
                        assert page.locator("#costModel rect[data-crosshair]").count() == 1
                        assert page.locator("#tokens rect[data-crosshair]").count() == 1
                        assert page.locator("#watchErrors tbody tr").count() == 1
                        if app_filter:
                            assert page.locator("#watchErrors tbody tr").get_attribute("data-app") == "alpha"
                        hit = page.locator("#timeline rect[data-crosshair-hit]")
                        hit.hover(position={"x": hit.bounding_box()["width"] / 2, "y": hit.bounding_box()["height"] / 2})
                        indices = page.locator("rect[data-crosshair]").evaluate_all(
                            "nodes => nodes.map(node => node.getAttribute('data-index'))")
                        assert len(set(indices)) == 1 and indices[0] is not None
                        if width < 700:
                            assert page.locator("#watchErrors .watch-scroll").first.evaluate("el => el.scrollWidth > el.clientWidth")
                        if DEV_PAGES:
                            # tokens by model lives on /to-improve
                            page.goto(f"http://127.0.0.1:{port}/to-improve?{query}", wait_until="networkidle")
                            page.wait_for_selector("#tokenModels .token-count-table tbody tr", state="attached")
                            if app_filter:
                                assert set(page.locator("#tokenModels .token-count-table tbody tr").evaluate_all(
                                    "rows => rows.map(row => row.dataset.model)")) == {"DE-deepseek-v4-flash"}
                            else:
                                assert set(page.locator("#tokenModels .token-count-table tbody tr").evaluate_all(
                                    "rows => rows.map(row => row.dataset.model)")) == {
                                        "DE-deepseek-v4-flash",
                                        f"{config.PROVIDER_PREFIX['Anthropic']}-claude-sonnet-5-5",
                                    }
                            if width < 700:
                                assert page.locator("#tokenModels .token-model-scroll").first.evaluate("el => el.scrollWidth > el.clientWidth")
            assert errors == []
        finally:
            browser.close()


def test_scope_scorecard_switches_to_apps_with_filtered_metrics(dashboard_server, capture_line):
    now = datetime.now(timezone.utc) - timedelta(seconds=30)  # clear of the exclusive window end
    today = now.strftime("%Y-%m-%d") + ".jsonl"
    ts = (now - timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M:%S")
    lines = [capture_line(ts, app="alpha", provider="deepseek", model="m1", latency_s=2,
                          tokens_in=100, tokens_out=100, cost=0.01) for _ in range(5)]
    lines += [capture_line(ts, app="alpha", provider="openai", model="m2", latency_s=20,
                           tokens_in=100, tokens_out=200, cost=0.02)]
    lines += [capture_line(ts, app="beta", provider="deepseek", model="unknown-price", status=503,
                           latency_s=100, cost=None) for _ in range(5)]
    port = dashboard_server({today: "\n".join(lines) + "\n"})
    with sync_playwright() as p:
        browser = p.chromium.launch(args=LAUNCH_ARGS)
        try:
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            for width, height in ((1400, 900), (390, 844)):
                page.set_viewport_size({"width": width, "height": height})
                for period in ("month", "week", "day", "h3", "h1"):
                    for filtered in (False, True):
                        query = f"period={period}" + ("&apps=alpha" if filtered else "")
                        page.goto(f"http://127.0.0.1:{port}/scope?{query}&scopeBy=app", wait_until="networkidle")
                        rows = page.locator("#mx tr[data-app]")
                        assert rows.count() == (1 if filtered else 2)
                        alpha = page.locator('#mx tr[data-app="alpha"]')
                        cells = alpha.locator("td").all_inner_texts()
                        assert cells[1] == "2" and cells[4] == "6"
                        assert cells[6] == "5.0s" and cells[7].startswith("20s")
                        assert cells[8] == "50" and cells[9] == "17%"
                        assert alpha.locator("svg.amt-activity").count() == 1
                        assert alpha.locator("svg.amt-activity").evaluate("el => el.getBoundingClientRect().width") == pytest.approx(77)
                        if not filtered:
                            beta = page.locator('#mx tr[data-app="beta"]').locator("td").all_inner_texts()
                            assert beta[3] == "–" and beta[6:10] == ["–", "–", "–", "–"]
                            assert beta[17] == "–" and beta[18] == "–"   # $/1M tok, Value (after the Mix · cache column)
                        page.goto(f"http://127.0.0.1:{port}/scope?{query}&scopeBy=app,provider,model", wait_until="networkidle")
                        assert page.locator("#mx tr[data-m]").count() == (2 if filtered else 3)
                        model_row = page.locator('#mx tr[data-m="DE-m1"]').filter(has_text="alpha")
                        spark = model_row.locator("svg.amt-activity")
                        assert spark.count() == 1
                        assert spark.evaluate("el => el.getBoundingClientRect().width") == pytest.approx(77)
                        assert spark.locator("path").get_attribute("d") == page.evaluate("""() => {
                            const rows = P.series.rows.filter(r => r[P.series.cols.indexOf('app')] === 'alpha' && r[P.series.cols.indexOf('model')] === 'DE-m1');
                            const values = P.daily.map(b => rows.filter(r => r[0] === b.ts).reduce((s, r) => s + r[P.series.cols.indexOf('api_calls')], 0));
                            const max = Math.max(1, ...values);
                            return values.length ? 'M' + values.map((v, i) => `${2 + i * 73 / Math.max(1, values.length - 1)},${24 - v / max * 22}`).join(' L') : '';
                        }""")
            assert errors == []
        finally:
            browser.close()


def test_navigation_keeps_shared_period_date_and_filters(dashboard_server, capture_line):
    ts = (datetime.now(timezone.utc) - timedelta(seconds=30)).strftime("%Y-%m-%dT%H:%M:%S")  # clear of the exclusive window end
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d") + ".jsonl"
    lines = [capture_line(ts, app="hermes", model="deepseek-v4-flash", provider="deepseek", cost=0.01)]
    lines += [capture_line(ts, app="claude", model="claude-sonnet-5-5", provider="anthropic", cost=0.02)]
    history = {}
    for days_ago in (3, 8):
        old = datetime.now(timezone.utc) - timedelta(days=days_ago)
        old_ts = old.strftime("%Y-%m-%dT%H:%M:%S")
        old_file = old.strftime("%Y-%m-%d") + ".jsonl"
        old_lines = [capture_line(old_ts, app="hermes", model="deepseek-v4-flash", provider="deepseek", cost=0.01)]
        if days_ago == 3:
            old_lines.append(capture_line(old_ts, app="claude", model="claude-sonnet-5-5", provider="anthropic", cost=0.02))
        history[old_file] = "\n".join(old_lines) + "\n"
    history[today] = "\n".join(lines) + "\n"
    port = dashboard_server(history)
    base = f"http://127.0.0.1:{port}"

    with sync_playwright() as p:
        browser = p.chromium.launch(args=LAUNCH_ARGS)
        try:
            page = browser.new_page(viewport={"width": 1400, "height": 900})
            api_urls: list[str] = []
            page.on("request", lambda r: api_urls.append(r.url) if "/api/mitm-dashboard" in r.url else None)
            page.goto(f"{base}/scope?period=day", wait_until="networkidle")
            page.click("#toggleScope")
            page.wait_for_selector('#col-apps .row[data-n="hermes"]', timeout=15000)

            # Select one app and provider, then move to a historical week.
            page.click('#col-apps .row[data-n="hermes"] .only', force=True)
            page.click('#col-providers .row[data-n="DeepSeek"] .only', force=True)
            page.click('#period button[data-p="week"]')
            page.wait_for_function("() => document.querySelector('#period button.on').dataset.p === 'week'")
            page.click("#tprev")
            page.wait_for_function("() => location.search.includes('offset=1')", timeout=10000)

            page.locator('header .nav a:text("Money")').click()
            page.wait_for_url("**/money?**")
            assert "period=week" in page.url and "offset=1" in page.url
            assert "apps=hermes" in page.url and "providers=DeepSeek" in page.url
            page.wait_for_function("() => [...document.querySelectorAll('#col-apps .row')].some(r => r.dataset.n === 'hermes' && r.classList.contains('on'))", timeout=10000)
            page.wait_for_function("() => [...document.querySelectorAll('#col-providers .row')].some(r => r.dataset.n === 'DeepSeek' && r.classList.contains('on'))", timeout=10000)

            page.locator('header .nav a:text("Health")').click()
            page.wait_for_url("**/health?**")
            page.wait_for_function("() => [...document.querySelectorAll('#col-apps .row')].some(r => r.dataset.n === 'hermes' && r.classList.contains('on'))", timeout=10000)
            assert "period=week" in page.url and "offset=1" in page.url
            assert "apps=hermes" in page.url and "providers=DeepSeek" in page.url
            assert any("apps=hermes" in u and "providers=DeepSeek" in u for u in api_urls)

            # An explicit empty selection remains empty across pages; Everything resets it.
            page.locator('header .nav a:text("Scope")').click()
            page.wait_for_url("**/scope?**")
            page.click('#col-apps [data-none="apps"]')
            page.wait_for_function("() => new URL(location.href).searchParams.has('apps') && new URL(location.href).searchParams.get('apps') === ''")
            page.locator('header .nav a:text("Money")').click()
            page.wait_for_url("**/money?**")
            assert "apps=" in page.url
            assert page.locator('header .nav a:text("Scope")').get_attribute("href").find("apps=") >= 0

            page.locator('header .nav a:text("Scope")').click()
            page.wait_for_url("**/scope?**")
            page.click('#scope [data-preset="all"]')
            page.wait_for_function("() => !new URL(location.href).searchParams.has('apps') && !new URL(location.href).searchParams.has('providers')")
            page.locator('header .nav a:text("Money")').click()
            page.wait_for_url("**/money?**")
            assert "apps=" not in page.url and "providers=" not in page.url

            # Pricing keeps traffic state for the return trip but does not copy its own filters.
            page.locator('header .nav a:text("Scope")').click()
            page.wait_for_url("**/scope*")
            page.click('#col-apps .row[data-n="hermes"] .only', force=True)
            page.click('#col-providers .row[data-n="DeepSeek"] .only', force=True)
            page.click('#period button[data-p="day"]')
            page.wait_for_function("() => document.querySelector('#period button.on').dataset.p === 'day'")
            old_day = page.evaluate("() => localYmd(new Date(Date.now() - 3 * 864e5))")
            page.fill("#tdate", old_day)
            page.wait_for_function("() => Number(new URL(location.href).searchParams.get('offset')) > 0", timeout=10000)
            page.locator('#pstat').click()
            page.wait_for_url("**/pricing?**")
            assert "period=day" in page.url and "apps=hermes" in page.url and "providers=DeepSeek" in page.url
            assert "offset=" in page.url
            page.wait_for_selector("#tbl tbody tr", timeout=10000)
            assert page.locator("#tbl tbody tr").count() == 2  # Pricing preserves, but does not apply, traffic filters.
            page.fill("#fq", "no matching price row")
            href = page.locator('header .nav a:text("Scope")').get_attribute("href")
            assert "offset=" in href and "period=day" in href
            assert "fq=" not in href and "unpriced=" not in href
            assert "apps=hermes" in href and "providers=DeepSeek" in href
            page.locator('header .nav a:text("Scope")').click()
            page.wait_for_url("**/scope?**")
            assert "offset=" in page.url and "period=day" in page.url

            # Rolling periods clear the calendar offset while retaining traffic filters when selected.
            page.click('#period button[data-p="h1"]')
            page.wait_for_function("() => document.querySelector('#period button.on').dataset.p === 'h1' && !new URL(location.href).searchParams.has('offset')")
        finally:
            browser.close()


def test_model_identity_colors_stay_canonical_across_pages_and_periods(dashboard_server, capture_line):
    """Colors use config.py's provider/model key even outside the catalog and Top 8."""
    ts = (datetime.now(timezone.utc) - timedelta(seconds=30)).strftime("%Y-%m-%dT%H:%M:%S")  # clear of the exclusive window end
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d") + ".jsonl"
    lines = []
    for provider, model in (("deepseek", "same-model"), ("openai", "same-model")):
        lines += [capture_line(ts, app="hermes", model=model, provider=provider, cost=0.01) for _ in range(3)]
    port = dashboard_server({today: "\n".join(lines) + "\n"})
    pairs = ("DE-same-model", "OA-same-model")
    # The first two are intentionally also a shared bare name: their provider
    # prefix must keep their canonical identities and palette slots distinct.
    with sync_playwright() as p:
        browser = p.chromium.launch(args=LAUNCH_ARGS)
        try:
            page = browser.new_page(viewport={"width": 1400, "height": 900})
            errors: list[str] = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.goto(f"http://127.0.0.1:{port}/scope?period=h1", wait_until="networkidle")
            assert errors == [], errors
            page.wait_for_function("() => P && P.models.length === 2", timeout=15000)

            def colors():
                return page.evaluate("() => Object.fromEntries(P.models.map(m => [m.name, colorOf(m.name)]))")

            day = colors()
            assert set(day) == set(pairs) and len(set(day.values())) == 2
            assert page.evaluate('() => colorOf("AC-unknown-catalog-model")') == config.COLOR_PALETTE[config.color_index("AC-unknown-catalog-model")]
            # Both duplicate models are disambiguated with readable provider names.
            model_rows = page.locator('#col-models .row[data-n$="-same-model"]').all_inner_texts()
            assert any("DeepSeek" in row for row in model_rows), model_rows
            assert any("OpenAI" in row for row in model_rows), model_rows

            page.click('#period button[data-p="h3"]')
            page.wait_for_function("() => document.querySelector('#period button.on').dataset.p === 'h3' && P && P.models.length === 2", timeout=15000)
            assert colors() == day

            for target in ("Money", "Health"):
                page.locator(f'header .nav a:text("{target}")').click()
                page.wait_for_url(f"**/{target.lower()}?**")
                page.wait_for_selector("#col-models .row", state="attached", timeout=15000)
                assert colors() == day
                if target == "Money":
                    matrix = page.locator(".card:has(h3:text-is('App × model cost')) svg text").all_text_contents()
                    assert any("DeepSeek" in label for label in matrix), matrix
                    assert any("OpenAI" in label for label in matrix), matrix
                    deepseek_row = page.locator('.card:has(h3:text-is("Spend by provider × model")) svg rect[data-m="DE-same-model"]')
                    assert deepseek_row.count() == 1
                    deepseek_row.hover()
                    tip = page.locator("#tip").inner_text()
                    assert "DeepSeek" in tip and "DE-same-model" in tip, tip
                    page.mouse.move(0, 0)
                    openai_row = page.locator('.card:has(h3:text-is("Spend by provider × model")) svg rect[data-m="OA-same-model"]')
                    assert openai_row.count() == 1
                    openai_row.hover()
                    tip = page.locator("#tip").inner_text()
                    assert "OpenAI" in tip and "OA-same-model" in tip, tip
        finally:
            browser.close()


def _one_call_files(capture_line):
    ts = (datetime.now(timezone.utc) - timedelta(seconds=30)).strftime("%Y-%m-%dT%H:%M:%S")  # clear of the exclusive window end
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d") + ".jsonl"
    line = capture_line(ts, app="hermes", model="deepseek-v4-flash", provider="deepseek", cost=0.01)
    return {today: line + "\n"}


def test_home_is_scope_and_header_has_no_legacy_menu(dashboard_server, capture_line):
    """The / route renders the scope page; Legacy dropdown links reach the old pages."""
    port = dashboard_server(_one_call_files(capture_line))
    base = f"http://127.0.0.1:{port}"
    with sync_playwright() as p:
        browser = p.chromium.launch(args=LAUNCH_ARGS)
        try:
            page = browser.new_page(viewport={"width": 1400, "height": 900})
            errors: list[str] = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.goto(base + "/", wait_until="networkidle")
            page.wait_for_selector("#kpis .kpi", timeout=15000)
            assert page.locator("header .nav a.on").inner_text() == "Scope"
            assert [a.inner_text() for a in page.locator("header .nav > a").all()] == ["Scope", "Money", "Cache", "Health", "To improve"]  # tests run the full edition
            assert page.locator("details.legacy").count() == 0
            assert errors == []
        finally:
            browser.close()


def test_donut_colours_stable_across_periods(dashboard_server, capture_line):
    """Provider slices use config.PROVIDER_COLORS; app slices hash the name; status is semantic."""
    from monitok import config

    ts = (datetime.now(timezone.utc) - timedelta(seconds=30)).strftime("%Y-%m-%dT%H:%M:%S")  # clear of the exclusive window end
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d") + ".jsonl"
    lines = [capture_line(ts, app="hermes", model="deepseek-v4-flash", provider="deepseek", cost=0.01) for _ in range(3)]
    lines += [capture_line(ts, app="claude", model="claude-sonnet-5-5", provider="anthropic", cost=0.02) for _ in range(5)]
    port = dashboard_server({today: "\n".join(lines) + "\n"})
    fills_js = """dim => Object.fromEntries([...document.querySelectorAll('#flow rect[data-node^="' + dim + ':"]')].map(r => [r.dataset.node.split(':')[1], r.getAttribute('fill')]))"""

    with sync_playwright() as p:
        browser = p.chromium.launch(args=LAUNCH_ARGS)
        try:
            page = browser.new_page(viewport={"width": 1400, "height": 900})
            seen = {}
            for period in ("day", "h1"):
                page.goto(f"http://127.0.0.1:{port}/scope?period={period}", wait_until="networkidle")
                page.wait_for_selector("#flow rect[data-node]", timeout=15000)
                seen[period] = {"prov": page.evaluate(fills_js, "provider"), "app": page.evaluate(fills_js, "app")}
            assert seen["day"]["prov"]["DeepSeek"].lower() == config.PROVIDER_COLORS["DeepSeek"]
            assert seen["day"]["prov"]["Anthropic"].lower() == config.PROVIDER_COLORS["Anthropic"]
            assert seen["day"] == seen["h1"]
            assert set(seen["day"]["app"]) >= {"hermes", "claude"}  # v4 ranks app colours per page; stable across periods is the rule
            sc = page.evaluate("() => [429, 503, 401, 0].map(statusColor)")
            tokens = page.evaluate("() => ['--warn', '--crit', '--serious', '--muted'].map(css)")
            assert sc == tokens
        finally:
            browser.close()


def test_top_n_selector_controls_series_count_and_survives_reload(dashboard_server, capture_line):
    # rolling 3 h window and a call 10 minutes ago: always inside the window, whatever the local time or day boundary
    at = datetime.now(timezone.utc) - timedelta(minutes=10)
    today = at.strftime("%Y-%m-%d") + ".jsonl"
    ts = at.strftime("%Y-%m-%dT%H:%M:%S")
    lines = [capture_line(ts, app="topn", provider="deepseek", model=f"model-{i:02}",
                          tokens_in=1000 * (i + 1), tokens_out=100, cost=0.01 * (i + 1))
             for i in range(25)]
    port = dashboard_server({today: "\n".join(lines) + "\n"})
    rows = "#tokenModels .token-count-table tbody tr"
    with sync_playwright() as p:
        browser = p.chromium.launch(args=LAUNCH_ARGS)
        try:
            page = browser.new_page(viewport={"width": 1400, "height": 900})
            scope, improve = (f"http://127.0.0.1:{port}/{name}?period=h3" for name in ("scope", "to-improve"))  # improve: full tree only
            lit_js = "[...document.querySelectorAll('.topn .on')].map(b => b.closest('.topn').dataset.topn + ':' + b.textContent)"

            def legend():
                return (page.locator("#legend [data-m]").count(), page.locator("#legend").inner_text().count("Other"))

            def token_rows():
                return page.locator(rows).count()
            # default: Top 10 on every chart, button 10 lit, Other present
            page.goto(scope, wait_until="networkidle")
            page.wait_for_selector("#legend [data-m]")
            assert sorted(page.evaluate(lit_js)) == ["cost-model:10", "timeline:10"]
            assert legend() == (10, 1)
            for n, expected in ((5, (5, 1)), (20, (20, 1)), (0, (25, 0)), (10, (10, 1))):
                page.locator(f"[data-topn=timeline] button[data-n='{n}']").click()
                assert legend() == expected, (n, legend())
            if DEV_PAGES:
                page.goto(improve, wait_until="networkidle")
                page.wait_for_selector(rows, state="attached")
                assert sorted(page.evaluate(lit_js)) == ["behavior-trend:10", "price-index:10", "price-per-model:4", "token-models:10"]
                assert token_rows() == 11
                for n, expected in ((5, 6), (20, 21), (0, 25), (10, 11)):
                    page.locator(f"[data-topn=token-models] button[data-n='{n}']").click()
                    assert token_rows() == expected, (n, token_rows())
                # "Other" is the exact rest of the 25 models (tokens_in + tokens_out = 1000 * (i + 1) + 100)
                page.locator("[data-topn=token-models] button[data-n='5']").click()
                other = page.locator(f"{rows}[data-model='Other']").get_attribute("data-volume")
                assert int(other) == sum(1000 * (i + 1) + 100 for i in range(20))
            # the choice is kept per chart across a reload
            page.goto(scope, wait_until="networkidle")
            page.locator("[data-topn=cost-model] button[data-n='20']").click()
            page.locator("[data-topn=timeline] button[data-n='0']").click()
            page.reload(wait_until="networkidle")
            assert sorted(page.evaluate(lit_js)) == ["cost-model:20", "timeline:All"]
            if DEV_PAGES:
                page.goto(improve, wait_until="networkidle")
                page.wait_for_selector(rows, state="attached")
                assert sorted(page.evaluate(lit_js)) == ["behavior-trend:10", "price-index:10", "price-per-model:4", "token-models:5"]
                assert page.evaluate("JSON.parse(localStorage.getItem('v4.topN'))") == {
                    "scope:timeline": 0, "scope:token-models": 5, "scope:cost-model": 20}
            else:
                assert page.evaluate("JSON.parse(localStorage.getItem('v4.topN'))") == {
                    "scope:timeline": 0, "scope:cost-model": 20}
        finally:
            browser.close()


def test_reported_color_cluster_matches_backend_and_stays_stable(dashboard_server, capture_line):
    """The three models that used to share near-identical yellows resolve to the same distinct colours in the
    browser (modelColor) as in the backend, on every period."""
    from monitok.aggregator import _model_color
    at = datetime.now(timezone.utc) - timedelta(minutes=10)
    today = at.strftime("%Y-%m-%d") + ".jsonl"
    ts = at.strftime("%Y-%m-%dT%H:%M:%S")
    models = (("openai", "gpt-6-luna", "OA-gpt-6-luna", "OpenAI"), ("anthropic", "claude-opus-5-5", "AN-claude-opus-5-5", "Anthropic"),
              ("openai", "codex-auto-review", "OA-codex-auto-review", "OpenAI"))
    lines = [capture_line(ts, app="colors", provider=p, model=m, cost=0.01) for p, m, _, _ in models for _ in range(3)]
    port = dashboard_server({today: "\n".join(lines) + "\n"})
    expected = {name: _model_color(prov, m) for _, m, name, prov in models}
    assert len(set(expected.values())) == 3
    with sync_playwright() as p:
        browser = p.chromium.launch(args=LAUNCH_ARGS)
        try:
            page = browser.new_page()
            for period in ("h3", "day", "week", "month"):
                page.goto(f"http://127.0.0.1:{port}/scope?period={period}", wait_until="networkidle")
                page.wait_for_selector("#kpis .kpi", state="attached")
                got = page.evaluate("names => Object.fromEntries(names.map(n => [n, modelColor(n)]))", list(expected))
                assert got == expected, (period, got)
        finally:
            browser.close()


def test_spend_by_model_card_top5_sorted_and_show_all(dashboard_server, capture_line):
    ts = (datetime.now(timezone.utc) - timedelta(seconds=30)).strftime("%Y-%m-%dT%H:%M:%S")
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d") + ".jsonl"
    lines = [capture_line(ts, app=f"app{i}", model=f"model-{i}", provider="deepseek", cost=0.01 * (i + 1)) for i in range(7)]
    port = dashboard_server({today: "\n".join(lines) + "\n"})
    with sync_playwright() as p:
        browser = p.chromium.launch(args=LAUNCH_ARGS)
        try:
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            errors: list[str] = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.goto(f"http://127.0.0.1:{port}/scope?period=day&scopeBy=app,provider,model", wait_until="networkidle")
            page.wait_for_selector("#sbm tbody tr", timeout=15000)
            assert page.locator("#sbm h3").inner_text() == "Spend by app × provider × model"
            assert page.locator("#sbm").get_attribute("data-block") == "spend-by-model"
            # right half of the Breakdowns row, bars on the left
            left, right = page.locator("#flowcard").bounding_box(), page.locator("#sbm").bounding_box()
            assert left["x"] < right["x"] and abs(left["y"] - right["y"]) < 2
            assert [c.inner_text().strip(" ▾▴") for c in page.locator("#sbm thead th").all()] == ["App", "Provider", "Model", "Activity", "Health", "Calls", "Cache", "Mix · cache", "Cost"]
            assert 5 <= page.locator("#sbm tbody tr").count() <= 7   # fills the height of "Where it goes" (own test below)
            # one column: the card keeps its top 5, "Show all" lists the 7
            page.set_viewport_size({"width": 800, "height": 900})
            page.wait_for_function("document.querySelectorAll('#sbm tbody tr').length === 5")

            def costs():
                return [float(t.split()[0].replace("$", "").replace(",", "")) for t in page.locator("#sbm tbody tr td:last-child").all_inner_texts()]
            first = costs()
            assert first == sorted(first, reverse=True)
            # the scorecard's top cost row is the card's first row
            page.locator("#mx th[data-k='cost']").click()
            top = page.locator("#mx tbody tr").first.locator("td").nth(0).inner_text()
            assert page.locator("#sbm tbody tr").first.locator("td").nth(0).inner_text() == top

            page.click("#sbm .amt-more")
            assert page.locator("#sbm tbody tr").count() == 7
            assert costs() == sorted(costs(), reverse=True)

            # sort by calls, remembered after a reload; clicking Cost again goes back to cost (first click = highest first)
            page.click('#sbm th[data-k="calls"]')
            page.reload(wait_until="networkidle")
            page.wait_for_selector("#sbm tbody tr")
            assert "▾" in page.locator('#sbm th[data-k="calls"]').inner_text()
            assert page.evaluate("JSON.parse(localStorage.getItem('v4.sbmSort')).k") == "calls"
            page.click('#sbm th[data-k="cost"]')
            assert page.evaluate("JSON.parse(localStorage.getItem('v4.sbmSort')).k") == "cost"
            page.click('#sbm th[data-k="cost"]')   # same column again: lowest first
            assert costs()[0] <= costs()[-1] or page.locator("#sbm tbody tr").count() == 5
            assert errors == []
        finally:
            browser.close()


def test_spend_by_model_card_fills_the_height_of_where_it_goes(dashboard_server, capture_line):
    """A busy alluvial: #sbm shows as many rows as fit (at least 5) and its bottom lines up with #flowcard's.
    One column (narrow viewport) keeps 5 rows."""
    ts = (datetime.now(timezone.utc) - timedelta(seconds=30)).strftime("%Y-%m-%dT%H:%M:%S")
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d") + ".jsonl"
    lines = [capture_line(ts, app=f"app{a}", model=f"model-{m}", provider=("deepseek", "openai", "zai", "nous", "anthropic")[m % 5], cost=0.01 * (a + m + 1))
             for a in range(6) for m in range(5)]
    port = dashboard_server({today: "\n".join(lines) + "\n"})
    with sync_playwright() as p:
        browser = p.chromium.launch(args=LAUNCH_ARGS)
        try:
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            errors: list[str] = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.goto(f"http://127.0.0.1:{port}/scope?period=day&scopeBy=app,provider,model", wait_until="networkidle")
            page.wait_for_selector("#sbm tbody tr", timeout=15000)
            page.wait_for_selector("#flowcard svg")
            bottom = lambda sel: (lambda b: b["y"] + b["height"])(page.locator(sel).bounding_box())
            rows = page.locator("#sbm tbody tr").count()
            assert 5 <= rows < 30, rows
            assert abs(bottom("#sbm") - bottom("#flowcard")) < 24
            # the button keeps working with the computed count
            assert page.locator("#sbm .amt-more").inner_text() in (f"Show all ({rows + k})" for k in range(1, 30))
            # window resize: rows follow the card, still aligned, no error
            page.set_viewport_size({"width": 1100, "height": 900})
            page.wait_for_timeout(400)
            assert page.locator("#sbm tbody tr").count() >= 5
            assert abs(bottom("#sbm") - bottom("#flowcard")) < 24
            # one column: 5 rows, no height maths
            page.set_viewport_size({"width": 800, "height": 900})
            page.wait_for_timeout(400)
            assert page.locator("#sbm tbody tr").count() == 5
            page.goto(f"http://127.0.0.1:{port}/scope?period=day&scopeBy=app,provider,model", wait_until="networkidle")
            page.wait_for_selector("#sbm tbody tr", timeout=15000)
            assert page.locator("#sbm tbody tr").count() == 5
            assert errors == []
        finally:
            browser.close()


def test_scope_empty_period_failed_load_and_none_group(dashboard_server, capture_line):
    ts = (datetime.now(timezone.utc) - timedelta(seconds=30)).strftime("%Y-%m-%dT%H:%M:%S")
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d") + ".jsonl"
    port = dashboard_server({today: capture_line(ts, app="alpha", model="deepseek-v4-flash", provider="deepseek") + "\n"})
    base = f"http://127.0.0.1:{port}/scope"
    with sync_playwright() as p:
        browser = p.chromium.launch(args=LAUNCH_ARGS)
        try:
            page = browser.new_page()
            # empty window: dashes for ratios, counts stay 0, message + button
            page.goto(f"{base}?from=2020-01-01T00:00&to=2020-01-01T01:00", wait_until="networkidle")
            page.wait_for_selector("#kpis .kpi")
            val = lambda label: page.locator("#kpis .kpi").filter(has=page.locator(".l", has_text=label)).first.locator(".v").inner_text()
            assert val("Error rate") == "–" and val("Latency p95") == "–" and val("Cache hit") == "–"
            assert val("Calls") == "0"
            assert page.locator("#emptyNote").is_visible()
            page.click("#lastDay")
            page.wait_for_selector("#period button.on[data-p=day]")
            assert page.locator("#emptyNote").is_hidden() and val("Calls") == "1"

            # failed load: tab stays on the period shown, Retry reloads
            page.goto(f"{base}?period=day", wait_until="networkidle")
            page.wait_for_selector("#kpis .kpi")
            page.route("**/api/mitm-dashboard*", lambda r: r.abort())
            page.click("#period button[data-p=week]")
            page.wait_for_selector("#upd #retry")
            assert "Could not load week: showing day." in page.locator("#upd").inner_text()
            assert page.locator("#period button.on").get_attribute("data-p") == "day"
            page.unroute("**/api/mitm-dashboard*")
            page.click("#upd #retry")
            page.wait_for_selector("#upd:has-text('updated')")
            assert page.locator("#period button.on").get_attribute("data-p") == "week"

            # a group set to None: message + Reset
            page.goto(f"{base}?period=day", wait_until="networkidle")
            page.wait_for_selector("#kpis .kpi")
            page.click("#toggleScope")
            page.click("button[data-none=apps]")
            page.wait_for_selector("#kpis [data-reset-group]")
            assert "No apps selected." in page.locator("#kpis").inner_text()
            page.click("#kpis [data-reset-group=apps]")
            page.wait_for_selector("#kpis .kpi")
        finally:
            browser.close()
