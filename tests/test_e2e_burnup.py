"""Burn-up label and tooltip say above/below previous period, with the sign of current minus previous."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

pytest.importorskip("playwright")
from playwright.sync_api import sync_playwright

pytestmark = pytest.mark.e2e


def _seed(capture_line, current: float, previous: float) -> dict[str, str]:
    now = datetime.now(timezone.utc) - timedelta(seconds=30)
    stamp = lambda t: t.strftime("%Y-%m-%dT%H:%M:%S")
    lines = [capture_line(stamp(now), cost=current), capture_line(stamp(now - timedelta(minutes=90)), cost=previous)]
    return {now.strftime("%Y-%m-%d") + ".jsonl": "\n".join(lines) + "\n"}


def _label(port: int) -> str:
    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--disable-gpu"])
        try:
            page = browser.new_page(viewport={"width": 1400, "height": 900})
            page.goto(f"http://127.0.0.1:{port}/money?period=h1", wait_until="networkidle")
            card = page.locator(".card", has=page.locator("h3", has_text="Burn-up"))
            node = card.locator("svg text", has_text="previous period").first
            node.wait_for()
            return node.text_content()
        finally:
            browser.close()


def test_label_above_previous_period(dashboard_server, capture_line):
    label = _label(dashboard_server(_seed(capture_line, current=3.0, previous=1.0)))
    assert label == "+$2.00 above previous period"


def test_label_below_previous_period(dashboard_server, capture_line):
    label = _label(dashboard_server(_seed(capture_line, current=1.0, previous=3.0)))
    # the label sits on the widest gap, which here is the early point where the current curve is still at 0
    assert label == "-$3.00 below previous period"
