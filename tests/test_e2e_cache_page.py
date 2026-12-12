"""/cache page: reachable, menu link active, Cache savings and Cache hit per model moved there from /money and /health."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from playwright.sync_api import sync_playwright


def _files(capture_line) -> dict[str, str]:
    now = datetime.now(timezone.utc) - timedelta(seconds=30)
    lines = [capture_line((now - timedelta(seconds=j)).strftime("%Y-%m-%dT%H:%M:%S"), provider="anthropic", model="claude-haiku-4-5",
                          tokens_in=1000, tokens_out=50, cache_read_input_tokens=9000, cost=None) for j in range(4)]
    return {now.strftime("%Y-%m-%d") + ".jsonl": "\n".join(lines) + "\n"}


def test_cache_page_and_moved_cards(dashboard_server, capture_line):
    port = dashboard_server(_files(capture_line))
    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--disable-gpu"])
        try:
            page = browser.new_page(viewport={"width": 1400, "height": 1000})
            errors: list[str] = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            resp = page.goto(f"http://127.0.0.1:{port}/cache?period=day", wait_until="networkidle")
            assert resp.status == 200
            page.locator(".card h3", has_text="Cache hit per model").wait_for()
            assert page.locator("header a.on").inner_text().strip() == "Cache"
            assert page.locator(".sec", has_text="Cache savings").count() == 1
            assert page.locator(".card h3", has_text="Cache discount").is_visible()
            assert page.locator(".card h3", has_text="Cache hit per model").is_visible()
            assert errors == [], errors
            page.goto(f"http://127.0.0.1:{port}/money?period=day", wait_until="networkidle")
            page.locator(".sec", has_text="Where the cost comes from").wait_for()
            assert page.locator(".sec", has_text="Cache savings").count() == 0
            page.goto(f"http://127.0.0.1:{port}/health?period=day", wait_until="networkidle")
            page.locator(".sec", has_text="Latency and context").wait_for()
            assert page.locator("h3", has_text="Cache hit per model").count() == 0
            assert errors == [], errors
        finally:
            browser.close()


def _break_files(capture_line) -> dict[str, str]:
    now = datetime.now(timezone.utc) - timedelta(minutes=5)
    lines = []
    for j in range(30):
        ts = (now - timedelta(seconds=10 * j)).strftime("%Y-%m-%dT%H:%M:%S")
        if j % 3 == 0:   # break: 1k of 6k prompt read from cache, sizes differ
            lines.append(capture_line(ts, provider="anthropic", model="claude-haiku-4-5", tokens_in=5000 + 500 * j, tokens_out=50, cache_read_input_tokens=1000, cost=None))
        else:
            lines.append(capture_line(ts, provider="anthropic", model="claude-haiku-4-5", tokens_in=500, tokens_out=50, cache_read_input_tokens=9500, cost=None))
    return {now.strftime("%Y-%m-%d") + ".jsonl": "\n".join(lines) + "\n"}


def test_cache_breaks_top_chart(dashboard_server, capture_line):
    port = dashboard_server(_break_files(capture_line))
    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--disable-gpu"])
        try:
            page = browser.new_page(viewport={"width": 1400, "height": 1000})
            errors: list[str] = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.goto(f"http://127.0.0.1:{port}/cache?period=day", wait_until="networkidle")
            card = page.locator("#cacheBreaksTop")
            card.wait_for()
            marks = card.locator("[data-mark]")
            card.locator("[data-p='1']").click()
            full = marks.count()
            card.locator("[data-p='0.05']").click()
            small = marks.count()
            assert 0 < small < full, (small, full)
            assert card.locator("[data-hit]").count() == 0
            card.locator("[data-h='100']").click()
            assert card.locator("[data-hit]").count() > 0
            n100 = card.locator("[data-hit]").count()
            card.locator("[data-h='10']").click()
            assert 0 < card.locator("[data-hit]").count() < n100
            card.locator("[data-m='pct']").click()
            assert card.locator("[data-line80]").count() in (0, 1)
            card.locator("[data-m='usd']").click()
            assert errors == [], errors
        finally:
            browser.close()


def test_cache_cold_slots_chart(dashboard_server, capture_line):
    port = dashboard_server(_break_files(capture_line))
    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--disable-gpu"])
        try:
            page = browser.new_page(viewport={"width": 1400, "height": 1000})
            errors: list[str] = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.goto(f"http://127.0.0.1:{port}/cache?period=day", wait_until="networkidle")
            card = page.locator("#cacheColdSlots")
            card.wait_for()
            page.locator("#cacheBreaksTop").wait_for()
            assert card.locator("[data-m='tok']").get_attribute("class") == "on"
            seen = []
            for m in ("tok", "usd", "pct"):
                card.locator(f"[data-m='{m}']").click()
                assert card.locator(f"[data-m='{m}']").get_attribute("class") == "on"
                svg = card.locator("svg")
                if svg.count():
                    seen.append((m, card.locator("[data-bar]").count(), svg.inner_html()))
            assert len(seen) == 3 and seen[0][1] > 0 and seen[2][1] > 0
            assert len({s[2] for s in seen}) >= 2
            ha = page.locator("#cacheBreaksTop").bounding_box()["height"]
            hd = card.bounding_box()["height"]
            assert abs(ha - hd) <= 2, (ha, hd)
            assert errors == [], errors
        finally:
            browser.close()


def test_cache_loss_models_chart(dashboard_server, capture_line):
    files = _break_files(capture_line)
    name, body = next(iter(files.items()))
    now = datetime.now(timezone.utc) - timedelta(minutes=20)
    few = [capture_line((now - timedelta(seconds=10 * j)).strftime("%Y-%m-%dT%H:%M:%S"), provider="anthropic", model="claude-sonnet-4-5",
                        tokens_in=6000, tokens_out=50, cache_read_input_tokens=500, cost=None) for j in range(3)]
    port = dashboard_server({name: body + "\n".join(few) + "\n"})
    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--disable-gpu"])
        try:
            page = browser.new_page(viewport={"width": 1400, "height": 1000})
            errors: list[str] = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.goto(f"http://127.0.0.1:{port}/cache?period=day", wait_until="networkidle")
            card = page.locator("#cacheLossModels")
            card.wait_for()
            assert card.locator("[data-m='tok']").get_attribute("class") == "on"
            assert card.locator("[data-bar]").count() > 0
            assert card.locator("[data-total]").count() == 2
            card.locator("[data-m='usd']").click()
            assert card.locator("[data-bar]").count() > 0
            card.locator("[data-m='pct']").click()
            keys = [e.get_attribute("data-total") for e in card.locator("[data-total]").all()]
            assert len(keys) == 1 and "haiku" in keys[0], keys
            assert errors == [], errors
        finally:
            browser.close()

def test_cache_switches_survive_a_reload(dashboard_server, capture_line):
    port = dashboard_server(_break_files(capture_line))
    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--disable-gpu"])
        try:
            page = browser.new_page(viewport={"width": 1400, "height": 1200})
            page.goto(f"http://127.0.0.1:{port}/cache?period=day", wait_until="networkidle")
            page.locator("#cacheBreaksTop button[data-m='usd']").click()
            page.locator("#cacheBreaksTop button[data-p='1']").click()
            page.locator("#cacheBreaksTop button[data-h='100']").click()
            page.locator("#cacheColdSlots button[data-m='pct']").click()
            page.locator("#cacheColdSlots button[data-u='calls']").click()
            page.locator("#cacheLossModels button[data-m='usd']").click()
            page.reload(wait_until="networkidle")
            on = lambda card, attr: page.locator(f"#{card} button[{attr}].on").get_attribute(attr)
            assert (on("cacheBreaksTop", "data-m"), on("cacheBreaksTop", "data-p"), on("cacheBreaksTop", "data-h")) == ("usd", "1", "100")
            assert (on("cacheColdSlots", "data-m"), on("cacheColdSlots", "data-u")) == ("pct", "calls")
            assert on("cacheLossModels", "data-m") == "usd"
        finally:
            browser.close()
