"""/scope "Where it goes": app -> provider -> model alluvial (charts/sankey.js)."""

from __future__ import annotations

import json
import re
import urllib.request
from datetime import datetime, timedelta, timezone

import pytest

pytest.importorskip("playwright")
from playwright.sync_api import sync_playwright

pytestmark = pytest.mark.e2e


def _stamp(t: datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%S")


def _files(lines: list[str], when: datetime) -> dict[str, str]:
    return {when.strftime("%Y-%m-%d") + ".jsonl": "\n".join(lines) + "\n"}


def _small(capture_line) -> dict[str, str]:
    """2 apps, 2 providers, 3 models; app `alpha` is on both providers."""
    now = datetime.now(timezone.utc) - timedelta(seconds=30)
    rows = [
        ("alpha", "deepseek", "deepseek-v4-flash", 3.0, 3),
        ("alpha", "openrouter", "vendor/model-x", 2.0, 2),
        ("beta", "deepseek", "deepseek-v4-pro", 1.0, 5),
    ]
    lines = []
    for i, (app, provider, model, cost, n) in enumerate(rows):
        for j in range(n):
            lines.append(capture_line(_stamp(now - timedelta(seconds=i * 7 + j)), app=app, provider=provider, model=model, cost=cost / n))
    return _files(lines, now)


def _wide(capture_line) -> dict[str, str]:
    """7 apps and 10 models on one provider: both caps are passed."""
    now = datetime.now(timezone.utc) - timedelta(seconds=30)
    lines = [
        capture_line(_stamp(now - timedelta(seconds=i)), app=f"app{i % 7}", provider="deepseek", model=f"model-{i}", cost=1.0 + i)
        for i in range(10)
    ]
    return _files(lines, now)


def _rows(port: int, period: str = "day") -> list[dict]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    data = json.load(opener.open(f"http://127.0.0.1:{port}/api/mitm-dashboard?period={period}"))
    s = data["periods"][period]["series"]
    return [dict(zip(s["cols"], r)) for r in s["rows"]]


def _open(browser, port: int, query: str = "period=day"):
    page = browser.new_page(viewport={"width": 1400, "height": 1000})
    page.goto(f"http://127.0.0.1:{port}/scope?{query}", wait_until="networkidle")
    return page


def _nodes(page) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {"app": [], "provider": [], "model": []}
    for key in page.locator("#flow [data-node]").evaluate_all("els => els.map(e => e.dataset.node)"):
        dim, name = key.split(":", 1)
        out[dim].append(name)
    return out


def _label_pct(page, name: str) -> float:
    texts = page.locator("#flow svg text").all_text_contents()
    text = next(t for t in texts if t.startswith(name + " "))
    return float(re.search(r"([\d.]+)%\s*$", text).group(1))


def test_three_columns_and_shares(dashboard_server, capture_line):
    port = dashboard_server(_small(capture_line))
    rows = _rows(port)
    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--disable-gpu"])
        try:
            page = _open(browser, port)
            page.locator("#flow svg").wait_for()
            nodes = _nodes(page)
            assert sorted(nodes["app"]) == ["alpha", "beta"]
            assert sorted(nodes["provider"]) == ["DeepSeek", "OpenRouter"]
            assert len(nodes["model"]) == 3 and "other" not in nodes["model"]
            for measure, field in (("cost", "cost"), ("calls", "api_calls")):
                page.locator(f'#flowSeg button[data-m="{measure}"]').click()
                page.locator("#flow svg").wait_for()
                total = sum(r[field] for r in rows)
                for app in ("alpha", "beta"):
                    want = 100 * sum(r[field] for r in rows if r["app"] == app) / total
                    assert abs(_label_pct(page, app) - want) <= 0.6, (measure, app)
                for prov in ("DeepSeek", "OpenRouter"):
                    want = 100 * sum(r[field] for r in rows if r["provider"] == prov) / total
                    assert abs(_label_pct(page, prov) - want) <= 0.6, (measure, prov)
        finally:
            browser.close()


def test_other_node_once_caps_are_passed(dashboard_server, capture_line):
    port = dashboard_server(_wide(capture_line))
    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--disable-gpu"])
        try:
            page = _open(browser, port)
            page.locator("#flow svg").wait_for()
            nodes = _nodes(page)
            assert nodes["app"].count("other") == 1 and len(nodes["app"]) == 6
            assert nodes["model"].count("other") == 1 and len(nodes["model"]) == 9
            assert "other" not in nodes["provider"]
            # an `other` node is not a button
            assert page.locator('#flow [data-node="model:other"]').get_attribute("tabindex") is None
        finally:
            browser.close()


def test_click_provider_filters(dashboard_server, capture_line):
    port = dashboard_server(_small(capture_line))
    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--disable-gpu"])
        try:
            page = _open(browser, port)
            page.locator("#flow svg").wait_for()
            with page.expect_request(lambda r: "/api/mitm-dashboard" in r.url and "providers=OpenRouter" in r.url):
                page.locator('#flow [data-node="provider:OpenRouter"]').click()
            page.wait_for_function("location.search.includes('providers=OpenRouter')")
            page.wait_for_function("document.querySelectorAll('#flow [data-node^=\"provider:\"]').length === 1")
            assert _nodes(page)["provider"] == ["OpenRouter"]
        finally:
            browser.close()


def test_empty_period_says_no_data(dashboard_server, capture_line):
    old = datetime.now(timezone.utc) - timedelta(days=2)
    port = dashboard_server(_files([capture_line(_stamp(old), cost=1.0)], old))
    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--disable-gpu"])
        try:
            page = _open(browser, port, "period=h1")
            page.locator("#flow .none").wait_for()
            assert page.locator("#flow .none").inner_text() == "no data"
        finally:
            browser.close()
