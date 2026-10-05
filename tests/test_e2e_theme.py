"""v4 theme (light/dark) stays when changing page and on reload; one shared mechanism in app.js."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

pytest.importorskip("playwright")
from playwright.sync_api import sync_playwright

from tests.conftest import DEV_PAGES

pytestmark = pytest.mark.e2e

PAGES = ["/scope", "/money", "/health", "/pricing"] + (["/to-improve"] if DEV_PAGES else [])


def _seed(capture_line) -> dict[str, str]:
    now = datetime.now(timezone.utc) - timedelta(seconds=30)
    lines = [capture_line((now - timedelta(minutes=m)).strftime("%Y-%m-%dT%H:%M:%S"), app="alpha") for m in (5, 10, 40)]
    return {now.strftime("%Y-%m-%d") + ".jsonl": "\n".join(lines) + "\n"}


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_theme_kept_across_pages_and_reload(dashboard_server, capture_line, theme):
    port = dashboard_server(_seed(capture_line))
    other = "dark" if theme == "light" else "light"
    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--disable-gpu"])
        try:
            page = browser.new_page(viewport={"width": 1400, "height": 800})
            page.goto(f"http://127.0.0.1:{port}/scope?period=day", wait_until="networkidle")
            page.click(f'#theme button[data-t="{other}"]')   # leave the default first, then pick the wanted one
            page.click(f'#theme button[data-t="{theme}"]')
            assert page.evaluate("document.body.dataset.theme") == theme
            for path in PAGES[1:] + PAGES[:1]:
                page.goto(f"http://127.0.0.1:{port}{path}", wait_until="networkidle")
                assert page.evaluate("document.body.dataset.theme") == theme, path
                assert page.locator(f'#theme button[data-t="{theme}"].on').count() == 1, path
                page.reload(wait_until="networkidle")
                assert page.evaluate("document.body.dataset.theme") == theme, path + " (reload)"
            # the nav link itself (a real click) keeps it too
            page.click('header .nav a:has-text("Money")')
            page.wait_for_url("**/money**")
            assert page.evaluate("document.body.dataset.theme") == theme
        finally:
            browser.close()
