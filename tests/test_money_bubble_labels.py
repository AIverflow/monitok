"""/money: model names above the biggest bubbles of "Price x volume" and "Health x Value map"."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

playwright = pytest.importorskip("playwright")  # graceful skip if not installed
from playwright.sync_api import sync_playwright

LAUNCH_ARGS = ["--disable-dev-shm-usage", "--disable-gpu"]

# model, provider, cost per call, calls (below 3 calls = low-data bubble in Health x Value)
MODELS = [
    ("deepseek-v4-flash", "deepseek", 0.50, 6), ("deepseek-v4-pro", "deepseek", 0.45, 5), ("deepseek-chat", "deepseek", 0.40, 5),
    ("claude-3-5-haiku", "anthropic", 0.35, 4), ("claude-3-opus", "anthropic", 0.30, 4), ("claude-3-haiku", "anthropic", 0.25, 3),
    ("claude-3-sonnet", "anthropic", 0.20, 3), ("mystery-a", "acme", 0.10, 1), ("mystery-b", "acme", 0.05, 1),
]
LAB_JS = """card => [...card.querySelectorAll('svg text.lab')].map(e => {
  const r = e.getBoundingClientRect(); return { name: e.textContent, m: e.dataset.m, l: r.left, r: r.right, t: r.top, b: r.bottom };
})"""


def _overlap(a, b):
    return a["l"] < b["r"] and a["r"] > b["l"] and a["t"] < b["b"] and a["b"] > b["t"]


@pytest.mark.parametrize("period", ["day", "week", "month"])
def test_bubble_charts_show_model_names(dashboard_server, capture_line, period):
    ts = (datetime.now(timezone.utc) - timedelta(seconds=30)).strftime("%Y-%m-%dT%H:%M:%S")  # clear of the exclusive window end
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d") + ".jsonl"
    lines = []
    for i, (model, provider, cost, calls) in enumerate(MODELS):  # latency and size differ per model: bubbles spread over both charts
        lines += [capture_line(ts, app="hermes", model=model, provider=provider, cost=cost, latency_s=0.5 + 4 * i,
                               tokens_in=1000 * 3 ** i, tokens_out=200) for _ in range(calls)]
    port = dashboard_server({today: "\n".join(lines) + "\n"})
    with sync_playwright() as p:
        browser = p.chromium.launch(args=LAUNCH_ARGS)
        try:
            page = browser.new_page(viewport={"width": 1400, "height": 900})
            errors: list[str] = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.goto(f"http://127.0.0.1:{port}/money?period={period}", wait_until="networkidle")
            pv = page.locator(".card:has(h3:text-is('Price × volume'))")
            hv = page.locator(".card:has(h3:text-is('Health x Value map'))")
            try:
                page.wait_for_selector(".card:has(h3:text-is('Health x Value map')) svg circle", timeout=15000)
            except Exception as exc:
                diagnostic = page.evaluate("""async () => {
                  const d = await (await fetch(`/api/mitm-dashboard?period=${S.period}&offset=${S.offset}`)).json();
                  const p = d.periods[S.period];
                  return { period: S.period, offset: S.offset, selected: { apps: S.apps, providers: S.providers, models: S.models },
                    active: P && { totals: P.totals, modelCount: P.models?.length, models: P.models?.map(m => ({ name: m.name, provider: m.provider, calls: m.api_calls, cost: m.cost })) },
                    universe: UNIVERSE[S.period] && { apps: UNIVERSE[S.period].apps.length, providers: UNIVERSE[S.period].providers.length, models: UNIVERSE[S.period].models.length },
                    meta: d.meta, totals: p.totals,
                    models: p.models.map(m => ({ name: m.name, provider: m.provider, calls: m.api_calls,
                      cost: m.cost, unpriced: m.unpriced_calls, value: m.value, tps: m.tps_median })),
                    cards: [...document.querySelectorAll('#money .card')].map(c => ({ title: c.querySelector('h3')?.textContent,
                      empty: c.querySelector('.empty')?.textContent, circles: c.querySelectorAll('svg circle').length })) };
                }""")
                raise AssertionError(f"Health × Value bubble timeout; pageerrors={errors}; state={diagnostic}") from exc
            for card in (pv, hv):
                labs = card.evaluate(LAB_JS)
                assert 1 <= len(labs) <= 6, labs
                assert all(lab["m"] for lab in labs)
                assert not any(_overlap(a, b) for i, a in enumerate(labs) for b in labs[i + 1:]), labs
            pv.locator("svg circle").first.hover()
            tip = page.locator("#tip").inner_text()
            assert "DeepSeek" in tip and "DE-deepseek-v4-flash" in tip, tip
            # low-data bubbles (under 3 calls) carry no label in Health x Value
            assert not {lab["m"] for lab in hv.evaluate(LAB_JS)} & {"mystery-a", "mystery-b"}
            assert not errors, errors
        finally:
            browser.close()
