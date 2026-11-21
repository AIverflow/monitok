"""/money "Levers": what a 10% change saves (charts/levers.js). Rates from pricing.py: haiku-4-5 [1.00, 5.00, 0.10, 1.25], deepseek-v4-flash 0.15 / 0.60 / 0.003 per 1M (the rates /api shows)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

pytest.importorskip("playwright")
from playwright.sync_api import sync_playwright

pytestmark = pytest.mark.e2e


def _stamp(t: datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%S")


def _files(capture_line) -> dict[str, str]:
    now = datetime.now(timezone.utc) - timedelta(seconds=30)
    lines = []
    for j in range(4):   # haiku: in 4M, out 2M, cache read 80M, cache write 8M
        lines.append(capture_line(_stamp(now - timedelta(seconds=j)), provider="anthropic", model="claude-haiku-4-5", tokens_in=1_000_000,
                                  tokens_out=500_000, cache_read_input_tokens=20_000_000, cache_creation_input_tokens=2_000_000, cost=None))
    for j in range(4):   # deepseek: in 12M, out 3.2M, no cache tokens
        lines.append(capture_line(_stamp(now - timedelta(seconds=10 + j)), provider="deepseek", model="deepseek-v4-flash",
                                  tokens_in=3_000_000, tokens_out=800_000, cost=None))
    return {now.strftime("%Y-%m-%d") + ".jsonl": "\n".join(lines) + "\n"}


def _saved(page) -> list[tuple[str, float]]:
    return page.locator("#levers [data-lever]").evaluate_all("els => els.map(e => [e.dataset.lever, parseFloat(e.dataset.saved)])")


def _open(browser, port):
    page = browser.new_page(viewport={"width": 1400, "height": 1000})
    page.goto(f"http://127.0.0.1:{port}/money?period=day", wait_until="networkidle")
    page.locator("#levers svg").wait_for()
    return page


def test_lever_values_and_order(dashboard_server, capture_line):
    port = dashboard_server(_files(capture_line))
    # haiku: cost in 4.00, read 8.00, out 10.00, write 10.00 | deepseek: in 1.80, out 1.92 (cache-read rate 0.003)
    want = {
        "context": 0.1 * (4.00 + 8.00 + 10.00 + 1.80),   # input + cache read + cache write
        "output": 0.1 * (10.00 + 1.92),
        "rebuilds": 0.1 * 8.0 * (1.25 - 0.10),
        "hits": 0.1 * 4.0 * (1.00 - 0.10) + 0.1 * 12.0 * (0.15 - 0.003),   # 10% of the uncached input, never more than there is
        "reasoning": 0.0,   # the fixture reports no reasoning tokens
    }
    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--disable-gpu"])
        try:
            page = _open(browser, port)
            got = _saved(page)
            assert [k for k, _ in got] == ["context", "output", "rebuilds", "hits", "reasoning"]
            for k, v in got:
                assert abs(v - want[k]) < 0.005, (k, v, want[k])
            assert [v for _, v in got] == sorted((v for _, v in got), reverse=True)
        finally:
            browser.close()


def test_model_picker_scopes_levers(dashboard_server, capture_line):
    port = dashboard_server(_files(capture_line))
    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--disable-gpu"])
        try:
            page = _open(browser, port)
            page.select_option("#lvModel", index=1)   # top model by cost = haiku
            page.locator("#levers svg").wait_for()
            got = dict(_saved(page))
            assert abs(got["context"] - 2.2) < 0.005 and abs(got["output"] - 1.0) < 0.005
            assert abs(got["hits"] - 0.36) < 0.005 and abs(got["rebuilds"] - 0.92) < 0.005
        finally:
            browser.close()


def test_levers_table_one_row_per_model_aligned(dashboard_server, capture_line):
    port = dashboard_server(_files(capture_line))
    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--disable-gpu"])
        try:
            page = _open(browser, port)
            page.locator("#leversTable tbody tr").first.wait_for()
            rows = page.locator("#leversTable tbody tr").evaluate_all(
                "trs => trs.map(t => [t.dataset.model, Object.fromEntries([...t.querySelectorAll('td[data-lever]')].map(c => [c.dataset.lever, parseFloat(c.dataset.saved)]))])")
            by = dict(rows)
            hk = by["AN-claude-haiku-4-5"]   # same hand values as the single-model chart
            assert abs(hk["context"] - 2.2) < 0.005 and abs(hk["output"] - 1.0) < 0.005 and abs(hk["hits"] - 0.36) < 0.005 and abs(hk["rebuilds"] - 0.92) < 0.005
            ds = by["DE-deepseek-v4-flash"]
            assert abs(ds["context"] - 0.18) < 0.005 and abs(ds["output"] - 0.192) < 0.005 and ds["rebuilds"] == 0
            # percent of the model's own cost: haiku cost 32, deepseek 3.72
            assert abs(float(page.locator('#leversTable tr[data-model="AN-claude-haiku-4-5"] td[data-lever="context"]').get_attribute("data-pct")) - 100 * 2.2 / 32) < 0.05
            assert "%" in page.locator('#leversTable tr[data-model="AN-claude-haiku-4-5"] td[data-lever="context"]').text_content()
            assert "10% of something" in page.locator("#leversTable details.gen-expl").text_content() and page.locator("#leversTable details").count() == 1
            # bars of a column start at the same x
            xs = page.locator('#leversTable td[data-lever="context"] > div > div').evaluate_all("els => els.map(e => Math.round(e.getBoundingClientRect().left))")
            assert len(set(xs)) == 1
        finally:
            browser.close()
