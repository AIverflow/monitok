"""Actual/estimated spend split on the cost KPI card (index + v3).

Seed: OpenRouter positive and zero actual charges on a shared model across two
apps, one legacy estimate, and one call to an unknown model (ghost app).
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

pytest.importorskip("playwright")
from playwright.sync_api import sync_playwright

LAUNCH_ARGS = ["--disable-dev-shm-usage", "--disable-gpu"]


def _files(capture_line) -> dict[str, str]:
    now = datetime.now(timezone.utc) - timedelta(seconds=30)  # clear of the exclusive window end
    ts = now.strftime("%Y-%m-%dT%H:%M:%S")

    def row(reported_cost=None, **kw) -> str:
        d = json.loads(capture_line(ts, tokens_in=1000, tokens_out=100, **kw))
        if reported_cost is not None:
            d["reported_cost_usd"] = reported_cost
            d["reported_cost_source"] = "openrouter.usage.cost"
        return json.dumps(d)

    lines = [
        row(app="hermes", model="shared/test", provider="openrouter", reported_cost=1.25),
        row(app="python", model="shared/test", provider="openrouter", reported_cost=0),
        row(app="hermes", model="deepseek-chat", provider="deepseek", cost=0.3),
        row(app="ghost", model="zz-unknown-model-9", provider="mystery", cost=None),
    ]
    return {now.strftime("%Y-%m-%d") + ".jsonl": "\n".join(lines) + "\n"}


def test_scope_scorecard_distinguishes_free_unknown_and_zero_observed(dashboard_server, capture_line):
    now = datetime.now(timezone.utc) - timedelta(seconds=30)  # clear of the exclusive window end
    ts = now.strftime("%Y-%m-%dT%H:%M:%S")
    lines = [
        capture_line(ts, app="free-app", model="stepfun/step-3.7-flash:free", provider="openrouter"),
        capture_line(ts, app="unknown-app", model="zz-unknown-model-9", provider="mystery"),
        capture_line(ts, app="zero-app", model="deepseek-chat", provider="deepseek",
                     status=500, tokens_in=0, tokens_out=0),
    ]
    files = {now.strftime("%Y-%m-%d") + ".jsonl": "\n".join(lines) + "\n"}
    port = dashboard_server(files)

    with sync_playwright() as p:
        browser = p.chromium.launch(args=LAUNCH_ARGS)
        try:
            page = browser.new_page()
            errors: list[str] = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.goto(f"http://127.0.0.1:{port}/scope?period=day", wait_until="networkidle")
            page.wait_for_timeout(4000)  # the scorecard renders after the first paint; rAF polling alone times out
            page.wait_for_selector('#mx tr[data-m$="stepfun/step-3.7-flash:free"]', timeout=15000)
            page.wait_for_selector('#mx tr[data-m$="zz-unknown-model-9"]', timeout=15000)
            page.wait_for_selector('#mx tr[data-m$="deepseek-chat"]', timeout=15000)

            free = page.locator('#mx tr[data-m$="stepfun/step-3.7-flash:free"]').inner_text()
            unknown = page.locator('#mx tr[data-m$="zz-unknown-model-9"]').inner_text()
            zero = page.locator('#mx tr[data-m$="deepseek-chat"]').inner_text()
            assert "Free" in free, free
            assert "unpriced" in unknown, unknown
            assert "nil" in zero, zero
            assert not errors, f"page errors: {errors}"
        finally:
            browser.close()
