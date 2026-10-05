"""/scope model colours: one colour per model on a page, pinned colours kept, no recolour on a measure switch."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

playwright = pytest.importorskip("playwright")
from playwright.sync_api import sync_playwright

from monitok import config

LAUNCH_ARGS = ["--disable-dev-shm-usage", "--disable-gpu"]
MODELS = [
    ("anthropic", "claude-opus-5-5"), ("anthropic", "claude-sonnet-5-5"), ("anthropic", "claude-haiku-5-5"),
    ("deepseek", "deepseek-v4-flash"), ("deepseek", "deepseek-v4-pro"), ("openai", "gpt-6.1-sol"),
    ("openai", "gpt-6.1-terra"), ("openrouter", "qwen/alpha-1"), ("openrouter", "qwen/beta-2"),
    ("openrouter", "glm-9"), ("nous", "hermes-7"), ("nous", "hermes-8"), ("zai", "glm-5.3"),
    ("zai", "glm-5.4"), ("openrouter", "kimi-k9"), ("openrouter", "mimo-3"),
    *[("openrouter", f"extra/model-{i}") for i in range(6)],
]


def _lines(capture_line):
    ts = (datetime.now(timezone.utc) - timedelta(seconds=30)).strftime("%Y-%m-%dT%H:%M:%S")
    out = []
    for i, (provider, model) in enumerate(MODELS):
        # Spend order is the reverse of call order, so the two rankings differ.
        for _ in range(len(MODELS) - i):
            out.append(capture_line(ts, app="hermes", model=model, provider=provider, cost=0.001 * (i + 1)))
    return out


def _legend(page):
    return page.evaluate("""() => [...document.querySelectorAll('#legend span[data-m]')]
      .map(s => [s.dataset.m, getComputedStyle(s).getPropertyValue('--c').trim().toLowerCase()])""")


@pytest.mark.parametrize("top", [10, 20])
def test_legend_colours_are_all_different(dashboard_server, capture_line, top):
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d") + ".jsonl"
    port = dashboard_server({today: "\n".join(_lines(capture_line)) + "\n"})
    with sync_playwright() as p:
        browser = p.chromium.launch(args=LAUNCH_ARGS)
        try:
            page = browser.new_page(viewport={"width": 1400, "height": 900})
            errors: list[str] = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.add_init_script(f"localStorage.setItem('v4.topN', JSON.stringify({{'scope:timeline': {top}}}))")
            page.goto(f"http://127.0.0.1:{port}/scope?period=h1", wait_until="networkidle")
            page.wait_for_function("() => P && P.models.length >= 22", timeout=15000)
            assert errors == [], errors
            legend = _legend(page)
            assert len(legend) == top, legend
            colours = [c for _, c in legend]
            assert len(set(colours)) == len(colours), legend
            assert len({c for c in colours}) == top
            if top == 20:
                assert len(config.COLOR_PALETTE) == 20
            # a pinned model keeps its pinned colour
            pinned = page.evaluate('() => colorOf(P.models.find(m => m.name.endsWith("claude-opus-5-5")).name)')
            assert pinned.lower() == config.MODEL_COLORS["AN-claude-opus-5-5"].lower()
            opus = [c for n, c in legend if n.endswith("claude-opus-5-5")]
            assert opus == [pinned.lower()]
        finally:
            browser.close()


def test_measure_switch_keeps_colours(dashboard_server, capture_line):
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d") + ".jsonl"
    port = dashboard_server({today: "\n".join(_lines(capture_line)) + "\n"})
    with sync_playwright() as p:
        browser = p.chromium.launch(args=LAUNCH_ARGS)
        try:
            page = browser.new_page(viewport={"width": 1400, "height": 900})
            page.goto(f"http://127.0.0.1:{port}/scope?period=h1", wait_until="networkidle")
            page.wait_for_function("() => P && P.models.length >= 22", timeout=15000)
            read = "() => Object.fromEntries(P.models.map(m => [m.name, colorOf(m.name)]))"
            first = page.evaluate("() => { S.measure = 'calls'; renderPage(); }") or page.evaluate(read)
            second = page.evaluate("() => { S.measure = 'cost'; renderPage(); }") or page.evaluate(read)
            assert first == second
            assert len(set(first.values())) == len(first)
        finally:
            browser.close()
