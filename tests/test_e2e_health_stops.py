"""/health: the cut and refused card and the error types follow the pills."""

import json
from datetime import datetime, timedelta, timezone

import pytest

playwright = pytest.importorskip("playwright")
from playwright.sync_api import sync_playwright

LAUNCH_ARGS = ["--disable-dev-shm-usage", "--disable-gpu"]


def _lines(capture_line, ts):
    out = []

    def add(provider, model, status=200, **extra):
        d = json.loads(capture_line(ts, provider=provider, model=model, status=status))
        d.update(extra)
        out.append(json.dumps(d))
    for _ in range(6):
        add("anthropic", "claude-sonnet-5-5", stop_reason="end_turn")
    for _ in range(2):
        add("anthropic", "claude-sonnet-5-5", stop_reason="max_tokens")
    add("anthropic", "claude-sonnet-5-5", stop_reason="refusal")
    add("anthropic", "claude-sonnet-5-5")  # before the capture kept stop reasons
    for _ in range(3):
        add("deepseek", "deepseek-v4-flash", stop_reason="stop")
    for _ in range(2):
        add("anthropic", "claude-sonnet-5-5", status=529, error_type="overloaded_error")
    add("deepseek", "deepseek-v4-flash", status=429, error_type="rate_limit_error")
    return out


def test_health_stop_card_and_error_types_follow_pills(dashboard_server, capture_line):
    ts = (datetime.now(timezone.utc) - timedelta(seconds=30)).strftime("%Y-%m-%dT%H:%M:%S")
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d") + ".jsonl"
    port = dashboard_server({today: "\n".join(_lines(capture_line, ts)) + "\n"})
    with sync_playwright() as p:
        browser = p.chromium.launch(args=LAUNCH_ARGS)
        try:
            page = browser.new_page(viewport={"width": 1400, "height": 900})
            page.set_default_timeout(30000)
            errors: list[str] = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.goto(f"http://127.0.0.1:{port}/health?period=day", wait_until="networkidle")
            summary = page.locator("#cutRefusedSummary")
            summary.wait_for()
            text = summary.inner_text()
            assert "2 cut + 1 refused / 12 calls with a stop reason" in text and "1 unknown" in text, text
            assert page.locator("#cutRefusedCard table").inner_text().count("claude-sonnet-5-5") == 1
            types = page.locator(".err-types").inner_text()
            assert "overloaded_error" in types and "rate_limit_error" in types and "529" in types
            # narrow to deepseek: no cut or refusal left, one error type
            page.click("#toggleScope")
            page.click('#col-providers .row[data-n="DeepSeek"] .only', force=True)
            page.wait_for_function("() => document.querySelector('#cutRefusedSummary').innerText.includes('/ 3 calls')")
            text = page.locator("#cutRefusedSummary").inner_text()
            assert "0 cut + 0 refused / 3 calls" in text, text
            types = page.locator(".err-types").inner_text()
            assert "rate_limit_error" in types and "overloaded_error" not in types
            assert errors == []
        finally:
            browser.close()
