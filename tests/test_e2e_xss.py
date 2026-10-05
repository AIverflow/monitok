"""Names that come from traffic (model, app) are escaped on every public v4 page, tooltips included."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

pytest.importorskip("playwright")
from playwright.sync_api import sync_playwright

pytestmark = pytest.mark.e2e

EVIL_MODEL = '<img src=x onerror="window.__xss=1">'
EVIL_APP = '<svg onload="window.__xss=2">'
EVIL_PROVIDER = '<img src=y onerror="window.__xss=3">'

# a name that still matches a known price (substring), so the price and cache charts, which skip unpriced models, show it too
EVIL_PRICED = 'deepseek-v4-flash<img src=x onerror="window.__xss=1">'

PAGES = ["/", "/money", "/health", "/pricing"]

# Fires a mousemove on every element that carries a tooltip or a row handler, and after each one looks (synchronously, so a
# tooltip that the next element overwrites is still seen) for an element built from the traffic names. Returns where they landed.
_HOVER_ALL = """() => {
  const found = [], bad = 'img[src="x"], img[src="y"], svg[onload], [onerror]';
  const where = n => { const c = []; for (let e = n.parentElement; e && c.length < 4; e = e.parentElement) c.push(e.tagName + (e.id ? "#" + e.id : "") + (typeof e.className === "string" && e.className ? "." + e.className : "")); return c.join(" < "); };
  for (const n of document.querySelectorAll("svg rect, svg circle, svg path, svg text, td, th, .pill, .row, .gl, .pick, .mc, [data-m]")) {
    n.dispatchEvent(new MouseEvent("mousemove", { bubbles: true }));
    for (const x of document.querySelectorAll(bad)) found.push(where(x));
  }
  for (const x of document.querySelectorAll(bad)) found.push(where(x));
  return found;
}"""


def _seed(capture_line) -> dict[str, str]:
    now = datetime.now(timezone.utc)
    stamp = lambda minutes: (now - timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%S")
    lines = []
    # enough calls per model, app and provider (5+) for every chart to draw its points, tooltips included
    for i in range(14):
        lines.append(capture_line(stamp(3 + 4 * i), model=EVIL_MODEL, app=EVIL_APP, provider=EVIL_PROVIDER, latency_s=0.5 + i % 5,
                                  tokens_in=500 + 40 * i, tokens_out=300 + 10 * i, cost=0.01, cached_tokens=200 if i % 2 else None))
    for status in (429, 500, 500, 404, 401):
        lines.append(capture_line(stamp(20 + status % 7), model=EVIL_MODEL, app=EVIL_APP, provider=EVIL_PROVIDER, status=status, cost=0.0))
    for i in range(8):
        lines.append(capture_line(stamp(2 + 6 * i), model=EVIL_MODEL, app="test", provider="deepseek", latency_s=1 + i % 3, tokens_in=300, tokens_out=100, cost=0.01))
        lines.append(capture_line(stamp(1 + 6 * i), model="deepseek-v4-flash", app="test", provider="deepseek", latency_s=0.8 + i % 4,
                                  tokens_in=700, tokens_out=400, cost=0.01, cached_tokens=300))
    for i in range(8):
        lines.append(capture_line(stamp(4 + 5 * i), model=EVIL_PRICED, app="test", provider="deepseek", latency_s=1 + i % 3,
                                  tokens_in=600, tokens_out=200, cost=0.01, cached_tokens=250))
    return {now.strftime("%Y-%m-%d") + ".jsonl": "\n".join(lines) + "\n"}


@pytest.fixture()
def browser_page():
    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--disable-gpu"])
        try:
            yield browser.new_page(viewport={"width": 1400, "height": 900})
        finally:
            browser.close()


@pytest.mark.parametrize("path", PAGES)
def test_traffic_names_never_execute(dashboard_server, capture_line, browser_page, path):
    port = dashboard_server(_seed(capture_line))
    page = browser_page
    page.goto(f"http://127.0.0.1:{port}{path}?period=day", wait_until="networkidle")
    injected = page.evaluate(_HOVER_ALL)
    assert injected == []
    assert page.evaluate("window.__xss") is None
    # the escaped name is shown as text, not dropped
    assert "<img" in page.inner_text("body")
