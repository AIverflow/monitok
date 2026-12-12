"""The app x model scorecard (/scope and /health) ends with a "What these columns mean" block:
one entry per table header, in header order, and the stated thresholds match the code."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

playwright = pytest.importorskip("playwright")  # graceful skip if not installed
from playwright.sync_api import sync_playwright

LAUNCH_ARGS = ["--disable-dev-shm-usage", "--disable-gpu"]
TIMEOUT = 30000

HEADERS = ["App", "Provider", "Model", "Health", "Calls", "Err", "Avg", "p95", "tok/s", "Slow", "Drift", "Cache",
           "Mix · cache", "Prompt", "Cost", "$/1k calls", "$/1M tok", "Value", "Verdict"]


def test_scorecard_glossary_on_scope_and_health(dashboard_server, capture_line):
    ts = (datetime.now(timezone.utc) - timedelta(seconds=30)).strftime("%Y-%m-%dT%H:%M:%S")  # clear of the exclusive window end
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d") + ".jsonl"
    lines = [capture_line(ts, app="hermes", model="deepseek-v4-flash", provider="deepseek", latency_s=0.5 + 0.1 * i,
                          tokens_in=50, tokens_out=20, cost=0.01) for i in range(6)]
    port = dashboard_server({today: "\n".join(lines) + "\n"})
    with sync_playwright() as p:
        browser = p.chromium.launch(args=LAUNCH_ARGS)
        try:
            page = browser.new_page(viewport={"width": 1600, "height": 900})
            page.set_default_timeout(TIMEOUT)
            errors: list[str] = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
            for path in ("scope", "health"):
                page.goto(f"http://127.0.0.1:{port}/{path}?period=day&scopeBy=app,provider,model&healthBy=app,provider,model", wait_until="networkidle")
                page.wait_for_selector("table.amt tbody tr")
                heads = [h.strip(" \u25be\u25b4") for h in page.locator("table.amt thead tr:last-child th").all_inner_texts()]
                # /scope has one extra Activity column after Model, and its glossary ends with an Activity entry
                expected = HEADERS[:3] + ["Activity"] + HEADERS[3:] if path == "scope" else HEADERS
                assert heads == expected, (path, heads)
                gl = page.locator(".amt-gl")
                assert gl.count() == 1, path
                assert "What these columns mean" in gl.inner_text()
                gl.locator("summary").click()  # the glossary is collapsed by default; hidden text reads as empty
                terms = gl.locator("dt").all_inner_texts()
                glossary = HEADERS + ["Activity"] if path == "scope" else HEADERS
                assert terms == glossary, (path, terms)  # every column, header order, none twice
                defs = gl.locator("dd").all_inner_texts()
                assert len(defs) == len(glossary) and all(d.strip() for d in defs)
                text = " ".join(defs)
                # thresholds come from the code: 5 calls, slow = 15 s, drift red above +20 %
                assert "5 calls" in text and "15 s" in text and "+20 %" in text
                # the block sits under the table and its colour legend
                box = page.locator("table.amt").bounding_box()
                assert gl.bounding_box()["y"] > box["y"] + box["height"], path
            assert errors == []
        finally:
            browser.close()
