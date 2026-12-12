"""Per-block settings on /scope, /money and /health (v4/blocks.js): the gear opens a dialog; hide + Save, reload, it stays hidden;
Cancel / Esc change nothing; "show" restores a block; a fresh browser shows everything; a hidden block is a thin bar (never a hole);
"show all blocks" and "Reset this page" act on the current page only. State = localStorage keys `v4.hiddenBlocks` (+ `v4.topN`)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

playwright = pytest.importorskip("playwright")  # graceful skip if not installed
from playwright.sync_api import sync_playwright

LAUNCH_ARGS = ["--disable-dev-shm-usage", "--disable-gpu"]
TIMEOUT = 30000
KEY = "v4.hiddenBlocks"

# page -> (url, one card block id, how many blocks we expect at least)
PAGES = {
    "scope": ("/scope?period=week", "cost-by-model"),
    "money": ("/money?period=week", "spend-over-time-by-model"),
    "health": ("/health?period=week", "provider-health"),
}


def _files(capture_line) -> dict[str, str]:
    """Calls spread over the last 6 hours (so no chart is a single point, whatever the local time), grouped
    into one UTC-dated file per day."""
    now = datetime.now(timezone.utc) - timedelta(seconds=30)  # clear of the exclusive window end
    by_day: dict[str, list[str]] = {}
    for h in range(6):
        ts = (now - timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M:%S")
        day = (now - timedelta(hours=h)).strftime("%Y-%m-%d") + ".jsonl"
        for app, model, provider in (("hermes", "deepseek-v4-flash", "deepseek"), ("claude", "claude-sonnet-5-5", "anthropic")):
            for i in range(3):
                by_day.setdefault(day, []).append(capture_line(ts, app=app, model=model, provider=provider,
                                                               latency_s=0.5 + 0.3 * i, tokens_in=400 + 40 * i, tokens_out=80,
                                                               cost=0.01 * (i + 1), status=429 if i == 2 and h == 0 else 200))
    return {d: "\n".join(v) + "\n" for d, v in by_day.items()}


@pytest.fixture()
def base(dashboard_server, capture_line):
    return f"http://127.0.0.1:{dashboard_server(_files(capture_line))}"


@pytest.fixture()
def browser():
    with sync_playwright() as p:
        b = p.chromium.launch(args=LAUNCH_ARGS)
        try:
            yield b
        finally:
            b.close()


def _open(browser, base, path, width=1400, errors=None):
    ctx = browser.new_context(viewport={"width": width, "height": 900})
    page = ctx.new_page()
    page.set_default_timeout(TIMEOUT)
    if errors is not None:
        page.on("pageerror", lambda e: errors.append(str(e)))
    page.goto(base + path, wait_until="networkidle")
    return ctx, page


def _wait_block(page, bid):
    page.wait_for_selector(f'[data-blk="{bid}"] .blk-gear', state="attached")


def _open_settings(page, gear):
    page.locator(gear).first.click()
    page.wait_for_selector(".blk-dlg", state="visible")


def _hide(page, gear, save=True):
    """Open the settings dialog from `gear`, choose Hidden, then Save (or Cancel)."""
    _open_settings(page, gear)
    save_cls = lambda: page.locator('.blk-dlg [data-act="save"]').get_attribute("class")
    assert "pri" not in save_cls().split()   # grey like Cancel until something changes
    page.click('.blk-dlg [data-vis="0"]')
    assert "pri" in save_cls().split()       # blue once there is a change to save
    page.click('.blk-dlg [data-act="save"]' if save else '.blk-dlg [data-act="cancel"]')
    page.wait_for_selector(".blk-dlg", state="detached")


def _stored(page):
    raw = page.evaluate(f"localStorage.getItem('{KEY}')")
    return None if raw is None else json.loads(raw)


@pytest.mark.e2e
@pytest.mark.parametrize("name", list(PAGES))
def test_hide_survives_reload_and_show_survives_reload(browser, base, name):
    path, bid = PAGES[name]
    errors: list[str] = []
    ctx, page = _open(browser, base, path, errors=errors)
    try:
        _wait_block(page, bid)
        # fresh browser: everything visible, no stored state, no reset link
        assert page.locator(".blk-off, .blk-gone").count() == 0
        assert _stored(page) is None
        assert not page.locator("#blkReset").is_visible()
        others = page.locator("[data-blk] > .blk-ctl .blk-gear").count()
        assert others >= 2, others  # every card has a gear, not only one

        card = page.locator(f'[data-blk="{bid}"]')
        gear = f'[data-blk="{bid}"] .blk-gear'
        assert card.locator(".blk-gear").first.get_attribute("aria-label").startswith("Settings: ")
        # Cancel after choosing Hidden: the preview is undone and nothing is stored
        _hide(page, gear, save=False)
        assert "blk-off" not in card.get_attribute("class") and _stored(page) is None
        _hide(page, gear)
        assert "blk-off" in card.get_attribute("class")
        assert _stored(page) == {f"{name}:{bid}": True}
        assert page.locator("#blkReset").is_visible()

        # reload: still hidden, as a labelled thin bar with a "show" button; the rest of the page is untouched
        page.reload(wait_until="networkidle")
        _wait_block(page, bid)
        card = page.locator(f'[data-blk="{bid}"]')
        assert "blk-off" in card.get_attribute("class")
        assert "(hidden)" in card.locator(".blk-name").inner_text()
        btn = card.locator(".blk-btn").first
        assert btn.inner_text() == "show" and btn.get_attribute("aria-expanded") == "false"
        assert card.locator(".blk-gear").first.is_visible()
        assert card.bounding_box()["height"] < 60
        assert page.locator(".blk-off").count() == 1

        # show again: stored key is removed, reload keeps it shown
        btn.click()
        assert "blk-off" not in card.get_attribute("class")
        assert _stored(page) is None
        page.reload(wait_until="networkidle")
        _wait_block(page, bid)
        assert page.locator(".blk-off, .blk-gone").count() == 0
        assert errors == []
    finally:
        ctx.close()


@pytest.mark.e2e
def test_scope_kpis_breakdown_studio_scorecard_blocks(browser, base):
    ctx, page = _open(browser, base, "/scope?period=week")
    try:
        page.wait_for_selector(".blk-row .blk-gear", state="attached")
        page.wait_for_selector("#kpis .kpi", state="attached")
        assert page.locator(".blk-row .blk-gear").is_visible()
        assert page.locator('#flowcard .blk-gear').is_visible()
        for b in ("studio", "scorecard"):
            assert page.locator(f'.sec[data-blk="{b}"] .blk-gear').is_visible()
        # an unrelated block on another page must survive "show all blocks" here
        page.evaluate(f"localStorage.setItem('{KEY}', JSON.stringify({{'money:burn-up': true}}))")
        page.reload(wait_until="networkidle")
        page.wait_for_selector(".blk-row .blk-gear", state="attached")
        assert not page.locator("#blkReset").is_visible()   # nothing hidden on THIS page

        _hide(page, ".blk-row .blk-gear")
        _hide(page, '#flowcard .blk-gear')
        for b in ("studio", "scorecard"):
            _hide(page, f'.sec[data-blk="{b}"] .blk-gear')
        assert page.locator("#kpis").bounding_box()["height"] == 0
        assert page.locator("#flowcard").bounding_box()["height"] < 60 and page.locator("#flow").is_hidden()
        assert page.locator("#mx").bounding_box()["height"] == 0
        assert page.locator("#picks").is_hidden() and page.locator("#strip").is_hidden()
        assert page.locator(".blk-row .blk-btn").inner_text() == "show KPIs"
        assert page.locator('#flowcard .blk-name').inner_text() == "Where it goes (hidden)"
        assert _stored(page) == {"money:burn-up": True, "scope:kpis": True, "scope:breakdown": True,
                                 "scope:studio": True, "scope:scorecard": True}

        # a re-render (period switch) keeps them hidden
        page.click('#period button[data-p="day"]')
        page.wait_for_load_state("networkidle")
        assert page.locator("#kpis").bounding_box()["height"] == 0
        assert page.locator(".blk-row .blk-btn").inner_text() == "show KPIs"

        page.click("#blkReset")
        assert page.locator(".blk-off, .blk-gone").count() == 0
        assert page.locator("#kpis").bounding_box()["height"] > 20
        assert not page.locator("#blkReset").is_visible()
        assert _stored(page) == {"money:burn-up": True}
    finally:
        ctx.close()


@pytest.mark.e2e
@pytest.mark.parametrize("width", [1400, 860])
def test_hidden_card_keeps_the_grid_intact(browser, base, width):
    """Hiding one card of a 2-column row (wide): bar and neighbour take the full row, no hole; showing it restores the
    columns. Narrow (1 column): the bar keeps the card width."""
    ctx, page = _open(browser, base, "/money?period=week", width=width)
    try:
        _wait_block(page, "speed-price")
        page.wait_for_selector('[data-blk="price-volume"]', state="attached")
        a, b = page.locator('[data-blk="speed-price"]'), page.locator('[data-blk="price-volume"]')
        rect = "e => { const r = e.getBoundingClientRect(); return { x: r.x, y: r.y + scrollY, width: r.width, height: r.height }; }"
        box_a, box_b = a.evaluate(rect), b.evaluate(rect)
        _hide(page, '[data-blk="speed-price"] .blk-gear')
        page.wait_for_timeout(500)  # the change redraws the page (rAF); measure after it settled
        new_a, new_b = a.evaluate(rect), b.evaluate(rect)
        assert new_a["height"] < 60 and new_a["y"] == pytest.approx(box_a["y"], abs=1)
        if width >= 1000:
            # wide: no tall hole under the bar; bar and neighbour both take the full row, neighbour sits right below
            assert new_a["width"] > box_a["width"] * 1.8 and new_b["width"] > box_b["width"] * 1.8
            assert new_b["y"] >= new_a["y"] + new_a["height"] - 1 and new_b["y"] < new_a["y"] + new_a["height"] + 30
        else:
            assert new_a["width"] == pytest.approx(box_a["width"], abs=1)
        # showing it again restores the 2 columns
        a.locator(".blk-btn").first.click()
        page.wait_for_timeout(500)
        assert a.evaluate(rect)["width"] == pytest.approx(box_a["width"], abs=1) and b.evaluate(rect)["width"] == pytest.approx(box_b["width"], abs=1)
        _hide(page, '[data-blk="speed-price"] .blk-gear')
        # content is collapsed, not removed: the chart svg is still in the DOM (data fetch / render untouched)
        assert a.locator("svg").count() >= 1
        assert a.locator("svg").first.is_hidden()
    finally:
        ctx.close()


@pytest.mark.e2e
def test_buttons_work_without_localstorage(browser, base):
    errors: list[str] = []
    ctx = browser.new_context(viewport={"width": 1400, "height": 900})
    ctx.add_init_script("""const bad = () => { throw new DOMException('blocked', 'SecurityError'); };
      Object.defineProperty(window, 'localStorage', { get: bad });""")
    page = ctx.new_page()
    page.set_default_timeout(TIMEOUT)
    page.on("pageerror", lambda e: errors.append(str(e)))
    try:
        page.goto(base + "/health?period=week", wait_until="networkidle")
        _wait_block(page, "provider-health")
        _hide(page, '[data-blk="provider-health"] .blk-gear')
        assert "blk-off" in page.locator('[data-blk="provider-health"]').get_attribute("class")
        page.locator('[data-blk="provider-health"] .blk-btn').first.click()
        assert page.locator(".blk-off").count() == 0
    finally:
        ctx.close()
    assert [e for e in errors if "localStorage" not in e and "blocked" not in e] == []


@pytest.mark.e2e
def test_dialog_keyboard_esc_cancels_and_focus_returns_to_gear(browser, base):
    ctx, page = _open(browser, base, "/health?period=week")
    try:
        _wait_block(page, "provider-health")
        gear = page.locator('[data-blk="provider-health"] .blk-gear').first
        gear.focus()
        page.keyboard.press("Enter")
        page.wait_for_selector(".blk-dlg", state="visible")
        assert page.locator(".blk-dlg").get_attribute("role") == "dialog"
        assert page.evaluate("document.activeElement.closest('.blk-dlg') !== null")
        page.keyboard.press("Tab")
        page.keyboard.press("Enter")                      # Hidden (preview)
        assert "blk-off" in page.locator('[data-blk="provider-health"]').get_attribute("class")
        page.keyboard.press("Escape")                     # cancel: preview undone, nothing stored
        page.wait_for_selector(".blk-dlg", state="detached")
        assert "blk-off" not in page.locator('[data-blk="provider-health"]').get_attribute("class")
        assert _stored(page) is None
        page.wait_for_function("document.activeElement.classList.contains('blk-gear')", timeout=5000)
    finally:
        ctx.close()


@pytest.mark.e2e
def test_reset_block_and_reset_page_leave_other_pages_alone(browser, base):
    ctx, page = _open(browser, base, "/scope?period=week")
    try:
        page.wait_for_selector(".blk-row .blk-gear", state="attached")
        page.evaluate("""localStorage.setItem('v4.hiddenBlocks', JSON.stringify({'money:burn-up': true, 'scope:breakdown': true, 'scope:studio': true}));
          localStorage.setItem('v4.topN', JSON.stringify({'money:x': 5, 'scope:timeline': 20, 'scope:token-models': 0}));""")
        page.reload(wait_until="networkidle")
        _wait_block(page, "breakdown")
        # reset this block: only the studio entry goes
        _open_settings(page, '.sec[data-blk="studio"] .blk-gear')
        page.click('.blk-dlg [data-act="reset-block"]')
        page.wait_for_selector(".blk-dlg", state="detached")
        assert _stored(page) == {"money:burn-up": True, "scope:breakdown": True}
        # reset this page: asks first (No keeps everything), Yes clears this page in both keys
        _open_settings(page, '#flowcard .blk-gear')
        page.click('.blk-dlg [data-act="reset-page"]')
        assert "Resets every block on this page" in page.locator(".blk-confirm").inner_text()
        page.click('.blk-dlg [data-act="no"]')
        assert _stored(page) == {"money:burn-up": True, "scope:breakdown": True}
        page.click('.blk-dlg [data-act="reset-page"]')
        page.click('.blk-dlg [data-act="yes"]')
        page.wait_for_selector(".blk-dlg", state="detached")
        assert _stored(page) == {"money:burn-up": True}
        assert json.loads(page.evaluate("localStorage.getItem('v4.topN')")) == {"money:x": 5}
        assert page.locator(".blk-off, .blk-gone").count() == 0
        page.reload(wait_until="networkidle")
        picked = page.locator(".topn .on").evaluate_all("els => els.map(e => e.textContent)")
        assert picked and set(picked) == {"10"}   # every top-N control is back to its default, whatever the number of cards
    finally:
        ctx.close()


LKEY = "v4.layout"


def _sec_titles(page, container):
    return page.evaluate(f"[...document.querySelectorAll('{container} > .sec')].map(s => [...s.childNodes].filter(n => n.nodeType === 3).map(n => n.textContent).join('').trim())")


def _layout(page):
    raw = page.evaluate(f"localStorage.getItem('{LKEY}')")
    return None if raw is None else json.loads(raw)


@pytest.mark.e2e
def test_move_section_cancel_save_reload_and_reset(browser, base):
    errors: list[str] = []
    ctx, page = _open(browser, base, "/health?period=week", errors=errors)
    try:
        page.wait_for_selector("#health > .sec", state="attached")
        _wait_block(page, "provider-health")
        before = _sec_titles(page, "#health")
        assert len(before) == 5
        # health sections have no gear of their own: use a card inside each (row-a is in section 1, row-b in section 2)
        gear1, gear2 = "#row-a > .card[data-blk] .blk-gear", "#row-b > .card[data-blk] .blk-gear"
        page.wait_for_selector(gear2, state="attached")
        page.locator(gear2).first.click()
        assert "Section 2 of 5" in page.locator(".blk-pos").inner_text()
        page.click('.blk-dlg [data-mv="up"]')
        assert _sec_titles(page, "#health")[0] == before[1]          # live preview
        page.click('.blk-dlg [data-act="cancel"]')
        page.wait_for_selector(".blk-dlg", state="detached")
        assert _sec_titles(page, "#health") == before and _layout(page) is None
        # again, then Save: order kept after a reload, charts redrawn (svg with content in every section)
        page.locator(gear2).first.click()
        page.click('.blk-dlg [data-mv="up"]')
        page.click('.blk-dlg [data-act="save"]')
        page.wait_for_selector(".blk-dlg", state="detached")
        assert _layout(page)["health"]["order"][0] == "latency-and-context"
        page.reload(wait_until="networkidle")
        page.wait_for_selector("#health > .sec", state="attached")
        _wait_block(page, "provider-health")
        assert _sec_titles(page, "#health")[0] == before[1]
        assert page.evaluate("[...document.querySelectorAll('#health svg')].filter(s => s.childElementCount > 0 && s.getBoundingClientRect().width > 50).length") >= 3
        # another page's layout is untouched by a reset of this page
        page.evaluate(f"localStorage.setItem('{LKEY}', JSON.stringify({{...JSON.parse(localStorage.getItem('{LKEY}')), money: {{order: [], swap: ['x+y'], full: []}}}}))")
        page.locator(gear1).first.click()
        page.click('.blk-dlg [data-act="reset-page"]')
        page.click('.blk-dlg [data-act="yes"]')
        page.wait_for_selector(".blk-dlg", state="detached")
        assert _sec_titles(page, "#health") == before
        assert _layout(page) == {"money": {"order": [], "swap": ["x+y"], "full": []}}
        # reset this block puts a moved section back
        page.locator(gear2).first.click()
        page.click('.blk-dlg [data-mv="up"]')
        page.click('.blk-dlg [data-act="save"]')
        page.wait_for_selector(".blk-dlg", state="detached")
        assert _sec_titles(page, "#health") != before
        page.locator(gear2).first.click()
        page.click('.blk-dlg [data-act="reset-block"]')
        page.wait_for_selector(".blk-dlg", state="detached")
        assert _sec_titles(page, "#health") == before
        assert errors == []
    finally:
        ctx.close()


@pytest.mark.e2e
def test_swap_and_full_width_of_a_two_column_card_row(browser, base):
    ctx, page = _open(browser, base, "/scope?period=week")
    try:
        _wait_block(page, "cost-by-model")
        page.wait_for_selector("#tokens path", state="attached")
        card = page.locator('[data-blk="cost-by-model"]')
        other = page.locator("#tokens").locator("xpath=ancestor::div[contains(@class,'card')][1]")
        x = lambda loc: loc.bounding_box()["x"]
        w = lambda loc: loc.bounding_box()["width"]
        assert x(card) < x(other)
        w0 = w(card)
        card.locator(".blk-gear").first.click()
        assert "left card" in page.locator(".blk-pos").inner_text()
        assert page.locator('.blk-dlg [data-mv="left"]').is_disabled()
        page.click('.blk-dlg [data-mv="right"]')
        page.wait_for_timeout(400)
        assert x(card) > x(other)
        page.click('.blk-dlg [data-mv="w2"]')
        page.wait_for_timeout(500)
        assert w(card) > 1.8 * w0 and abs(w(card) - w(other)) < 2
        page.click('.blk-dlg [data-act="cancel"]')                       # preview undone
        page.wait_for_selector(".blk-dlg", state="detached")
        page.wait_for_timeout(500)
        assert x(card) < x(other) and _layout(page) is None
        card.locator(".blk-gear").first.click()
        page.click('.blk-dlg [data-mv="right"]')
        page.click('.blk-dlg [data-mv="w2"]')
        page.click('.blk-dlg [data-act="save"]')
        page.wait_for_selector(".blk-dlg", state="detached")
        assert _layout(page)["scope"]["swap"] and _layout(page)["scope"]["full"] == ["cost-by-model"]
        page.reload(wait_until="networkidle")
        _wait_block(page, "cost-by-model")
        page.wait_for_selector("#tokens path", state="attached")
        assert page.locator("#main .two[data-blk-swap][data-blk-full]").count() == 1
        assert w(page.locator('[data-blk="cost-by-model"]')) > 1000
        # a card outside a two-column row has Width and left/right disabled, with a hint
        page.locator('[data-blk="timeline"] .blk-gear').first.click()
        assert page.locator('.blk-dlg [data-mv="w2"]').is_disabled() and page.locator('.blk-dlg [data-mv="left"]').is_disabled()
        assert page.locator(".blk-dlg .seg[aria-label='Width']").get_attribute("title") == "Only cards in a two-column row"
        page.keyboard.press("Escape")
    finally:
        ctx.close()


@pytest.mark.e2e
def test_layout_controls_disabled_on_a_narrow_screen(browser, base):
    ctx, page = _open(browser, base, "/scope?period=week", width=700)
    try:
        _wait_block(page, "cost-by-model")
        page.locator('[data-blk="cost-by-model"] .blk-gear').first.click()
        assert all(page.locator(f'.blk-dlg [data-mv="{m}"]').is_disabled() for m in ("left", "right", "w1", "w2"))
        assert page.locator('.blk-dlg [data-mv="up"]').is_enabled()
    finally:
        ctx.close()


def _panel_save(page, name):
    page.fill("#blkLpName", name)
    page.keyboard.press("Enter")


def _open_layouts(page):
    page.click("#layoutBtn")
    page.wait_for_selector(".blk-lp", state="visible")


def _keys(page):
    return page.evaluate("""() => Object.fromEntries(['v4.hiddenBlocks','v4.layout','v4.topN']
      .map(k => [k, JSON.parse(localStorage.getItem(k) || 'null')]).concat([['v4.activeLayout', localStorage.getItem('v4.activeLayout')]]))""")


@pytest.mark.e2e
def test_named_layouts_save_load_replace_delete_and_reset(browser, base):
    errors: list[str] = []
    ctx, page = _open(browser, base, "/scope?period=week", errors=errors)
    try:
        _wait_block(page, "cost-by-model")
        _open_layouts(page)
        assert "Default" in page.locator(".blk-cur").inner_text() and "modified" not in page.locator(".blk-cur").inner_text()
        assert "No saved layout yet." in page.locator(".blk-sls").inner_text()
        page.keyboard.press("Escape")
        page.wait_for_selector(".blk-lp", state="detached")
        assert page.evaluate("document.activeElement.id") == "layoutBtn"

        # layout A: scope studio hidden + timeline Top 5
        _hide(page, '.sec[data-blk="studio"] .blk-gear')
        page.locator("[data-topn=timeline] button[data-n='5']").click()
        _open_layouts(page)
        assert "modified" in page.locator(".blk-cur").inner_text()
        _panel_save(page, "Layout A")
        assert "Layout A" in page.locator(".blk-cur").inner_text() and "modified" not in page.locator(".blk-cur").inner_text()
        page.keyboard.press("Escape")

        # layout B: studio visible again, scope scorecard hidden, money block hidden (other page)
        page.locator('.sec[data-blk="studio"] .blk-btn').click()
        _hide(page, '.sec[data-blk="scorecard"] .blk-gear')
        page.goto(base + "/money?period=week", wait_until="networkidle")
        _wait_block(page, "price-volume")
        _hide(page, '[data-blk="price-volume"] .blk-gear')
        _open_layouts(page)
        _panel_save(page, "Layout B")
        assert page.locator(".blk-sl").count() == 2
        page.keyboard.press("Escape")

        # load A: the three keys come back for every page
        page.goto(base + "/scope?period=week", wait_until="networkidle")
        _wait_block(page, "cost-by-model")
        _open_layouts(page)
        page.locator('.blk-sl:has-text("Layout A") [data-l="load"]').click()
        page.wait_for_load_state("networkidle")
        _wait_block(page, "cost-by-model")
        k = _keys(page)
        assert k["v4.hiddenBlocks"] == {"scope:studio": True} and k["v4.topN"] == {"scope:timeline": 5} and k["v4.activeLayout"] == "Layout A"
        assert "blk-off" in page.locator('[data-blk="studio"]').get_attribute("class") or page.locator('.sec[data-blk="studio"].blk-off').count() == 1
        page.goto(base + "/money?period=week", wait_until="networkidle")
        _wait_block(page, "price-volume")
        assert page.locator(".blk-off").count() == 0                    # money was untouched in A

        # replace needs a confirmation; same name keeps one entry
        _open_layouts(page)
        _panel_save(page, "Layout A")
        assert page.locator(".blk-lp .blk-confirm").is_visible()
        page.click('.blk-lp [data-l="keep"]')
        assert page.locator(".blk-sl").count() == 2
        _panel_save(page, "Layout A")
        page.click('.blk-lp [data-l="replace"]')
        assert page.locator(".blk-sl").count() == 2

        # delete needs a second click; deleting the active layout drops the "active" mark
        page.locator('.blk-sl:has-text("Layout B") [data-l="delete"]').click()
        assert page.locator(".blk-sl").count() == 2
        page.locator('.blk-sl:has-text("Layout B") [data-l="delete"]').click()
        assert page.locator(".blk-sl").count() == 1

        # reset /money does not touch /scope; back to original clears everything
        page.keyboard.press("Escape")
        _hide(page, '[data-blk="price-volume"] .blk-gear')
        _open_layouts(page)
        page.click('.blk-lp [data-l="reset"][data-p="money"]')
        assert page.locator(".blk-off").count() == 0
        k = _keys(page)
        assert k["v4.hiddenBlocks"] == {"scope:studio": True} and k["v4.topN"] == {"scope:timeline": 5}
        page.click('.blk-lp [data-l="orig"]')
        assert page.locator(".blk-lp .blk-confirm").is_visible()
        page.click('.blk-lp [data-l="no-orig"]')
        assert _keys(page)["v4.hiddenBlocks"] == {"scope:studio": True}
        page.click('.blk-lp [data-l="orig"]')
        page.click('.blk-lp [data-l="yes-orig"]')
        assert _keys(page) == {"v4.hiddenBlocks": None, "v4.layout": None, "v4.topN": None, "v4.activeLayout": None}
        assert page.evaluate("JSON.parse(localStorage.getItem('v4.savedLayouts'))").keys() == {"Layout A"}   # saved layouts are kept
        assert errors == []
    finally:
        ctx.close()


@pytest.mark.e2e
def test_layout_panel_says_when_storage_is_blocked(browser, base):
    ctx = browser.new_context(viewport={"width": 1400, "height": 900})
    ctx.add_init_script("""const bad = () => { throw new DOMException('blocked', 'SecurityError'); };
      Object.defineProperty(window, 'localStorage', { get: bad });""")
    page = ctx.new_page()
    page.set_default_timeout(TIMEOUT)
    try:
        page.goto(base + "/health?period=week", wait_until="networkidle")
        page.wait_for_selector("#layoutBtn")
        _open_layouts(page)
        assert "Layouts cannot be saved in this browser" in page.locator(".blk-lp").inner_text()
        assert page.locator("#blkLpName").is_disabled()
    finally:
        ctx.close()
