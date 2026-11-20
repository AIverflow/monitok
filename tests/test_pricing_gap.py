"""Rate-gap badge: header "Prices" link turns amber on a gap alert (error red wins); /pricing shows "Gap vs real"."""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

playwright = pytest.importorskip("playwright")
from playwright.sync_api import sync_playwright

from monitok import autopricing as ap
from monitok import pricing

LAUNCH_ARGS = ["--disable-dev-shm-usage", "--disable-gpu"]
# Our rate for the alert model: 1.0 USD per 1M input tokens (override). Each call = 1M input tokens.
OURS = 1.0


def _gap_lines(capture_line, reported: float) -> dict[str, str]:
    """30 OpenRouter calls of 'gap-model' reported at ``reported`` (ours is OURS per call), plus 3 calls of
    'zz-no-rate-model' (no rate => unpriced)."""
    ts = (datetime.now(timezone.utc) - timedelta(seconds=30)).strftime("%Y-%m-%dT%H:%M:%S")
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d") + ".jsonl"

    def line(model: str, cost: float) -> str:
        row = json.loads(capture_line(ts, model=model, provider="openrouter", tokens_in=1_000_000, tokens_out=0, cost=cost))
        row.update(reported_cost_usd=cost, reported_cost_source="openrouter.usage.cost")
        return json.dumps(row)

    lines = [line("gap-model", reported) for _ in range(30)] + [line("zz-no-rate-model", 0.2) for _ in range(3)]
    return {today: "\n".join(lines) + "\n"}


@pytest.fixture
def _override(tmp_path, monkeypatch):
    ov = tmp_path / "ov.json"
    ov.write_text(json.dumps({"overrides": [{"provider": "OpenRouter", "model": "gap-model", "in": OURS, "out": 0.0, "cache_read": 0.0}]}))
    monkeypatch.setenv("MONITOK_PRICE_OVERRIDES_FILE", str(ov))
    pricing._ov_cache = None
    yield
    pricing._ov_cache = None


def _shot(page, name: str) -> None:
    """Screenshot to the directory in PRICING_GAP_SHOTS, when set (manual review; nothing written otherwise)."""
    shots = os.environ.get("PRICING_GAP_SHOTS")
    if shots:
        Path(shots).mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(Path(shots) / name), full_page=True)


def test_gap_alert_amber_link_and_column(dashboard_server, capture_line, tmp_path, monkeypatch, _override):
    port = dashboard_server(_gap_lines(capture_line, reported=0.5))
    base = f"http://127.0.0.1:{port}"
    log = tmp_path / "plog.jsonl"
    monkeypatch.setattr(ap, "LOG_FILE", str(log))
    monkeypatch.setattr(ap, "ENABLED", True)  # after boot: no fetch is ever started

    with sync_playwright() as p:
        browser = p.chromium.launch(args=LAUNCH_ARGS)
        try:
            page = browser.new_page(viewport={"width": 1500, "height": 900})
            errors: list[str] = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.goto(f"{base}/pricing", wait_until="networkidle")
            page.wait_for_selector("#tbl tbody tr", timeout=15000)

            # Column: +100 % for the alert model (ours 1.0 vs reported 0.5), amber; no rate = "unpriced".
            header = page.locator("#tbl thead th", has_text="Gap vs real")
            assert "last 30 days" in header.get_attribute("title")
            assert "Our rate vs the cost OpenRouter reported" in header.get_attribute("title")
            gap_cell = page.locator('#tbl tbody tr:has-text("gap-model") td.gapw')
            assert gap_cell.inner_text() == "+100.0 %"
            assert page.locator('#tbl tbody tr:has-text("zz-no-rate-model") td').nth(12).inner_text() == "unpriced"
            _shot(page, "pricing-gap-dark.png")

            # Light theme: same column, same amber.
            page.click('#theme button[data-t="light"]')
            _shot(page, "pricing-gap-light.png")
            page.click('#theme button[data-t="dark"]')

            # Header link: amber (no count), tooltip names the alert.
            link = page.locator("#pstat")
            link.wait_for()
            page.wait_for_selector("#pstat.gap", timeout=10000)
            assert link.inner_text() == "Prices"
            assert "bad" not in (link.get_attribute("class") or "")
            assert "1 model differs from real cost by more than 10 %." in link.get_attribute("title")
            assert page.eval_on_selector("#pstat", "e => getComputedStyle(e).color") == "rgb(250, 178, 25)"
            page.goto(f"{base}/money", wait_until="networkidle")
            page.wait_for_selector("#pstat.gap", timeout=10000)

            # Error keeps priority: a recent price update error turns the link red, not amber.
            ts = datetime.now(timezone.utc).strftime(ap.TS_FORMAT)
            log.write_text(json.dumps({"ts": ts, "source": "openrouter", "ok": False, "models": 0, "error": "boom"}) + "\n")
            page.reload(wait_until="networkidle")
            page.wait_for_selector("#pstat.bad", timeout=10000)
            assert page.locator("#pstat").inner_text() == "Prices: 1"
            assert "gap" not in (page.locator("#pstat").get_attribute("class") or "")
            assert errors == []
        finally:
            browser.close()


def test_no_alert_normal_link_and_plain_gap(dashboard_server, capture_line, tmp_path, monkeypatch, _override):
    # reported 1.0 = ours 1.0 => gap 0.0 %, no alert
    port = dashboard_server(_gap_lines(capture_line, reported=1.0))
    base = f"http://127.0.0.1:{port}"
    monkeypatch.setattr(ap, "ENABLED", True)

    with sync_playwright() as p:
        browser = p.chromium.launch(args=LAUNCH_ARGS)
        try:
            page = browser.new_page(viewport={"width": 1500, "height": 900})
            page.goto(f"{base}/pricing", wait_until="networkidle")
            page.wait_for_selector("#tbl tbody tr", timeout=15000)
            assert page.locator('#tbl tbody tr:has-text("gap-model") td.gapw').count() == 0
            assert page.locator('#tbl tbody tr:has-text("gap-model") td').nth(12).inner_text() == "0.0 %"
            link = page.locator("#pstat")
            page.wait_for_function("() => document.querySelector('#pstat').title.startsWith('Price sources')", timeout=10000)
            # Neutral link: neither red (error) nor amber (gap). "on" marks the current page, not a status.
            assert not {"bad", "gap"} & set(link.get_attribute("class").split())
            assert "differs" not in link.get_attribute("title")
        finally:
            browser.close()
