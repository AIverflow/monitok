"""MONITOK_DATE_FORMAT: config validation, injection in the served app.js (fast), and the format on /scope (e2e)."""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
MONTHS = re.compile(r"\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\b")


def _env(**env: str) -> dict:
    """Clean environment: no format and no locale variable unless given."""
    e = {k: v for k, v in os.environ.items() if k not in ("MONITOK_DATE_FORMAT", "LC_ALL", "LC_TIME", "LANG")}
    e.update(env, PYTHONPATH=str(ROOT))
    return e


def _config_value(**env: str) -> str:
    out = subprocess.run([sys.executable, "-c", "from monitok import config; print(config.DATE_FORMAT)"],
                         env=_env(**env), cwd=ROOT, capture_output=True, text=True, check=True)
    return out.stdout.strip()


@pytest.mark.parametrize("env,want", [
    ({"LANG": "en_US.UTF-8"}, "us"), ({"LANG": "en_PH.UTF-8"}, "us"), ({"LANG": "es_US.UTF-8"}, "us"),
    ({"LANG": "fr_FR.UTF-8"}, "eu"), ({"LANG": "de_DE"}, "eu"), ({"LANG": "en_GB.UTF-8"}, "eu"),
    ({"LANG": "C"}, "iso"), ({"LANG": "C.UTF-8"}, "iso"), ({"LANG": "POSIX"}, "iso"), ({}, "iso"),
    ({"LANG": "fr_FR.UTF-8", "LC_TIME": "en_US.UTF-8"}, "us"),      # LC_TIME wins over LANG
    ({"LANG": "en_US.UTF-8", "LC_TIME": "fr_FR.UTF-8"}, "eu"),
    ({"LANG": "en_US.UTF-8", "LC_TIME": "fr_FR.UTF-8", "LC_ALL": "C"}, "iso"),   # LC_ALL wins over both
])
def test_default_follows_the_machine_locale(env, want):
    assert _config_value(**env) == want


@pytest.mark.parametrize("raw,lang,want", [("us", "fr_FR.UTF-8", "us"), ("ISO", "en_US.UTF-8", "iso"), (" eu ", "en_US.UTF-8", "eu")])
def test_explicit_value_wins_over_the_locale(raw, lang, want):
    assert _config_value(MONITOK_DATE_FORMAT=raw, LANG=lang) == want


@pytest.mark.parametrize("lang,want", [("en_US.UTF-8", "us"), ("fr_FR.UTF-8", "eu"), ("C", "iso")])
def test_unknown_value_falls_back_to_the_locale_guess(lang, want):
    assert _config_value(MONITOK_DATE_FORMAT="fr", LANG=lang) == want


def test_unknown_value_warns():
    out = subprocess.run([sys.executable, "-c", "from monitok import config"], env=_env(MONITOK_DATE_FORMAT="fr", LANG="en_US.UTF-8"), cwd=ROOT, capture_output=True, text=True)
    assert "MONITOK_DATE_FORMAT" in out.stderr and "using us" in out.stderr


@pytest.mark.parametrize("fmt", ["eu", "us", "iso"])
def test_value_injected_in_served_app_js(tmp_path, monkeypatch, fmt):
    from monitok import aggregator, config, server

    monkeypatch.setattr(config, "DATE_FORMAT", fmt)
    monkeypatch.setattr(server, "LOG_DIR", str(tmp_path))
    aggregator._records.clear()
    server.DashboardHandler.cursors = {}
    httpd = server.create_server("127.0.0.1", 0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        body = urllib.request.urlopen(f"http://127.0.0.1:{httpd.server_address[1]}/v4/app.js", timeout=10).read().decode()
    finally:
        httpd.shutdown()
        httpd.server_close()
        aggregator._records.clear()
    assert f"const DASHBOARD_DATE_FORMAT = {json.dumps(fmt)};" in body
    assert "__DASHBOARD_COLORS__" not in body


# ---------------------------------------------------------------- e2e

def _boot(tmp_path: Path, fmt: str | None, capture_line):
    logs = tmp_path / "logs"
    logs.mkdir()
    now = datetime.now(timezone.utc)
    lines = [capture_line((now - timedelta(days=d, minutes=m)).strftime("%Y-%m-%dT%H:%M:%S"), app="alpha") for d in (0, 1, 2) for m in (5, 40)]
    for day in {json.loads(s)["ts"][:10] for s in lines}:
        (logs / f"{day}.jsonl").write_text("\n".join(s for s in lines if json.loads(s)["ts"].startswith(day)) + "\n")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = {k: v for k, v in os.environ.items() if k not in ("MONITOK_DATE_FORMAT", "LC_ALL", "LC_TIME")}
    env.update(LANG="fr_FR.UTF-8", MONITOK_PORT=str(port), MONITOK_LOG_DIR=str(logs), MONITOK_AUTOPRICING="0", MONITOK_TIMEZONE="UTC", PYTHONPATH=str(ROOT))
    if fmt:
        env["MONITOK_DATE_FORMAT"] = fmt
    log = open(tmp_path / "server.log", "w")
    proc = subprocess.Popen([sys.executable, "-m", "monitok", "serve"], cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT)
    for _ in range(120):
        if proc.poll() is not None:
            pytest.fail("server exited: " + (tmp_path / "server.log").read_text()[-1500:])
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/api/prices", timeout=2).read(10)
            return proc, port
        except OSError:
            time.sleep(0.5)
    proc.kill()
    pytest.fail("server did not answer")


@pytest.mark.e2e
@pytest.mark.parametrize("fmt", [None, "us"])
def test_scope_shows_selected_format(tmp_path, capture_line, fmt):
    pytest.importorskip("playwright")
    from playwright.sync_api import sync_playwright

    us = fmt == "us"
    proc, port = _boot(tmp_path, fmt, capture_line)
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(args=["--disable-gpu"])
            try:
                page = browser.new_page(viewport={"width": 1400, "height": 900})
                page.goto(f"http://127.0.0.1:{port}/scope?period=month", wait_until="networkidle")
                page.wait_for_function("document.querySelector('#upd') && /updated/.test(document.querySelector('#upd').textContent)")
                upd = page.inner_text("#upd")
                axis = page.evaluate("[...document.querySelectorAll('svg text')].map(t => t.textContent.trim())")
                fixed = page.evaluate("[fmtDate(new Date('2026-06-12T14:34:00Z'), {time:true, year:true}), fmtDate(new Date('2026-06-12T14:34:00Z'), {year:false}), fmtDate(new Date('2025-06-12T16:34:00Z'), {time:true})]")
                year_now = datetime.now(timezone.utc).year
                cur = page.evaluate("fmtDate(new Date(), {time:false})")
            finally:
                browser.close()
    finally:
        proc.terminate()
        proc.wait(timeout=10)

    if us:
        assert re.fullmatch(r"updated \d{1,2}:\d{2} (AM|PM)( · last call .+)?", upd), upd
        assert any(re.fullmatch(r"\d{2}/\d{2} \d{1,2}:\d{2} (AM|PM)", a) for a in axis), axis
        assert fixed == ["06/12/2026 2:34 PM", "06/12", "06/12/2025 4:34 PM"]
        assert cur.endswith(f"/{year_now}")
    else:
        assert re.fullmatch(r"updated \d{2}:\d{2}( · last call .+)?", upd), upd
        assert any(re.fullmatch(r"\d{2}/\d{2} \d{2}:\d{2}", a) for a in axis), axis
        assert fixed == ["12/06/2026 14:34", "12/06", "12/06/2025 16:34"]
        assert re.fullmatch(r"\d{2}/\d{2}", cur), cur   # current year is dropped
        assert not MONTHS.search(upd + " " + " ".join(axis)), "month name in eu"
