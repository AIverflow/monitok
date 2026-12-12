"""/cache page: reachable, menu link active, Cache savings and Cache hit per model moved there from /money and /health."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from playwright.sync_api import sync_playwright


def _files(capture_line) -> dict[str, str]:
    now = datetime.now(timezone.utc) - timedelta(seconds=30)
    lines = [capture_line((now - timedelta(seconds=j)).strftime("%Y-%m-%dT%H:%M:%S"), provider="anthropic", model="claude-haiku-4-5",
                          tokens_in=1000, tokens_out=50, cache_read_input_tokens=9000, cost=None) for j in range(4)]
    return {now.strftime("%Y-%m-%d") + ".jsonl": "\n".join(lines) + "\n"}


def test_cache_page_and_moved_cards(dashboard_server, capture_line):
    port = dashboard_server(_files(capture_line))
    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--disable-gpu"])
        try:
            page = browser.new_page(viewport={"width": 1400, "height": 1000})
            errors: list[str] = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            resp = page.goto(f"http://127.0.0.1:{port}/cache?period=day", wait_until="networkidle")
            assert resp.status == 200
            page.locator(".card h3", has_text="Cache hit per model").wait_for()
            assert page.locator("header a.on").inner_text().strip() == "Cache"
            assert page.locator(".sec", has_text="Cache savings").count() == 1
            assert page.locator(".card h3", has_text="Cache discount").is_visible()
            assert page.locator(".card h3", has_text="Cache hit per model").is_visible()
            assert errors == [], errors
            page.goto(f"http://127.0.0.1:{port}/money?period=day", wait_until="networkidle")
            page.locator(".sec", has_text="Where the cost comes from").wait_for()
            assert page.locator(".sec", has_text="Cache savings").count() == 0
            page.goto(f"http://127.0.0.1:{port}/health?period=day", wait_until="networkidle")
            page.locator(".sec", has_text="Latency and context").wait_for()
            assert page.locator("h3", has_text="Cache hit per model").count() == 0
            assert errors == [], errors
        finally:
            browser.close()
