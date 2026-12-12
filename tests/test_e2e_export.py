"""Table export (CSV | JSON) on the v4 pages: same rows as the table on screen, active filters respected."""

from __future__ import annotations

import csv
import io
import json
from datetime import datetime, timedelta, timezone

import pytest

pytest.importorskip("playwright")
from playwright.sync_api import sync_playwright

from tests.conftest import DEV_PAGES

LAUNCH_ARGS = ["--disable-dev-shm-usage", "--disable-gpu"]


def _seed(capture_line) -> dict[str, str]:
    now = datetime.now(timezone.utc) - timedelta(seconds=30)
    stamp = lambda m: (now - timedelta(minutes=m)).strftime("%Y-%m-%dT%H:%M:%S")
    lines = []
    for app in ("alpha", "beta", "gamma"):
        for m in (5, 10, 40):
            lines.append(capture_line(stamp(m), app=app, provider="deepseek", status=200, tokens_in=1000 + m, tokens_out=50))
    lines.append(capture_line(stamp(20), app="alpha", provider="deepseek", status=503))
    return {now.strftime("%Y-%m-%d") + ".jsonl": "\n".join(lines) + "\n"}


def _open(browser, port, path, wait="#timeline path"):
    page = browser.new_page(viewport={"width": 1400, "height": 800})
    page.goto(f"http://127.0.0.1:{port}{path}", wait_until="networkidle")
    page.wait_for_selector(wait, state="attached", timeout=15000)
    return page


def _download(page, locator, fmt):
    with page.expect_download() as info:
        locator.locator(f'.xp a[data-fmt="{fmt}"]').click()
    dl = info.value
    with open(dl.path(), encoding="utf-8-sig", newline="") as fh:
        text = fh.read()
    return dl.suggested_filename, text


def _csv_rows(text):
    return list(csv.reader(io.StringIO(text)))


def test_scorecard_export_matches_filtered_table(dashboard_server, capture_line):
    port = dashboard_server(_seed(capture_line))
    with sync_playwright() as p:
        browser = p.chromium.launch(args=LAUNCH_ARGS)
        try:
            page = _open(browser, port, "/scope?period=day&apps=alpha,beta")
            page.wait_for_selector("#mx table.amt tbody tr", timeout=15000)
            for view, dims in (("model", "app,provider,model"), ("app", "app")):
                page.goto(f"http://127.0.0.1:{port}/scope?period=day&apps=alpha,beta&scopeBy={dims}", wait_until="networkidle")
                page.wait_for_selector("#mx table.amt tbody tr")
                shown = page.locator("#mx table.amt tbody tr").count()
                name, text = _download(page, page.locator("#mx .xp-bar"), "csv")
                rows = _csv_rows(text)
                assert len(rows) - 1 == shown and shown == 2
                assert {r[0] for r in rows[1:]} == {"alpha", "beta"}
                assert name.startswith("scope-scorecard-by-" + dims.replace(",", "-") + "-day-")
                assert name.endswith(".csv")
                jname, jtext = _download(page, page.locator("#mx .xp-bar"), "json")
                data = json.loads(jtext)
                assert len(data) == shown and jname.endswith(".json")
                assert isinstance(data[0]["calls"], int) and isinstance(data[0]["cost_usd"], (int, float))
        finally:
            browser.close()


def test_tokens_and_watch_exports_match_tables(dashboard_server, capture_line):
    port = dashboard_server(_seed(capture_line))
    with sync_playwright() as p:
        browser = p.chromium.launch(args=LAUNCH_ARGS)
        try:
            if DEV_PAGES:  # token and cost tables by model: /to-improve, full tree only
                page = _open(browser, port, "/to-improve?period=day&apps=alpha", wait="#tokenModels svg")
                page.evaluate("document.querySelector('.token-model-details').open = true")
                tok = page.locator(".token-count-table caption")
                n = page.locator(".token-count-table tbody tr").count()
                _, text = _download(page, tok, "csv")
                rows = _csv_rows(text)
                assert len(rows) - 1 == n >= 1
                assert rows[0][1] == "Input (uncached) (tokens)"
                cost = page.locator(".cost-model-table caption")
                _, text = _download(page, cost, "csv")
                assert len(_csv_rows(text)) - 1 == page.locator(".cost-model-table tbody tr").count()
            page = page if DEV_PAGES else browser.new_page(viewport={"width": 1400, "height": 800})
            page.goto(f"http://127.0.0.1:{port}/scope?period=day&apps=alpha", wait_until="networkidle")
            page.wait_for_selector("#watchErrors tbody tr", state="attached", timeout=15000)
            watch = page.locator("#watchErrors .xp-bar")
            wn = page.locator("#watchErrors tbody tr").count()
            _, text = _download(page, watch, "csv")
            assert len(_csv_rows(text)) - 1 == wn == 1
            wname, wtext = _download(page, watch, "json")
            assert wname.startswith("scope-watch-list-day-")
            assert json.loads(wtext)[0]["http_status"] == 503
        finally:
            browser.close()


def test_pricing_export_follows_page_filters(dashboard_server, capture_line):
    port = dashboard_server(_seed(capture_line))
    with sync_playwright() as p:
        browser = p.chromium.launch(args=LAUNCH_ARGS)
        try:
            page = _open(browser, port, "/pricing?period=day", wait="#tbl tbody tr")
            page.fill("#fq", "no-such-model")
            assert page.locator("#tbl tbody tr").count() == 0
            _, text = _download(page, page.locator("#xport"), "csv")
            assert len(_csv_rows(text)) == 1
            page.fill("#fq", "deepseek")
            n = page.locator("#tbl tbody tr").count()
            assert n >= 1
            name, text = _download(page, page.locator("#xport"), "csv")
            rows = _csv_rows(text)
            assert len(rows) - 1 == n and name.startswith("pricing-prices-day-")
            assert "In (USD per 1M tokens)" in rows[0] and "act" not in rows[0]
            _, jtext = _download(page, page.locator("#xport"), "json")
            assert len(json.loads(jtext)) == n
        finally:
            browser.close()
