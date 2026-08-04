"""Custom period picker (v4 header): free from/to window in the URL, shared across pages, no JS error."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

playwright = pytest.importorskip("playwright")  # graceful skip if not installed
from playwright.sync_api import sync_playwright

LAUNCH_ARGS = ["--disable-dev-shm-usage", "--disable-gpu"]
PARIS = ZoneInfo("Europe/Paris")


def _three_days(capture_line):
    """2 calls two days ago, 3 calls yesterday (Paris noon), 1 call now. Returns (files, yesterday Paris date)."""
    now_paris = datetime.now(PARIS)
    files: dict[str, list[str]] = {}

    def add(dt: datetime, n: int, model: str):
        utc = dt.astimezone(timezone.utc)
        name = utc.strftime("%Y-%m-%d") + ".jsonl"
        for i in range(n):
            ts = (utc + timedelta(seconds=i)).strftime("%Y-%m-%dT%H:%M:%S")
            files.setdefault(name, []).append(
                capture_line(ts, app="hermes", model=model, provider="deepseek", cost=0.01))

    noon = lambda days: (now_paris - timedelta(days=days)).replace(hour=12, minute=0, second=0, microsecond=0)
    add(noon(2), 2, "deepseek-v4-flash")
    add(noon(1), 3, "deepseek-v4-pro")
    add(now_paris - timedelta(seconds=30), 1, "deepseek-v4-flash")
    return {k: "\n".join(v) + "\n" for k, v in files.items()}, noon(1).strftime("%Y-%m-%d")


def _calls_kpi(page) -> str:
    return page.evaluate("""() => { const k = [...document.querySelectorAll('#kpis .kpi')].find(x => x.querySelector('.l').textContent.trim() === 'Calls');
      return k ? k.querySelector('.v').textContent.trim() : null; }""")


def _wait_idle(page):
    page.wait_for_function("() => !document.querySelector('#main').classList.contains('busy')", timeout=15000)


def test_custom_period_scope_money_pricing(dashboard_server, capture_line):
    files, yday = _three_days(capture_line)
    port = dashboard_server(files)
    base = f"http://127.0.0.1:{port}"
    with sync_playwright() as p:
        browser = p.chromium.launch(args=LAUNCH_ARGS)
        try:
            page = browser.new_page(viewport={"width": 1400, "height": 900})
            errors: list[str] = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            api_urls: list[str] = []
            page.on("request", lambda r: api_urls.append(r.url) if "/api/" in r.url else None)

            page.goto(f"{base}/scope?period=h1", wait_until="networkidle")
            page.wait_for_selector("#timeline path", state="attached", timeout=15000)
            assert _calls_kpi(page) == "1"

            # popover: closed by default, opens under Custom, Esc and outside click close it without a change
            assert page.locator("#cpop").is_hidden()
            page.click("#custom")
            assert page.locator("#cpop").is_visible()
            assert page.input_value("#cfrom") and page.input_value("#cto")   # pre-filled with the shown window
            page.keyboard.press("Escape")
            assert page.locator("#cpop").is_hidden()
            page.click("#custom")
            page.mouse.click(5, 600)
            assert page.locator("#cpop").is_hidden()
            assert "from=" not in page.url

            # client check: from must be before to; nothing is requested
            page.click("#custom")
            page.fill("#cfrom", f"{yday}T20:00")
            page.fill("#cto", f"{yday}T08:00")
            before = len(api_urls)
            page.click("#capply")
            assert "before" in page.inner_text("#cerr")
            assert len(api_urls) == before and page.locator("#cpop").is_visible()
            # server refusal (from in the future) is shown in the panel, page untouched
            page.fill("#cfrom", "2999-01-01T00:00")
            page.fill("#cto", "2999-01-02T00:00")
            page.click("#capply")
            page.wait_for_function("() => document.querySelector('#cerr').textContent.includes('future')", timeout=10000)
            assert page.locator("#cpop").is_visible() and "from=" not in page.url

            # shortcut fills the fields, Apply validates
            page.click('[data-short="prev"]')
            assert page.input_value("#cfrom").endswith("-01T00:00") and page.input_value("#cto").endswith("-01T00:00")

            # a one-day window (yesterday, Paris): 3 calls
            page.fill("#cfrom", f"{yday}T00:00")
            page.fill("#cto", f"{yday}T23:59")
            page.click("#capply")
            page.wait_for_function("() => location.search.includes('from=')", timeout=10000)
            page.wait_for_function("() => document.querySelector('#tlabel').textContent.includes('\\u2192')", timeout=10000)
            _wait_idle(page)
            page.wait_for_selector("#timeline path", state="attached", timeout=10000)
            assert page.locator("#cpop").is_hidden()
            assert _calls_kpi(page) == "3"
            assert f"from={yday}T00%3A00" in page.url and "to=" in page.url
            assert "offset" not in page.url and "period=" not in page.url
            assert page.evaluate("() => document.querySelectorAll('#period button.on').length") == 0
            assert page.locator("#custom").get_attribute("class") == "on"
            assert page.locator("#tnav").is_visible() and page.locator("#tprev").is_hidden()
            assert page.locator("#tnext").is_hidden() and page.locator("#tdate").is_hidden()
            label = page.inner_text("#tlabel")
            assert " → " in label and "00:00" in label and "23:59" in label
            # S.period is the base period the server chose (a day-long window -> day)
            assert page.evaluate("() => S.period") == "day"
            assert "granularity" not in page.url
            note = page.inner_text("#tlNote")
            assert "requests per" in note
            last = api_urls[-1]
            assert "from=" in last and "period=" not in last
            assert any("/api/prices" in u and "from=" in u for u in api_urls)   # unpriced badge follows the window

            # reload keeps the window
            page.reload(wait_until="networkidle")
            page.wait_for_selector("#timeline path", state="attached", timeout=15000)
            _wait_idle(page)
            assert _calls_kpi(page) == "3"
            assert page.locator("#custom").get_attribute("class") == "on"
            # reopening shows the applied window
            page.click("#custom")
            assert page.input_value("#cfrom") == f"{yday}T00:00" and page.input_value("#cto") == f"{yday}T23:59"
            page.keyboard.press("Escape")

            # Scope -> Money keeps the window
            page.click('header .nav a:text("Money")')
            page.wait_for_url("**/money?*", timeout=10000)
            assert "from=" in page.url
            _wait_idle(page)
            page.wait_for_function("() => document.querySelector('#tlabel').textContent.includes('\\u2192')", timeout=10000)
            assert page.locator("#custom").get_attribute("class") == "on"

            # Pricing: same window, rows come from it (only the pro model has calls yesterday)
            page.click('#pstat')
            page.wait_for_url("**/pricing?*", timeout=10000)
            assert "from=" in page.url
            page.wait_for_function("() => document.querySelectorAll('#tbl tbody tr').length > 0", timeout=10000)
            rows = page.locator("#tbl tbody tr").all_inner_texts()
            assert len(rows) == 1 and "deepseek-v4-pro" in rows[0]
            assert page.locator("#custom").get_attribute("class") == "on"

            # Health keeps it too
            page.click('header .nav a:text("Health")')
            page.wait_for_url("**/health?*", timeout=10000)
            assert "from=" in page.url
            _wait_idle(page)

            # leaving Custom: a period tab drops from/to
            page.click('#period button[data-p="week"]')
            page.wait_for_function("() => !location.search.includes('from=')", timeout=10000)
            assert "period=week" in page.url
            assert page.locator("#period button.on").get_attribute("data-p") == "week"
            assert page.locator("#custom").get_attribute("class") in (None, "")
            assert page.locator("#tprev").is_visible()

            assert errors == []
        finally:
            browser.close()


def test_custom_period_label_year_and_axis_date():
    """Pure helpers: shortcut ranges are wall-clock strings in the dashboard zone, long windows date the axis."""
    with sync_playwright() as p:
        browser = p.chromium.launch(args=LAUNCH_ARGS)
        try:
            page = browser.new_page()
            errors: list[str] = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.set_content("<div id='tip'></div>")
            page.add_script_tag(content="const DASHBOARD_TZ='Europe/Paris', DASHBOARD_DATE_FORMAT='eu', DASHBOARD_EDITION='full', MODEL_COLORS={};")
            page.add_script_tag(content=(Path(__file__).parent.parent / "monitok/web/v4/app.js").read_text())
            out = page.evaluate("""() => {
              const now = new Date("2026-11-17T12:30:00Z");
              S.custom = { from: "2026-11-12T14:00", to: "2026-11-15T09:00" }; S.span = 3 * 864e5; S.period = "week";
              const long = tlab("2026-11-12 13:00");
              S.span = 3600e3; const short = tlab("2026-11-12 13:00");
              return { month: shortcutRange("month", now), prev: shortcutRange("prev", now), d24: shortcutRange("24h", now),
                prevJan: shortcutRange("prev", new Date("2027-01-10T10:00:00Z")),
                label: customLabel(null), long, short, gran: [granWord("15m"), granWord("1h"), granWord("2h"), granWord("day"), granWord("30s")] };
            }""")
            assert out["month"][0] == "2026-11-01T00:00"
            assert out["prev"] == ["2026-10-01T00:00", "2026-11-01T00:00"]
            assert out["prevJan"] == ["2026-12-01T00:00", "2027-01-01T00:00"]
            assert out["d24"][0] == "2026-11-16T13:30"
            assert out["label"] == "12/11 14:00 → 15/11 09:00"
            assert out["long"].startswith("12/11 ") and not out["short"].startswith("12/11")
            assert out["gran"] == ["15 minutes", "hour", "2 hours", "day", "30 seconds"]
            assert errors == []
        finally:
            browser.close()


# ---------------------------------------------------------------- zoom by selection (drag on a time chart)

def _busy_index(page) -> int:
    return page.evaluate("() => P.daily.findIndex(b => (b.models || []).some(m => m.api_calls > 0))")


def _drag(page, chart: str, i0: int, i1: int, *, release: bool = True, check_band: bool = False):
    """Mouse drag from the centre of bucket i0 to the centre of bucket i1 over the chart's hit rect."""
    sel = f"#{chart} rect[data-crosshair-hit]"
    page.locator(sel).scroll_into_view_if_needed()
    box = page.locator(sel).bounding_box()
    n = page.evaluate("() => P.daily.length")
    x = lambda i: box["x"] + (i + 0.5) * box["width"] / n
    y = box["y"] + box["height"] / 2
    page.mouse.move(x(i0), y)
    page.mouse.down()
    page.mouse.move(x((i0 + i1) // 2), y, steps=3)
    page.mouse.move(x(i1), y, steps=3)
    if check_band:
        assert page.locator(f"#{chart} [data-zoom-band]").count() == 3   # shade + 2 edges while dragging
    if release:
        page.mouse.up()
    return box, x, y


def _qs(page) -> dict:
    from urllib.parse import parse_qs, urlparse
    return {k: v[0] for k, v in parse_qs(urlparse(page.url).query).items()}


def _stack_len(page) -> int:
    return page.evaluate("() => JSON.parse(sessionStorage.getItem('v4.zoomStack') || '[]').length")


def _wait_window(page, key="from"):
    page.wait_for_function(f"() => location.search.includes('{key}=')", timeout=10000)
    _wait_idle(page)
    page.wait_for_selector("#timeline path", state="attached", timeout=10000)


def test_zoom_by_selection_scope(dashboard_server, capture_line):
    files, yday = _three_days(capture_line)
    port = dashboard_server(files)
    base = f"http://127.0.0.1:{port}"
    with sync_playwright() as p:
        browser = p.chromium.launch(args=LAUNCH_ARGS)
        try:
            page = browser.new_page(viewport={"width": 1400, "height": 900})
            errors: list[str] = []
            page.on("pageerror", lambda e: errors.append(str(e)))

            page.goto(f"{base}/scope?period=day&offset=1", wait_until="networkidle")
            page.wait_for_selector("#timeline path", state="attached", timeout=15000)
            _wait_idle(page)
            assert _calls_kpi(page) == "3"
            start_url = _qs(page)
            assert start_url["period"] == "day" and start_url["offset"] == "1"
            assert page.locator("#zseg").is_hidden()
            assert page.evaluate("() => document.querySelectorAll('rect[data-zoom=\"true\"]').length") == 3   # timeline + cost by model + tokens
            i = _busy_index(page)
            assert i >= 0

            # plain click, tiny drag and Esc-cancelled drag do not zoom; the tooltip still shows
            box, x, y = _drag(page, "timeline", i, i + 0, release=False)
            page.mouse.up()
            page.mouse.click(x(i), y)
            page.mouse.move(x(i) + 2, y)
            assert page.locator("#tip").is_visible()
            _drag(page, "timeline", i - 2, i + 2, check_band=True, release=False)
            page.keyboard.press("Escape")
            assert page.locator("#timeline [data-zoom-band]").count() == 0
            page.mouse.up()
            assert "from" not in _qs(page) and _stack_len(page) == 0

            # zoom 1 on the timeline: the URL carries from/to (UTC, Z), the page reloads on the window
            _drag(page, "timeline", i - 2, i + 2)
            _wait_window(page)
            q1 = _qs(page)
            assert q1["from"].endswith("Z") and q1["to"].endswith("Z") and "period" not in q1 and "offset" not in q1
            assert _calls_kpi(page) == "3"
            assert " → " in page.inner_text("#tlabel")
            assert page.locator("#zseg").is_visible() and _stack_len(page) == 1
            assert page.locator("#timeline [data-zoom-band]").count() == 0

            # zoom 2 on Cost by model; reload between zooms keeps the stack
            page.reload(wait_until="networkidle")
            page.wait_for_selector("#timeline path", state="attached", timeout=15000)
            _wait_idle(page)
            assert page.locator("#zseg").is_visible() and _stack_len(page) == 1
            j = _busy_index(page)
            _drag(page, "costModel", j - 1, j + 1)
            page.wait_for_function("() => JSON.parse(sessionStorage.getItem('v4.zoomStack') || '[]').length === 2", timeout=10000)
            _wait_idle(page)
            page.wait_for_selector("#timeline path", state="attached", timeout=10000)
            q2 = _qs(page)
            assert (q2["from"], q2["to"]) != (q1["from"], q1["to"]) and q2["from"] >= q1["from"]
            assert _calls_kpi(page) == "3" and _stack_len(page) == 2

            # the Custom picker shows a zoomed (UTC) window in the dashboard zone
            page.click("#custom")
            assert page.input_value("#cfrom") == datetime.fromisoformat(q2["from"].replace("Z", "+00:00")).astimezone(PARIS).strftime("%Y-%m-%dT%H:%M")
            page.keyboard.press("Escape")

            # two Reset zoom go back through zoom 1 to the starting window
            page.click("#zoomreset")
            page.wait_for_function("() => JSON.parse(sessionStorage.getItem('v4.zoomStack') || '[]').length === 1", timeout=10000)
            _wait_idle(page)
            assert _qs(page) == q1 and _stack_len(page) == 1
            page.click("#zoomreset")
            page.wait_for_function("() => !location.search.includes('from=')", timeout=10000)
            _wait_idle(page)
            assert _qs(page) == start_url and _calls_kpi(page) == "3"
            assert _stack_len(page) == 0 and page.locator("#zseg").is_hidden()
            assert page.evaluate("() => S.period") == "day" and page.evaluate("() => S.offset") == 1

            # double-click on a chart = Reset zoom
            page.wait_for_selector("#timeline path", state="attached", timeout=10000)
            i = _busy_index(page)
            _drag(page, "timeline", i - 2, i + 2)
            _wait_window(page)
            box = page.locator("#timeline rect[data-crosshair-hit]").bounding_box()
            page.mouse.dblclick(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
            page.wait_for_function("() => !location.search.includes('from=')", timeout=10000)
            _wait_idle(page)
            assert _qs(page) == start_url and _stack_len(page) == 0

            # a period tab empties the stack
            page.wait_for_selector("#timeline path", state="attached", timeout=10000)
            i = _busy_index(page)
            _drag(page, "timeline", i - 2, i + 2)
            _wait_window(page)
            assert _stack_len(page) == 1
            page.click('#period button[data-p="week"]')
            page.wait_for_function("() => !location.search.includes('from=')", timeout=10000)
            assert _stack_len(page) == 0 and page.locator("#zseg").is_hidden()

            assert errors == []
        finally:
            browser.close()


def _drag_across(page, sel: str):
    """Left-to-right drag across the whole chart box (2 px in from each edge), released inside the chart."""
    page.locator(sel).scroll_into_view_if_needed()
    box = page.locator(sel).bounding_box()
    y = box["y"] + box["height"] / 2
    page.mouse.move(box["x"] + 2, y)
    page.mouse.down()
    page.mouse.move(box["x"] + box["width"] * 0.5, y, steps=3)
    page.mouse.move(box["x"] + box["width"] - 2, y, steps=3)
    page.mouse.up()


@pytest.mark.parametrize(
    "path, sel",
    [
        ("/scope?period=week", "#tokens rect[data-crosshair-hit]"),                 # Tokens (line chart)
        ("/money?period=week", "#row-spend .card:nth-child(2) svg"),                # Spend over time (stacked columns)
        ("/health?period=week", "#row-b .card:nth-child(2) svg"),                   # Bubble timeline
    ],
    ids=["scope-tokens", "money-spend", "health-bubble"],
)
def test_zoom_by_selection_more_charts(dashboard_server, capture_line, path, sel):
    files, _ = _three_days(capture_line)
    # the bubble timeline needs 5 measurable calls for a model in the period: add five more calls now
    now = datetime.now(timezone.utc)
    extra = [capture_line((now - timedelta(seconds=60 + k)).strftime("%Y-%m-%dT%H:%M:%S"),
                          model="deepseek-v4-flash", provider="deepseek", cost=0.01) for k in range(5)]
    name = now.strftime("%Y-%m-%d") + ".jsonl"
    files[name] = files.get(name, "") + "\n".join(extra) + "\n"
    port = dashboard_server(files)
    base = f"http://127.0.0.1:{port}"
    with sync_playwright() as p:
        browser = p.chromium.launch(args=LAUNCH_ARGS)
        try:
            page = browser.new_page(viewport={"width": 1400, "height": 900})
            errors: list[str] = []
            page.on("pageerror", lambda e: errors.append(str(e)))

            page.goto(base + path, wait_until="networkidle")
            page.wait_for_selector(sel, state="attached", timeout=15000)
            _wait_idle(page)
            assert "from" not in _qs(page)

            _drag_across(page, sel)
            page.wait_for_function("() => location.search.includes('from=')", timeout=10000)
            _wait_idle(page)
            page.wait_for_selector(sel, state="attached", timeout=10000)
            q = _qs(page)
            assert q["from"].endswith("Z") and q["to"].endswith("Z") and "period" not in q and "offset" not in q
            assert page.locator("#zseg").is_visible() and _stack_len(page) == 1

            assert errors == []
        finally:
            browser.close()


def test_custom_popover_shows_range_summary(dashboard_server, capture_line):
    files, _ = _three_days(capture_line)
    port = dashboard_server(files)
    with sync_playwright() as p:
        browser = p.chromium.launch(args=LAUNCH_ARGS)
        try:
            page = browser.new_page(viewport={"width": 1400, "height": 900})
            page.goto(f"http://127.0.0.1:{port}/scope?period=h1", wait_until="networkidle")
            page.click("#custom")
            page.fill("#cfrom", "2020-06-12T09:00")
            page.fill("#cto", "2020-06-17T18:30")
            txt = page.inner_text("#crange")
            assert txt == "5 days 9 h"
            page.fill("#cto", "2020-06-12T09:30")
            assert page.inner_text("#crange") == "30 min"
            page.fill("#cto", "2020-06-12T08:00")
            assert "Pick" in page.inner_text("#crange")
        finally:
            browser.close()
