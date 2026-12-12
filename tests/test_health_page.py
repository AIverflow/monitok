"""/health page smoke: renders every chart from real API data with no JS error,
a filter click refetches with apps= and re-renders, a period switch re-renders,
and the shared header nav keeps the query string."""

from __future__ import annotations

import colorsys
from datetime import datetime, timedelta, timezone

import pytest

playwright = pytest.importorskip("playwright")  # graceful skip if not installed
from playwright.sync_api import sync_playwright

LAUNCH_ARGS = ["--disable-dev-shm-usage", "--disable-gpu"]
TIMEOUT = 30000

# One entry per chart card, in page order (v4-health.html rows a..f).
# Matched by h3 prefix so the test does not depend on exact subtitle wording.
CARD_TITLES = [
    "Provider health",
    "Errors over time",
    "Cut and refused responses",
    "Latency range per model",
    "Bubble timeline",
    "Cache hit per model",
    "Context size per call",
    "Quadrant A",
    "Quadrant B",
    "Model report cards",
    "Scorecard by",  # the scorecard, titled by the Group by switch
]


def _seed(capture_line, ts: str) -> list[str]:
    """Several apps, models and providers. Every model gets 6 calls (provider health
    needs 5+ calls per provider; quadrant A needs 5+ measurable calls per model),
    varied latency, some cache hits and some 429/500 errors so no card is empty."""
    lines: list[str] = []
    for app in ("hermes", "claude"):
        for i in range(6):
            lines.append(capture_line(ts, app=app, model="deepseek-v4-flash", provider="deepseek",
                                      latency_s=0.3 + 0.2 * i, tokens_in=400 + 50 * i, tokens_out=80 + 10 * i,
                                      cost=0.01, cached_tokens=200 if i % 2 else None,
                                      status=429 if i == 5 else 200))
        for i in range(6):
            lines.append(capture_line(ts, app=app, model="claude-sonnet-5-5", provider="anthropic",
                                      latency_s=1.0 + 0.4 * i, tokens_in=900 + 40 * i, tokens_out=150 + 20 * i,
                                      cost=0.02, cache_read_input_tokens=300 if i % 2 else None,
                                      status=500 if i == 4 else 200))
    for i in range(6):
        lines.append(capture_line(ts, app="hermes", model="gpt-x-mini", provider="openai",
                                  latency_s=0.6 + 0.1 * i, tokens_in=250 + 10 * i, tokens_out=60,
                                  cost=0.005))
    return lines


def test_health_charts_keep_fixed_height_and_linear_latency_axis(dashboard_server, capture_line):
    ts = (datetime.now(timezone.utc) - timedelta(seconds=30)).strftime("%Y-%m-%dT%H:%M:%S")
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d") + ".jsonl"
    port = dashboard_server({today: "\n".join(_seed(capture_line, ts)) + "\n"})
    with sync_playwright() as p:
        browser = p.chromium.launch(args=LAUNCH_ARGS)
        try:
            page = browser.new_page(viewport={"width": 1400, "height": 900})
            page.goto(f"http://127.0.0.1:{port}/health?period=day", wait_until="networkidle")
            cache = page.locator(".card", has=page.get_by_role("heading", name="Cache hit per model"))
            latency = page.locator(".card", has=page.get_by_role("heading", name="Latency range per model", exact=False))
            assert cache.locator("svg").get_attribute("height") == "210"
            context = page.locator(".card", has=page.get_by_role("heading", name="Context size per call"))
            assert cache.bounding_box()["height"] == pytest.approx(context.bounding_box()["height"], abs=1)
            plots = [page.locator("#row-d > .card > svg").nth(i).bounding_box() for i in range(2)]
            assert plots[0]["height"] == plots[1]["height"] == 340
            assert plots[0]["y"] == pytest.approx(plots[1]["y"], abs=1)
            assert "0s" in latency.locator("svg text").all_text_contents()
            before = [text for text in latency.locator("svg text").all_text_contents() if text.endswith("s") and text[:-1].replace(".", "").isdigit()]
            page.evaluate("""() => {
              P.models.forEach(model => { model.lat_max_ms = 1000000000; });
              document.querySelector('#row-b').innerHTML = '';
              chartLatencyRange(document.querySelector('#row-b'));
            }""")
            after = [text for text in latency.locator("svg text").all_text_contents() if text.endswith("s") and text[:-1].replace(".", "").isdigit()]
            assert after == before
            assert ">" in latency.locator("svg text").all_text_contents()
        finally:
            browser.close()


def test_health_renders_without_js_error(dashboard_server, capture_line):
    ts = (datetime.now(timezone.utc) - timedelta(seconds=30)).strftime("%Y-%m-%dT%H:%M:%S")  # clear of the exclusive window end
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d") + ".jsonl"
    port = dashboard_server({today: "\n".join(_seed(capture_line, ts)) + "\n"})
    base = f"http://127.0.0.1:{port}"

    with sync_playwright() as p:
        browser = p.chromium.launch(args=LAUNCH_ARGS)
        try:
            page = browser.new_page(viewport={"width": 1400, "height": 900})
            page.set_default_timeout(TIMEOUT)
            errors: list[str] = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
            api_urls: list[str] = []
            page.on("request", lambda r: api_urls.append(r.url) if "/api/mitm-dashboard" in r.url else None)

            # (1) every card renders, none is the stub
            page.goto(f"{base}/health?period=day", wait_until="networkidle")
            page.wait_for_function("n => document.querySelectorAll('#health .card').length >= n", arg=len(CARD_TITLES))
            assert page.locator("header .nav a.on").inner_text() == "Health"
            titles = page.locator("#health .card h3").all_inner_texts()
            assert len(titles) == len(CARD_TITLES), titles
            for want, got in zip(CARD_TITLES, titles):
                assert got.startswith(want), (want, got)
                assert "stub" not in got.lower(), got
            cards = page.locator("#health .card")
            for i in range(cards.count()):
                assert "stub" not in cards.nth(i).inner_text().lower(), titles[i]
            # the seed covers every chart's data rule, so no card should show its empty state
            assert page.locator("#health .card .empty").count() == 0, page.locator("#health .card .empty").all_inner_texts()
            bubble = page.locator("#health .card").filter(has=page.locator("h3", has_text="Bubble timeline"))
            assert bubble.count() == 1
            assert "Size = avg context" in bubble.inner_text(), bubble.inner_text()
            assert errors == []

            # (2) filter click: refetch carries apps=, wait for it to finish, then re-render
            before = len(api_urls)
            page.click('#toggleScope')
            page.click('#col-apps .row:first-child .only', force=True)
            page.wait_for_function(
                "n => performance.getEntriesByType('resource')"
                ".filter(r => r.name.includes('/api/mitm-dashboard') && r.name.includes('apps=')).length >= n",
                arg=1,
            )
            page.wait_for_selector("#health .card h3", timeout=TIMEOUT)
            assert len(api_urls) > before and any("apps=" in u for u in api_urls), api_urls
            assert page.locator("#health .card").count() == len(CARD_TITLES)
            assert errors == []

            # (3) period switch to week re-renders
            page.click('#period button[data-p="week"]')
            page.wait_for_function("() => document.querySelector('#period button.on').dataset.p === 'week'")
            page.wait_for_load_state("networkidle")
            page.wait_for_selector("#health .card h3", timeout=TIMEOUT)
            assert page.locator("#health .card").count() == len(CARD_TITLES)
            assert errors == []

            # (4) nav keeps the query string
            page.goto(f"{base}/health?period=week", wait_until="networkidle")
            page.wait_for_selector("#health .card h3", timeout=TIMEOUT)
            assert page.locator('header .nav a:text("Scope")').get_attribute("href").endswith("?period=week")
            assert page.locator('header .nav a:text("Money")').get_attribute("href").endswith("?period=week")
            page.click('header .nav a:text("Scope")')
            page.wait_for_url("**/scope?period=week")
            assert errors == []

            assert all(u.startswith(f"{base}/") for u in api_urls), api_urls  # relative API URL
        finally:
            browser.close()


def test_error_groups_sum_pair_calls_and_click_preserves_scope(dashboard_server, capture_line):
    ts = (datetime.now(timezone.utc) - timedelta(seconds=30)).strftime("%Y-%m-%dT%H:%M:%S")  # clear of the exclusive window end
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d") + ".jsonl"
    lines = [
        capture_line(ts, app="alpha", provider="deepseek", model="deepseek-v4-pro", status=402),
        capture_line(ts, app="alpha", provider="deepseek", model="deepseek-v4-pro", status=200),
        capture_line(ts, app="alpha", provider="deepseek", model="deepseek-v4-flash", status=200),
        capture_line(ts, app="alpha", provider="deepseek", model="deepseek-v4-pro", status=429),
        capture_line(ts, app="alpha", provider="deepseek", model="deepseek-v4-pro", status=500),
        capture_line(ts, app="beta", provider="deepseek", model="deepseek-v4-pro", status=429),
    ]
    port = dashboard_server({today: "\n".join(lines) + "\n"})
    base = f"http://127.0.0.1:{port}"
    with sync_playwright() as p:
        browser = p.chromium.launch(args=LAUNCH_ARGS)
        try:
            page = browser.new_page()
            page.goto(f"{base}/health?period=h1", wait_until="networkidle")
            page.wait_for_selector('.err-groups tr[data-app="beta"]')
            provider_table = page.locator("#row-a table").first
            assert "Outages" not in provider_table.inner_text()
            assert "5xx calls" in provider_table.inner_text()
            assert "real-time" in page.locator("#row-a > .card:first-child > .q").first.inner_text()
            app_rows = page.locator("#row-a > .card:first-child table").nth(1).locator("tr")
            assert app_rows.first.locator("th").all_inner_texts() == ["App", "Calls", "Spend", "Errors", "429", "5xx calls", "Avg lat", "Status"]
            alpha = app_rows.nth(1).locator("td").all_inner_texts()
            beta = app_rows.nth(2).locator("td").all_inner_texts()
            assert [alpha[i] for i in (0, 1, 3, 4, 5, 7)] == ["alpha", "5", "60%", "1", "1", "✕ high errors"]
            assert [beta[i] for i in (0, 1, 3, 4, 5, 7)] == ["beta", "1", "100%", "1", "0", "–"]

            # A model filter reduces pair-call denominators but keeps both apps.
            page.evaluate("S.models = ['DE-deepseek-v4-pro']; changed()")
            page.wait_for_function("() => { const r = document.querySelector('.err-groups tbody tr[data-app=alpha]'); return r && r.lastElementChild.textContent.trim() === '25%'; }")
            rows = page.locator(".err-groups tbody tr")
            observed = [rows.nth(i).locator("td").all_inner_texts() for i in range(rows.count())]
            assert observed[0][0:3] == ["alpha", "DeepSeek", "402 Payment Required"]
            assert observed[0][3:] == ["1", "25%"]  # 4 alpha/DeepSeek calls remain after model filtering.
            beta_row = next(row for row in observed if row[0] == "beta")
            assert beta_row[3:] == ["1", "100%"]
            # The row action must retain this model filter while isolating beta + DeepSeek.
            beta = page.locator('.err-groups tr[data-app="beta"]')
            beta.focus()
            beta.press("Enter")
            page.wait_for_function("new URL(location.href).searchParams.get('apps') === 'beta' && new URL(location.href).searchParams.get('providers') === 'DeepSeek'")
            params = page.evaluate("Object.fromEntries(new URL(location.href).searchParams)")
            assert params["period"] == "h1" and params["apps"] == "beta" and params["providers"] == "DeepSeek"
            assert params["models"] == "DE-deepseek-v4-pro"
        finally:
            browser.close()


def test_scorecard_is_one_table_with_heat_colours(dashboard_server, capture_line):
    """/scope and /health draw the same app x model scorecard (same columns, plus Activity on /scope only, $/1M tok included);
    The numbers are coloured (text, no cell background): Cache is on a log scale of the miss rate (95 % is not green,
    0 % is red); Prompt is on a log scale (small = green); sorting keeps the colours."""
    ts = (datetime.now(timezone.utc) - timedelta(seconds=30)).strftime("%Y-%m-%dT%H:%M:%S")  # clear of the exclusive window end
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d") + ".jsonl"
    lines = [capture_line(ts, app="hermes", model="deepseek-v4-flash", provider="deepseek", latency_s=0.5 + 0.1 * i,
                          tokens_in=1000, tokens_out=20, cost=0.01, cache_read_input_tokens=950) for i in range(6)]
    lines += [capture_line(ts, app="claude", model="claude-sonnet-5-5", provider="anthropic", latency_s=3.0 + 0.5 * i,
                           tokens_in=4000, tokens_out=200, cost=0.5) for i in range(6)]
    lines += [capture_line(ts, app="hermes", model="rare-model", provider="openai", tokens_in=100, cost=0.0)]  # 1 call: never tinted
    port = dashboard_server({today: "\n".join(lines) + "\n"})
    read = """() => { const t = document.querySelector('table.amt'); const hs = [...t.querySelectorAll('thead tr:last-child th')].map(h => h.dataset.k);
      return { heads: hs, rows: [...t.querySelectorAll('tbody tr')].map(tr => ({ model: tr.dataset.m,
        cells: Object.fromEntries([...tr.children].map((td, i) => [hs[i], { text: td.textContent.trim(), bg: td.style.background,
          inline: td.style.color, color: getComputedStyle(td).color }])) })) }; }"""
    with sync_playwright() as p:
        browser = p.chromium.launch(args=LAUNCH_ARGS)
        try:
            page = browser.new_page(viewport={"width": 1600, "height": 900})
            page.set_default_timeout(TIMEOUT)
            errors: list[str] = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
            seen = {}
            for path in ("scope", "health"):
                page.goto(f"http://127.0.0.1:{port}/{path}?period=day&scopeBy=app,provider,model&healthBy=app,provider,model", wait_until="networkidle")
                page.wait_for_selector("table.amt tbody tr")
                seen[path] = page.evaluate(read)
            # /scope adds an Activity column (no sort key) and the app/model view switch; the rest is shared
            assert [h for h in seen["scope"]["heads"] if h] == [h for h in seen["health"]["heads"] if h]   # the Mix · cache column has no sort key
            assert "per1m" in seen["scope"]["heads"] and "health" in seen["scope"]["heads"] and "value" in seen["scope"]["heads"]
            rows = {r["model"]: r["cells"] for r in seen["health"]["rows"]}
            def hue(c):  # computed text colour "rgb(90, 226, 124)" -> hue in degrees (green ~135, red 0)
                r, g, b = (int(float(x)) / 255 for x in c["color"].split("(")[1].split(")")[0].split(",")[:3])
                return round(colorsys.rgb_to_hsv(r, g, b)[0] * 360)

            heat = ("lat", "p95", "tps", "slow", "cache", "prompt", "cost")
            ds, cl, rare = rows["DE-deepseek-v4-flash"], rows["AN-claude-sonnet-5-5"], rows["OA-rare-model"]
            assert all(not c["bg"] for r in rows.values() for k, c in r.items() if k in heat)  # numbers, not cell backgrounds
            assert ds["cache"]["inline"] and hue(ds["cache"]) < 110, ds["cache"]  # 95 % cached: not green
            assert hue(cl["cache"]) == 0, cl["cache"]  # nothing cached: red
            assert hue(ds["cost"]) > hue(cl["cost"])  # cheap greener than expensive
            assert hue(ds["lat"]) > hue(cl["lat"])  # fast greener than slow
            assert hue(ds["p95"]) > hue(cl["p95"])  # low p95 greener than high
            assert hue(ds["prompt"]) > hue(cl["prompt"])  # small prompt greener than large
            assert all(not c["inline"] for k, c in rare.items() if k in heat)  # < 5 calls: no colour
            assert ds["per1m"]["text"].startswith("$") and rare["per1m"]["text"] in ("free", "unpriced", "–")

            page.click('table.amt th[data-k="cost"]')
            before = {m: c["cache"]["inline"] for m, c in rows.items()}
            after = {r["model"]: r["cells"]["cache"]["inline"] for r in page.evaluate(read)["rows"]}
            assert before == after  # sorting keeps colours
            assert errors == []
        finally:
            browser.close()


def test_model_report_cards_are_readable_and_show_eight_models(dashboard_server, capture_line):
    ts = (datetime.now(timezone.utc) - timedelta(seconds=30)).strftime("%Y-%m-%dT%H:%M:%S")
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d") + ".jsonl"
    lines = [capture_line(ts, app="hermes", provider="openai", model=f"model-{i}-long-name", cost=0.01 * (i + 1),
                          tokens_in=100 * (i + 1), tokens_out=20 * (i + 1), status=429 if i == 16 else 200)
             for i in range(17)]
    port = dashboard_server({today: "\n".join(lines) + "\n"})
    with sync_playwright() as p:
        browser = p.chromium.launch(args=LAUNCH_ARGS)
        try:
            page = browser.new_page(viewport={"width": 1240, "height": 900})
            page.goto(f"http://127.0.0.1:{port}/health?period=day", wait_until="networkidle")
            cards = page.locator(".rc-grid .mc")
            assert cards.count() == 8
            assert cards.first.locator(".score-label").all_text_contents() == ["Health", "Value"]
            assert "Avg tokens / call" not in cards.first.inner_text()
            assert "average per call" in cards.first.locator("[data-glyph]").get_attribute("title")
            assert cards.first.locator(".calls .spark").count() == 1
            assert cards.first.locator('.spark [data-axis="baseline"]').count() == 1
            assert cards.first.locator('.spark [data-axis="end"]').count() == 2
            cards.first.locator(".spark").hover()
            assert " → " in page.locator("#tip").inner_text()
            assert cards.first.locator(".errors").inner_text() == "1 error · 1 × 429"
            assert cards.first.locator(".errors").get_attribute("style")
            assert cards.last.locator(".errors").get_attribute("style") is None
            assert cards.first.locator(".head [data-glyph] svg").bounding_box()["width"] == 35
            assert cards.first.locator(".cost .cache-line [data-cache]").count() == 1
            assert cards.first.locator(".cost > span:last-child").get_attribute("style") != cards.last.locator(".cost > span:last-child").get_attribute("style")
            # Every activity chart scales to its own peak, even when call volumes differ.
            page.evaluate("""() => {
              P.daily.forEach(b => (b.models || []).forEach(m => { m.api_calls = m.name.includes('model-16-') ? 100 : 1; }));
              renderPage();
            }""")
            assert float(cards.first.locator(".spark rect").first.get_attribute("height")) == pytest.approx(16)
            assert float(cards.last.locator(".spark rect").first.get_attribute("height")) == pytest.approx(16)
            for width, columns in [(1240, 4), (900, 3), (700, 2), (390, 1)]:
                page.set_viewport_size({"width": width, "height": 900})
                page.evaluate("renderPage()")
                cards = page.locator(".rc-grid .mc")
                positions = [cards.nth(i).bounding_box() for i in range(columns + 1)]
                assert all(abs(positions[i]["y"] - positions[0]["y"]) < 1 for i in range(columns))
                assert positions[columns]["y"] > positions[0]["y"]
                assert cards.evaluate_all("els => els.every(e => e.scrollWidth <= e.clientWidth)")
            page.locator('[data-topn="report-cards"] button[data-n="16"]').click()
            assert page.locator(".rc-grid .mc").count() == 16
            assert page.locator('[data-topn="report-cards"] button[data-n="16"]').get_attribute("aria-pressed") == "true"
            page.reload(wait_until="networkidle")
            assert page.locator(".rc-grid .mc").count() == 16
            page.locator('[data-topn="report-cards"] button[data-n="8"]').click()
            assert page.locator(".rc-grid .mc").count() == 8
        finally:
            browser.close()
