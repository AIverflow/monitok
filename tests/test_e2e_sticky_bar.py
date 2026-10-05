"""Sticky scope bar (v4): page select, Period popover, Reset zoom; Scope watch list visibility."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

pytest.importorskip("playwright")
from playwright.sync_api import sync_playwright

LAUNCH_ARGS = ["--disable-dev-shm-usage", "--disable-gpu"]
FRENCH = ("regarder", "Aucune", "erreur", "Fournisseur", "Statut", "Nombre", "en cours", "termin")


def _seed(capture_line, *, errors: bool) -> dict[str, str]:
    now = datetime.now(timezone.utc) - timedelta(seconds=30)
    stamp = lambda d: (now - d).strftime("%Y-%m-%dT%H:%M:%S")
    lines = [capture_line(stamp(timedelta(minutes=m)), app="alpha", provider="deepseek", status=200) for m in (5, 10, 40)]
    if errors:
        lines.append(capture_line(stamp(timedelta(minutes=20)), app="alpha", provider="deepseek", status=503))
    return {now.strftime("%Y-%m-%d") + ".jsonl": "\n".join(lines) + "\n"}


def _open(browser, port, path):
    page = browser.new_page(viewport={"width": 1400, "height": 800})
    page.goto(f"http://127.0.0.1:{port}{path}", wait_until="networkidle")
    page.wait_for_selector("#timeline path", state="attached", timeout=15000)
    return page


def test_watch_list_hidden_without_errors(dashboard_server, capture_line):
    port = dashboard_server(_seed(capture_line, errors=False))
    with sync_playwright() as p:
        browser = p.chromium.launch(args=LAUNCH_ARGS)
        try:
            page = _open(browser, port, "/scope?period=day")
            assert page.locator("#watchErrors").is_hidden()
            assert page.locator('[data-block="watch-errors"]').is_hidden()
            assert "Watch list" not in page.locator("#main").inner_text()
            ids = page.evaluate("() => { const a = [...document.querySelectorAll('[id]')].map(e => e.id); return a.filter((x, i) => a.indexOf(x) !== i); }")
            assert ids == []
        finally:
            browser.close()


def test_watch_list_visible_with_errors_in_english(dashboard_server, capture_line):
    port = dashboard_server(_seed(capture_line, errors=True))
    with sync_playwright() as p:
        browser = p.chromium.launch(args=LAUNCH_ARGS)
        try:
            page = _open(browser, port, "/scope?period=day")
            assert page.locator("#watchErrors").is_visible()
            title = page.locator('[data-block="watch-errors"]')
            assert title.is_visible() and "watch list" in title.inner_text().lower()
            text = page.locator("#watchErrors").inner_text() + title.inner_text()
            assert not [w for w in FRENCH if w in text], text
            assert "Last error" in text
        finally:
            browser.close()


def test_sticky_page_select_keeps_query(dashboard_server, capture_line):
    port = dashboard_server(_seed(capture_line, errors=False))
    with sync_playwright() as p:
        browser = p.chromium.launch(args=LAUNCH_ARGS)
        try:
            page = _open(browser, port, "/scope?period=week&apps=alpha")
            assert page.input_value("#pageSel") == "scope"
            page.evaluate("window.scrollTo(0, 2000)")
            page.wait_for_selector("#scope.stuck #pageSel", state="visible")
            assert page.locator("header").is_hidden() or page.evaluate("document.querySelector('header').getBoundingClientRect().bottom") <= 0
            page.select_option("#pageSel", "money")
            page.wait_for_url("**/money?**")
            qs = page.evaluate("Object.fromEntries(new URL(location.href).searchParams)")
            assert qs["period"] == "week" and qs["apps"] == "alpha"
            assert page.input_value("#pageSel") == "money"
        finally:
            browser.close()


@pytest.mark.parametrize("collapsed", [True, False])
def test_sticky_period_popover_and_reset_zoom(dashboard_server, capture_line, collapsed):
    port = dashboard_server(_seed(capture_line, errors=False))
    with sync_playwright() as p:
        browser = p.chromium.launch(args=LAUNCH_ARGS)
        try:
            page = browser.new_page(viewport={"width": 1400, "height": 800})
            page.add_init_script(f"localStorage.setItem('v4.scopeCollapsed', '{1 if collapsed else 0}')")
            page.goto(f"http://127.0.0.1:{port}/scope?period=day", wait_until="networkidle")
            page.wait_for_selector("#timeline path", state="attached", timeout=15000)
            assert page.locator("#zbar").is_hidden()
            assert "Day" in page.inner_text("#perBtn")

            # period change from the popover after scrolling
            page.evaluate("window.scrollTo(0, 2000)")
            page.click("#perBtn")
            assert page.locator("#ppop").is_visible() and page.locator("#ppop #period").is_visible()
            page.click('#ppop #period button[data-p="week"]')
            page.wait_for_function("() => new URL(location.href).searchParams.get('period') === 'week'", timeout=10000)
            assert page.locator("#ppop").is_hidden()
            assert "Week" in page.inner_text("#perBtn")
            assert page.locator("header #period").count() == 1   # controls went back to the header

            # zoom -> Reset zoom shows in the sticky bar, pops one level
            page.click("#perBtn")
            page.click('#ppop #period button[data-p="day"]')
            page.wait_for_function("() => new URL(location.href).searchParams.get('period') === 'day'", timeout=10000)
            page.wait_for_selector("#timeline path", state="attached", timeout=15000)
            sel = "#timeline rect[data-crosshair-hit]"
            page.locator(sel).scroll_into_view_if_needed()
            box = page.locator(sel).bounding_box()
            y = box["y"] + box["height"] / 2
            page.mouse.move(box["x"] + 2, y)
            page.mouse.down()
            page.mouse.move(box["x"] + box["width"] * 0.5, y, steps=3)
            page.mouse.move(box["x"] + box["width"] - 2, y, steps=3)
            page.mouse.up()
            page.wait_for_function("() => new URL(location.href).searchParams.has('from')", timeout=10000)
            assert page.locator("#scope #zbar").is_visible()
            page.click("#zbar")
            page.wait_for_function("() => !location.search.includes('from=')", timeout=10000)
            assert page.locator("#zbar").is_hidden()
            assert page.evaluate("() => new URL(location.href).searchParams.get('period')") == "day"

            ids = page.evaluate("() => { const a = [...document.querySelectorAll('[id]')].map(e => e.id); return a.filter((x, i) => a.indexOf(x) !== i); }")
            assert ids == []
        finally:
            browser.close()
