"""Header "Prices" link: neutral without a recent price-update error, red with the count when one is logged."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

playwright = pytest.importorskip("playwright")
from playwright.sync_api import sync_playwright

from monitok import autopricing as ap

LAUNCH_ARGS = ["--disable-dev-shm-usage", "--disable-gpu"]


def test_prices_link_red_only_with_recent_error(dashboard_server, capture_line, tmp_path, monkeypatch):
    log = tmp_path / "plog.jsonl"
    monkeypatch.setattr(ap, "LOG_FILE", str(log))
    ts = (datetime.now(timezone.utc) - timedelta(seconds=30)).strftime("%Y-%m-%dT%H:%M:%S")
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d") + ".jsonl"
    port = dashboard_server({today: capture_line(ts, model="deepseek-chat", provider="deepseek") + "\n"})
    monkeypatch.setattr(ap, "ENABLED", True)  # after boot: no fetch is ever started
    base = f"http://127.0.0.1:{port}"
    now = datetime.now(timezone.utc).strftime(ap.TS_FORMAT)

    with sync_playwright() as p:
        browser = p.chromium.launch(args=LAUNCH_ARGS)
        try:
            page = browser.new_page(viewport={"width": 1500, "height": 900})
            page.goto(f"{base}/pricing", wait_until="networkidle")
            link = page.locator("#pstat")
            assert page.locator("[id=pstat]").count() == 1
            link.wait_for()
            assert link.inner_text() == "Prices"
            assert "bad" not in (link.get_attribute("class") or "")
            assert "no attempt yet" in page.locator("#srcs").inner_text()

            log.write_text(json.dumps({"ts": now, "source": "nous", "ok": False, "models": 0, "error": "boom portal"}) + "\n")
            page.reload(wait_until="networkidle")
            page.wait_for_selector("#pstat.bad", timeout=10000)
            assert page.locator("#pstat").inner_text() == "Prices: 1"
            assert "boom portal" in page.locator("#srcs").text_content()
            assert page.eval_on_selector("#pstat", "e => getComputedStyle(e).color") == "rgb(208, 59, 59)"
            page.goto(f"{base}/money", wait_until="networkidle")
            page.wait_for_selector("#pstat.bad", timeout=10000)
        finally:
            browser.close()
