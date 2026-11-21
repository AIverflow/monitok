"""/money "What moved the bill": LMDI waterfall between the previous and this day (charts/bill-waterfall.js).

Anthropic models only: their list prices do not depend on the hour, so yesterday and today use the same rates."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

pytest.importorskip("playwright")
from playwright.sync_api import sync_playwright

pytestmark = pytest.mark.e2e

X = dict(provider="anthropic", model="claude-haiku-4-5")
Y = dict(provider="anthropic", model="claude-3-haiku")
BASE = dict(tokens_in=1_000_000, tokens_out=100_000, cache_read_input_tokens=4_000_000)


def _stamp(t: datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%S")


def _files(capture_line, yesterday: list[tuple[dict, int, dict]], today: list[tuple[dict, int, dict]]) -> dict[str, str]:
    """Each entry = (model dict, calls, token overrides)."""
    now = datetime.now(timezone.utc) - timedelta(seconds=30)
    by_day: dict[str, list[str]] = {}
    for when, entries in ((now - timedelta(days=1), yesterday), (now, today)):
        for k, (model, calls, extra) in enumerate(entries):
            for j in range(calls):
                kw = {**BASE, "cost": None, **model, **extra}
                by_day.setdefault(when.strftime("%Y-%m-%d"), []).append(capture_line(_stamp(when - timedelta(seconds=10 * k + j)), **kw))
    return {day + ".jsonl": "\n".join(lines) + "\n" for day, lines in by_day.items()}


def _steps(browser, port) -> dict[str, float]:
    page = browser.new_page(viewport={"width": 1400, "height": 1400})
    page.goto(f"http://127.0.0.1:{port}/money?period=day", wait_until="networkidle")
    page.locator("#billWaterfall svg").wait_for(timeout=10000)
    return page.locator("#billWaterfall [data-step]").evaluate_all("els => Object.fromEntries(els.map(e => [e.dataset.step, parseFloat(e.dataset.value)]))")


def _run(dashboard_server, capture_line, yesterday, today) -> dict[str, float]:
    port = dashboard_server(_files(capture_line, yesterday, today))
    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--disable-gpu"])
        try:
            return _steps(browser, port)
        finally:
            browser.close()


def _adds_up(s: dict[str, float]) -> None:
    moved = s["calls"] + s["size"] + s["mix"] + s["list"] + s["newgone"]
    assert abs(moved - (s["curr"] - s["prev"])) < 0.005, (moved, s)


def test_pure_calls_change_goes_to_calls(dashboard_server, capture_line):
    s = _run(dashboard_server, capture_line, [(X, 4, {})], [(X, 6, {})])
    _adds_up(s)
    assert abs(s["calls"] - (s["curr"] - s["prev"])) < 0.005 and s["calls"] > 1
    assert all(abs(s[k]) < 0.005 for k in ("size", "mix", "list", "newgone")), s


def test_rate_change_goes_to_list_prices(dashboard_server, capture_line):
    # same tokens, the reported cost per call doubles: only the price moved
    s = _run(dashboard_server, capture_line, [(X, 4, {"cost": 1.0})], [(X, 4, {"cost": 2.0})])
    _adds_up(s)
    assert abs(s["list"] - (s["curr"] - s["prev"])) < 0.005 and s["list"] > 1
    assert all(abs(s[k]) < 0.005 for k in ("calls", "size", "mix", "newgone")), s


def test_new_model_goes_to_new_gone(dashboard_server, capture_line):
    s = _run(dashboard_server, capture_line, [(X, 4, {})], [(X, 4, {}), (Y, 3, {})])
    _adds_up(s)
    assert abs(s["newgone"] - (s["curr"] - s["prev"])) < 0.005 and s["newgone"] > 0
    assert all(abs(s[k]) < 0.005 for k in ("calls", "size", "mix", "list")), s


def test_mixed_change_adds_up_and_has_every_effect(dashboard_server, capture_line):
    # more calls, bigger calls with a different token mix, plus a gone model
    s = _run(dashboard_server, capture_line, [(X, 4, {}), (Y, 2, {})],
             [(X, 5, {"tokens_in": 2_000_000, "cache_read_input_tokens": 1_000_000, "cache_creation_input_tokens": 500_000})])
    _adds_up(s)
    assert s["calls"] > 0 and s["newgone"] < 0 and s["size"] != 0 and s["mix"] != 0


def test_no_comparison_without_previous_cost(dashboard_server, capture_line):
    port = dashboard_server(_files(capture_line, [], [(X, 3, {})]))
    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--disable-gpu"])
        try:
            page = browser.new_page(viewport={"width": 1400, "height": 1400})
            page.goto(f"http://127.0.0.1:{port}/money?period=day", wait_until="networkidle")
            page.locator("#billWaterfall .bw-chart .empty:has-text('No comparison')").wait_for(timeout=10000)
            assert page.locator("#billWaterfall [data-step]").count() == 0
        finally:
            browser.close()


def test_bill_table_rows_add_up_to_total(dashboard_server, capture_line):
    port = dashboard_server(_files(capture_line, [(X, 4, {}), (Y, 2, {})],
                                   [(X, 5, {"tokens_in": 2_000_000, "cache_read_input_tokens": 1_000_000, "cache_creation_input_tokens": 500_000})]))
    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--disable-gpu"])
        try:
            page = browser.new_page(viewport={"width": 1400, "height": 1600})
            page.goto(f"http://127.0.0.1:{port}/money?period=day", wait_until="networkidle")
            page.locator("#billTable tbody tr").first.wait_for(timeout=10000)
            rows = page.locator("#billTable tbody tr").evaluate_all(
                "trs => Object.fromEntries(trs.map(t => [t.dataset.row, {newgone: parseFloat(t.dataset.newgone), prev: parseFloat(t.querySelector('[data-prev]').dataset.prev), curr: parseFloat(t.querySelector('[data-curr]').dataset.curr), steps: Object.fromEntries([...t.querySelectorAll('td[data-step]')].map(c => [c.dataset.step, parseFloat(c.dataset.delta)]))}]))")
            tot = rows["total"]
            others = [v for k, v in rows.items() if k != "total"]
            assert len(others) == 2
            for k in ("calls", "size", "mix", "list"):
                assert abs(sum(v["steps"][k] for v in others) - tot["steps"][k]) < 0.005, k
            assert abs(sum(v["newgone"] for v in others) - tot["newgone"]) < 0.005
            for v in rows.values():
                assert abs(sum(v["steps"].values()) + v["newgone"] - (v["curr"] - v["prev"])) < 0.005
            assert page.locator("#billTable th", has_text="New / gone").count() == 0 and page.locator("#billTable details.gen-expl").count() == 1
            assert page.locator('#billTable .topn button.on').text_content() == "6"
            # steps are shown in % of the row's previous cost
            calls = page.locator('#billTable tr[data-row="AN-claude-haiku-4-5"] td[data-step="calls"]')
            assert abs(float(calls.get_attribute("data-pct")) - 100 * float(calls.get_attribute("data-delta")) / rows["AN-claude-haiku-4-5"]["prev"]) < 0.01
            assert "%" in calls.text_content()
            # rises are drawn too: every bar has a real colour (no missing CSS variable)
            fills = page.locator("#billTable td[data-step] div[style*='background:var(']").evaluate_all("els => els.map(e => getComputedStyle(e).backgroundColor)")
            assert fills and all(f not in ("", "rgba(0, 0, 0, 0)") for f in fills), fills
        finally:
            browser.close()
