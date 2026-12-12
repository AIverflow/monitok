"""/cache "Cache curve" + "Saved by cache" (charts/cache-curve.js). Rates: haiku-4-5 1.00 / 0.10 / write 1.25, deepseek-v4-flash 0.15 / 0.003 per 1M."""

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
    for j in range(4):   # haiku: in 4M, read 80M, write 8M
        lines.append(capture_line(_stamp(now - timedelta(seconds=j)), provider="anthropic", model="claude-haiku-4-5", tokens_in=1_000_000,
                                  tokens_out=500_000, cache_read_input_tokens=20_000_000, cache_creation_input_tokens=2_000_000, cost=None))
    for j in range(4):   # deepseek: in 12M, no cache
        lines.append(capture_line(_stamp(now - timedelta(seconds=10 + j)), provider="deepseek", model="deepseek-v4-flash",
                                  tokens_in=3_000_000, tokens_out=800_000, cost=None))
    return {now.strftime("%Y-%m-%d") + ".jsonl": "\n".join(lines) + "\n"}


def test_lines_factors_and_saved(dashboard_server, capture_line):
    port = dashboard_server(_files(capture_line))
    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--disable-gpu"])
        try:
            page = browser.new_page(viewport={"width": 1400, "height": 1000})
            page.goto(f"http://127.0.0.1:{port}/cache?period=day", wait_until="networkidle")
            page.locator("#cacheCurveTop svg").wait_for()
            lines = page.locator("#cacheCurveTop path[data-model]").evaluate_all(
                "els => Object.fromEntries(els.map(e => [e.dataset.model, [parseFloat(e.dataset.y0), parseFloat(e.dataset.y1), e.dataset.factor]]))")
            hk, ds = lines["AN-claude-haiku-4-5"], lines["DE-deepseek-v4-flash"]
            assert hk[:2] == pytest.approx([1.0, 0.1]) and hk[2] == "10"
            assert ds[:2] == pytest.approx([0.15, 0.003]) and ds[2] == "50"
            labels = page.locator("#cacheCurveTop [data-label]").all_text_contents()
            assert any(t.endswith("x10") for t in labels) and any(t.endswith("x50") for t in labels)
            assert page.locator("#ccSaved").count() == 0 and "Saved by cache" not in page.locator("#cacheCurveTop").text_content()   # no total
            # model list on the left of the chart, with the ratio
            rows = page.locator("#cacheCurveTop .cc-list [data-label]")
            assert rows.count() == 2 and page.locator("#cacheCurveTop .cc-list").bounding_box()["x"] < page.locator("#cacheCurveTop svg").bounding_box()["x"]
            # haiku dot sits at 90.9% cache (80 / 92)
            x = float(page.locator('#cacheCurveTop circle[data-dot="AN-claude-haiku-4-5"]').first.get_attribute("data-x"))
            assert abs(x - 100 * 80 / 92) < 0.05
        finally:
            browser.close()


def test_hover_isolates_a_model_and_mini_versions(dashboard_server, capture_line):
    port = dashboard_server(_files(capture_line))
    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--disable-gpu"])
        try:
            page = browser.new_page(viewport={"width": 1400, "height": 1600})
            page.goto(f"http://127.0.0.1:{port}/cache?period=day", wait_until="networkidle")
            page.locator("#cacheCurveTop svg").wait_for()
            page.locator('#cacheCurveTop .cc-list [data-label="AN-claude-haiku-4-5"]').hover()
            ops = page.locator("#cacheCurveTop [data-mm]").evaluate_all("els => els.map(e => [e.dataset.mm, e.style.opacity])")
            assert all((o == "" if m == "AN-claude-haiku-4-5" else o == "0.1") for m, o in ops), ops
            # cell card: 3x4 default (no All cell), grey curve, dots with size / intensity, cache % bar
            assert page.locator('#cacheMini [data-cell="all"]').count() == 0 and page.locator("#cacheMini [data-cell]").count() == 2
            grey = page.locator('#cacheMini path[data-curve]').first.evaluate("e => e.getAttribute('stroke')")
            assert grey == page.locator('#cacheMini path[data-curve]').last.evaluate("e => e.getAttribute('stroke')")
            dots = page.locator("#cacheMini circle[data-dot]").evaluate_all("els => els.map(e => [+e.dataset.tok, +e.dataset.calls, +e.getAttribute('r'), +e.getAttribute('fill-opacity')])")
            assert dots and all(d[2] > 0 and 0.25 <= d[3] <= 1 for d in dots)
            assert "saved" not in page.locator("#cacheMini").text_content() and "cache" not in page.locator('#cacheMini [data-cell] > div').first.text_content()
            bar = page.locator("#cacheMini [data-cell] line[data-cachebar]")
            assert bar.count() == 2
            assert abs(float(page.locator('#cacheMini [data-cell="AN-claude-haiku-4-5"] line[data-cachebar]').get_attribute("data-cachebar")) - 100 * 80 / 92) < 0.05
            # the curve is drawn over the dots
            order = page.locator('#cacheMini [data-cell] svg').first.evaluate("s => [...s.children].map(e => e.tagName + (e.dataset.curve ? ':curve' : ''))")
            assert order.index("path:curve") > max(i for i, t in enumerate(order) if t == "circle")
            # corner notes: input price top left (where the curve starts), cache price and discount bottom left
            hk = page.locator('#cacheMini [data-cell="AN-claude-haiku-4-5"]')
            assert hk.locator('text[data-corner="factor"]').text_content() == "$0.1 x10" and hk.locator('text[data-corner="price"]').text_content() == "$1"
            ds = page.locator('#cacheMini [data-cell="DE-deepseek-v4-flash"]')
            assert ds.locator('text[data-corner="factor"]').text_content() == "$0.003 x50" and ds.locator('text[data-corner="price"]').text_content() == "$0.15"
            # every chart has the same size, whatever the length of the model name
            sizes = page.locator("#cacheMini [data-cell] svg").evaluate_all("els => els.map(e => [Math.round(e.getBoundingClientRect().width), Math.round(e.getBoundingClientRect().height)])")
            assert len(set(map(tuple, sizes))) == 1, sizes
            assert page.locator("#cacheMini h3").text_content().startswith("Cache discount, per model")
            # 4 columns, top 8 | 16
            assert page.locator("#cacheMini .cc-grid").evaluate("g => getComputedStyle(g).gridTemplateColumns.split(' ').length") == 4
            assert [b.text_content() for b in page.locator("#cacheMini .topn button").all()] == ["8", "16"] and page.locator("#cacheMini .topn button.on").text_content() == "8"
            assert page.locator("#cacheMini button[data-layout]").count() == 0
            cm, ct = page.locator("#cacheMini").bounding_box(), page.locator("#cacheCurveTop").bounding_box()
            assert abs(cm["y"] - ct["y"]) < 4 and cm["x"] < ct["x"] and abs(cm["height"] - ct["height"]) < 4   # same row, same height
            # one foldable subtitle per card, one line high; the how-to-read text lives in the cells card's fold
            assert page.locator("#cacheMini details.gen-expl").count() == 1 and page.locator("#cacheCurveTop details.gen-expl").count() == 1
            assert "How to read the cache charts" in page.locator("#cacheMini details").inner_text() or page.locator("#cacheMini details p").count() >= 2
            for sel in ("#cacheMini summary", "#cacheCurveTop summary"):
                assert page.locator(sel).evaluate("s => s.getBoundingClientRect().height") < 24, sel
            assert page.locator("#cacheDocRow").count() == 0
            assert page.locator("#cacheCurve").count() == 0
        finally:
            browser.close()


def test_base_rate_is_the_pair_with_most_tokens_and_top_choices(dashboard_server, capture_line):
    port = dashboard_server(_files(capture_line))
    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--disable-gpu"])
        try:
            page = browser.new_page(viewport={"width": 1400, "height": 1600})
            page.goto(f"http://127.0.0.1:{port}/cache?period=day", wait_until="networkidle")
            page.locator("#cacheCurveTop svg").wait_for()
            assert page.locator("#cacheCurveTop button[data-scale]").count() == 0                       # log only, no scale switch
            assert [b.text_content() for b in page.locator("#cacheCurveTop .topn button").all()] == ["8", "16"]
            base = page.evaluate("""() => { const m = ccBaseRates({ cols: ['ts','model','rate_in','rate_out','rate_cache_read','rate_cache_write','weight'],
              rows: [['a','M',2,10,0.1,2.5,100],['b','M',4,15,0.2,5,30],['c','M',2,10,0.1,2.5,50],['d','M',2.3,10.7,0.115,2.9,60]] }); return m.get('M'); }""")
            assert base == {"in": 2, "read": 0.1}
        finally:
            browser.close()
