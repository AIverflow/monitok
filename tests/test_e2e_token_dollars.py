"""/money "Tokens to dollars": token share vs cost share (charts/token-dollars.js)."""

from __future__ import annotations

import json
import urllib.request
from datetime import datetime, timedelta, timezone

import pytest

pytest.importorskip("playwright")
from playwright.sync_api import sync_playwright

pytestmark = pytest.mark.e2e


def _stamp(t: datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%S")


def _files(capture_line, unpriced: bool = False) -> dict[str, str]:
    now = datetime.now(timezone.utc) - timedelta(seconds=30)
    lines = []
    for j in range(4):
        lines.append(capture_line(_stamp(now - timedelta(seconds=j)), app="a", provider="anthropic", model="claude-haiku-4-5",
                                  tokens_in=1000, tokens_out=500, cache_read_input_tokens=20000, cache_creation_input_tokens=2000, cost=None))
    for j in range(4):
        lines.append(capture_line(_stamp(now - timedelta(seconds=10 + j)), app="a", provider="deepseek", model="deepseek-v4-flash",
                                  tokens_in=3000, tokens_out=800, cost=None))
    if unpriced:
        for j in range(2):
            lines.append(capture_line(_stamp(now - timedelta(seconds=20 + j)), app="a", provider="nowhere", model="mystery-model-zz",
                                      tokens_in=700, tokens_out=100, cost=None))
    return {now.strftime("%Y-%m-%d") + ".jsonl": "\n".join(lines) + "\n"}


def _models(port: int) -> list[dict]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return json.load(opener.open(f"http://127.0.0.1:{port}/api/mitm-dashboard?period=day"))["periods"]["day"]["models"]


def _pcts(page, cell: str = "all") -> dict[str, float]:
    return page.locator(f'#tokenDollarsGrid [data-cell="{cell}"] [data-node]').evaluate_all("els => Object.fromEntries(els.map(e => [e.dataset.node, parseFloat(e.dataset.pct)]))")


def _expect(models: list[dict]) -> dict[str, float]:
    tok = {"in": 0, "cache_read": 0, "cache_write": 0, "out": 0}
    cost = {"in": 0.0, "cache_read": 0.0, "cache_write": 0.0, "out": 0.0}
    unp = 0
    for m in models:
        if m.get("unpriced_calls") and m["unpriced_calls"] >= m["api_calls"]:
            unp += m["tokens_in"] + m["tokens_out"] + m["tokens_cache_read"] + m.get("tokens_cache_hit", 0) + m["tokens_cache_write"]
            continue
        tok["in"] += m["tokens_in"]; tok["out"] += m["tokens_out"]
        tok["cache_read"] += m["tokens_cache_read"] + m.get("tokens_cache_hit", 0); tok["cache_write"] += m["tokens_cache_write"]
    for m in models:
        for k, f in (("in", "cost_in"), ("cache_read", "cost_cache_read"), ("cache_write", "cost_cache_write"), ("out", "cost_out")):
            cost[k] += m[f]
    tt, ct = sum(tok.values()) + unp, sum(cost.values())
    out = {}
    for k in tok:
        if tok[k] > 0:
            out["left:" + k] = 100 * tok[k] / tt
        if cost[k] > 0:
            out["right:" + k] = 100 * cost[k] / ct
    if unp:
        out["left:unpriced"] = 100 * unp / tt
    return out


def test_shares_match_and_output_widens(dashboard_server, capture_line):
    port = dashboard_server(_files(capture_line))
    want = _expect(_models(port))
    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--disable-gpu"])
        try:
            page = browser.new_page(viewport={"width": 1400, "height": 1000})
            page.goto(f"http://127.0.0.1:{port}/money?period=day", wait_until="networkidle")
            page.locator("#tokenDollarsGrid svg").first.wait_for()
            got = _pcts(page)
            assert set(got) == set(want)
            for k, v in want.items():
                assert abs(got[k] - v) <= 0.05, k
            assert got["right:out"] > got["left:out"]
            assert got["right:cache_read"] < got["left:cache_read"]
        finally:
            browser.close()


def test_model_cell_matches_that_models_numbers(dashboard_server, capture_line):
    port = dashboard_server(_files(capture_line))
    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--disable-gpu"])
        try:
            page = browser.new_page(viewport={"width": 1400, "height": 1400})
            page.goto(f"http://127.0.0.1:{port}/money?period=day", wait_until="networkidle")
            page.locator("#tokenDollarsGrid svg").first.wait_for()
            top = max(_models(port), key=lambda m: m["cost"])
            cell = _pcts(page, top["name"])
            assert cell != _pcts(page)                      # a model cell differs from All
            for k, v in _expect([top]).items():
                assert abs(cell[k] - v) < 0.05, k
        finally:
            browser.close()


def test_unpriced_shows_grey_nodes(dashboard_server, capture_line):
    port = dashboard_server(_files(capture_line, unpriced=True))
    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--disable-gpu"])
        try:
            page = browser.new_page(viewport={"width": 1400, "height": 1000})
            page.goto(f"http://127.0.0.1:{port}/money?period=day", wait_until="networkidle")
            page.locator("#tokenDollarsGrid svg").first.wait_for()
            got = _pcts(page)
            assert got.get("left:unpriced", 0) > 0
        finally:
            browser.close()


def test_grid_3x2_cells(dashboard_server, capture_line):
    port = dashboard_server(_files(capture_line))
    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--disable-gpu"])
        try:
            page = browser.new_page(viewport={"width": 1400, "height": 1800})
            page.goto(f"http://127.0.0.1:{port}/money?period=day", wait_until="networkidle")
            page.locator("#tokenDollarsGrid svg").first.wait_for()
            # per-model card: only the 3:2 chart, no size switch, no All cell, top 8 | 16, 8 columns on one row
            assert page.locator("#tokenDollarsGrid button[data-size]").count() == 0
            cells = page.locator("#tokenDollarsGrid [data-cell]").evaluate_all("els => els.map(e => e.dataset.cell)")
            assert cells[0] == "all" and len(cells) == 3          # All models first, then the 2 models of the fixture
            assert page.locator("#tokenDollars").count() == 0     # the big chart above is gone
            assert [b.text_content() for b in page.locator("#tokenDollarsGrid .topn button").all()] == ["8", "16"]
            assert page.locator('#tokenDollarsGrid .topn button.on').text_content() == "8"
            assert page.locator("#tokenDollarsGrid .td-grid").evaluate("g => getComputedStyle(g).gridTemplateColumns.split(' ').length") == 8
            box = page.locator("#tokenDollarsGrid svg").first.bounding_box()
            assert 1.3 < box["width"] / box["height"] < 1.7, box
            small = page.locator("#tokenDollarsGrid [data-node]").evaluate_all("els => els.filter(e => parseFloat(e.dataset.pct) < 1).map(e => e.dataset.node)")
            shown = page.locator("#tokenDollarsGrid text[data-label]").evaluate_all("els => els.map(e => e.dataset.label)")
            # per cell: a label whose share is under 1% says <1%, never 0.4%
            bad = page.locator("#tokenDollarsGrid [data-cell]").evaluate_all("""cells => cells.flatMap(c => [...c.querySelectorAll('text[data-label]')].filter(t => {
                const n = c.querySelector(`[data-node="${t.dataset.label}"]`); return n && parseFloat(n.dataset.pct) < 1 && t.textContent !== '<1%'; }).map(t => t.dataset.label))""")
            assert shown and small is not None and bad == []
            first = page.locator("#tokenDollarsGrid [data-cell] b").nth(1)
            assert "·" not in first.text_content() and "·" in page.locator("#tokenDollarsGrid [data-cell]").nth(1).get_attribute("title")
            xs = page.locator("#tokenDollarsGrid [data-cell]").evaluate_all("els => els.slice(0, 4).map(e => e.getBoundingClientRect().left)")
            assert min(b - a for a, b in zip(xs, xs[1:])) > 120 + 20          # room between the cells
            page.locator("#tokenDollarsGrid [data-cell] path[data-band]").first.hover()
            assert "tokens" in page.locator("#tip").text_content()
        finally:
            browser.close()
