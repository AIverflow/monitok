"""/pricing smoke: renders, no JS error, filters, edit + save + free + reset roundtrip (isolated files)."""

from __future__ import annotations

import json
import urllib.request
from datetime import datetime, timedelta, timezone

import pytest

playwright = pytest.importorskip("playwright")
from playwright.sync_api import sync_playwright

from monitok import pricing

LAUNCH_ARGS = ["--disable-dev-shm-usage", "--disable-gpu"]


def test_pricing_page_roundtrip(dashboard_server, capture_line, tmp_path, monkeypatch):
    ov = tmp_path / "ov.json"
    monkeypatch.setenv("MONITOK_PRICE_OVERRIDES_FILE", str(ov))
    pricing._ov_cache = None
    ts = (datetime.now(timezone.utc) - timedelta(seconds=30)).strftime("%Y-%m-%dT%H:%M:%S")  # clear of the exclusive window end
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d") + ".jsonl"
    lines = [capture_line(ts, model="deepseek-chat", provider="deepseek", tokens_in=1_000_000, tokens_out=0) for _ in range(2)]
    # current captures carry no embedded cost; drop the fixture's legacy total_cost_usd so mystery-model is "unpriced"
    mystery = json.loads(capture_line(ts, model="mystery-model", provider="acme", tokens_in=1_000_000, tokens_out=0))
    mystery.pop("total_cost_usd", None)
    lines += [json.dumps(mystery)]
    port = dashboard_server({today: "\n".join(lines) + "\n"})
    base = f"http://127.0.0.1:{port}"

    with sync_playwright() as p:
        browser = p.chromium.launch(args=LAUNCH_ARGS)
        try:
            page = browser.new_page(viewport={"width": 1500, "height": 900})
            errors: list[str] = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)

            page.goto(f"{base}/pricing", wait_until="networkidle")
            page.wait_for_selector("#tbl tbody tr", timeout=15000)
            assert page.locator("#period button.on").get_attribute("data-p") == "week"  # default period
            assert page.locator("#scope").count() == 0  # no scope bar
            assert page.locator("#pstat.on").count() == 1
            assert page.locator("#tbl tbody tr").count() == 2

            # filters: unpriced only, search
            page.check("#funp")
            assert page.locator("#tbl tbody tr").count() == 1
            assert "mystery-model" in page.locator("#tbl tbody tr").inner_text()
            page.uncheck("#funp")
            page.fill("#fq", "deepseek")
            assert page.locator("#tbl tbody tr").count() == 1
            page.fill("#fq", "")

            row = page.locator('#tbl tbody tr:has-text("mystery-model")')
            row.locator(".ri").fill("2")
            row.locator(".ro").fill("4")
            row.locator(".rc").fill("1")
            row.locator(".rdate").fill("2020-01-01")
            row.locator(".save").click()
            page.wait_for_selector('#tbl tbody tr:has-text("mystery-model") .src.manual', timeout=10000)
            saved = json.loads(ov.read_text())["overrides"][0]
            assert (saved["provider"], saved["model"], saved["in"], saved["effective_from"]) == ("Acme", "mystery-model", 2.0, "2020-01-01")
            assert page.locator('#tbl tbody tr:has-text("mystery-model") td.r').nth(3).inner_text() != ""
            cost = json.load(urllib.request.urlopen(f"{base}/api/prices?period=week"))["prices"]
            assert next(r for r in cost if r["model"] == "mystery-model")["cost"] == pytest.approx(2.0)

            row.locator(".free").click()
            page.wait_for_function("() => [...document.querySelectorAll('#tbl tbody tr')].some(r => r.textContent.includes('mystery-model') && r.querySelector('.ri').value === '0')")
            assert json.loads(ov.read_text())["overrides"][0]["out"] == 0.0

            row.locator(".reset").click()
            page.wait_for_selector('#tbl tbody tr:has-text("mystery-model") .src.unknown', timeout=10000)
            assert json.loads(ov.read_text())["overrides"] == []

            # validation error is shown, nothing written
            row.locator(".ri").fill("-1")
            row.locator(".ro").fill("1")
            row.locator(".rc").fill("1")
            row.locator(".save").click()
            page.wait_for_selector("#msg.err", timeout=5000)

            # period switch keeps working; old route redirects
            page.click('#period button[data-p="day"]')
            page.wait_for_function("() => document.querySelector('#period button.on').dataset.p === 'day'")
            # the header date picker drives offset here too
            page.fill("#tdate", page.evaluate("() => localYmd(new Date(Date.now() - 864e5))"))
            page.wait_for_function("() => location.search.includes('offset=1')", timeout=10000)
            page.goto(f"{base}/pricing-gaps", wait_until="networkidle")
            assert page.url.endswith("/pricing")
            assert errors == []
        finally:
            browser.close()
    pricing._ov_cache = None


def _badge_files(capture_line, with_unpriced: bool):
    ts = (datetime.now(timezone.utc) - timedelta(seconds=30)).strftime("%Y-%m-%dT%H:%M:%S")  # clear of the exclusive window end
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d") + ".jsonl"
    lines = [capture_line(ts, model="deepseek-chat", provider="deepseek", tokens_in=1000, tokens_out=0) for _ in range(2)]
    if with_unpriced:
        # no embedded cost + no known rate -> price_label "unpriced"
        mystery = json.loads(capture_line(ts, model="mystery-model", provider="acme", tokens_in=1000, tokens_out=0))
        del mystery["total_cost_usd"]
        lines += [json.dumps(mystery) for _ in range(3)]
    return {today: "\n".join(lines) + "\n"}


def test_unpriced_badge_links_to_pricing(dashboard_server, capture_line, tmp_path, monkeypatch):
    """Header badge counts unpriced provider/model rows and links to their calls in Pricing."""
    monkeypatch.setenv("MONITOK_PRICE_OVERRIDES_FILE", str(tmp_path / "ov.json"))
    pricing._ov_cache = None
    port = dashboard_server(_badge_files(capture_line, True))
    base = f"http://127.0.0.1:{port}"
    with sync_playwright() as p:
        browser = p.chromium.launch(args=LAUNCH_ARGS)
        try:
            page = browser.new_page(viewport={"width": 1500, "height": 900})
            errors: list[str] = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            for path in ("/scope?period=day", "/money?period=day", "/health?period=day"):
                page.goto(base + path, wait_until="networkidle")
                page.wait_for_selector("#unp:not([hidden])", timeout=10000)
                assert page.locator("#unp").inner_text() == "unpriced : 1 model, 3 calls"
                assert "1 provider/model pair has 3 calls without a price" in page.locator("#unp").get_attribute("title")
            href = page.locator("#unp").get_attribute("href")
            assert "unpriced=1" in href and "period=day" in href and "offset=0" in href
            page.click("#unp")
            page.wait_for_selector("#tbl tbody tr", timeout=10000)
            assert page.locator("#funp").is_checked()
            assert page.locator("#tbl tbody tr").count() == 1
            assert "mystery-model" in page.locator("#tbl tbody tr").inner_text()
            cells = page.locator("#tbl tbody tr td")
            assert cells.nth(2).inner_text() == "3"
            assert cells.nth(3).inner_text() == "3"
            assert errors == []
        finally:
            browser.close()


def test_unpriced_badge_hidden_when_zero(dashboard_server, capture_line, tmp_path, monkeypatch):
    monkeypatch.setenv("MONITOK_PRICE_OVERRIDES_FILE", str(tmp_path / "ov.json"))
    pricing._ov_cache = None
    port = dashboard_server(_badge_files(capture_line, False))
    with sync_playwright() as p:
        browser = p.chromium.launch(args=LAUNCH_ARGS)
        try:
            page = browser.new_page(viewport={"width": 1500, "height": 900})
            page.goto(f"http://127.0.0.1:{port}/scope?period=day", wait_until="networkidle")
            page.wait_for_selector("#kpis .kpi", timeout=15000)
            page.wait_for_timeout(500)
            assert page.locator("#unp").count() == 1 and page.locator("#unp").is_hidden()
        finally:
            browser.close()
