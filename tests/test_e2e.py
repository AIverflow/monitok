"""End-to-end user journey test (final gate before handoff).

Full journey, exactly as a user would experience it:

    python -m monitok serve → private server on a free port
                                           (MONITOK_PORT), so a running dashboard
                                           on 8487 is left alone
    browser opens the Scope page         → title, charts, KPI cards
    wait ~65s                            → the 60s auto-refresh tick fires
    check console                        → zero console/page errors
    teardown                             → server stopped

Auto-refresh strategy (documented here): a literal timeline-advance
wait is impractical — h1 buckets are 1-minute and would need a 60s+ sleep, and
the day-period timeline is zero-filled server-side so its bucket COUNT never
grows. So we assert the two proxies this test explicitly allows, together:

  1. the page registered ``setInterval(..., 60000)`` — captured by an init
     script that wraps ``window.setInterval`` and records the delays, AND
  2. the /api/mitm-dashboard request counter increments from >=1 (initial
     fetch) to >=2 (the 60s refresh tick) within ~40s of page load.

Both must hold; either one alone could pass by accident (a dead timer still
fetches once; a stray fetch could fake the counter), together they prove the
auto-refresh loop is live.

Run separately:  python3 -m pytest tests/test_e2e.py -v
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

playwright = pytest.importorskip("playwright")  # graceful skip if not installed
from playwright.sync_api import sync_playwright  # noqa: E402

# Slow: boots the real server (re-parses the whole store). The auto-refresh
# tick is exercised via Playwright's faked clock (fast_forward), not a real
# ~60s sleep. Excluded from the default suite (pytest.ini `-m "not e2e"`); run
# with `-m e2e` (~20s).
pytestmark = pytest.mark.e2e

REPO_ROOT = Path(__file__).resolve().parent.parent
START_TIMEOUT_S = 60  # boot re-parses the whole store (~22s at 238 MB)


def _port_answers(url: str) -> bool:
    """True if *url* already returns an HTTP response (any status)."""
    try:
        with urllib.request.urlopen(url, timeout=2) as resp:  # noqa: S310 — local only
            resp.read(128)
        return True
    except (urllib.error.URLError, OSError):
        return False


def _free_port() -> int:
    """Ask the OS for a free TCP port on loopback."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _wait_ready(proc: subprocess.Popen, url: str, log_path: Path, timeout: int) -> None:
    """Poll the server until it answers, *proc* died, or *timeout* elapsed."""
    start = time.monotonic()
    while time.monotonic() - start < timeout:
        if proc.poll() is not None:
            tail = ""
            try:
                tail = log_path.read_text(errors="replace")[-2000:]
            except OSError:
                pass
            pytest.fail(
                f"server exited early (rc={proc.returncode}).\n"
                f"--- server log tail ---\n{tail}"
            )
        if _port_answers(url):
            return
        time.sleep(0.5)
    pytest.fail(f"dashboard did not answer on {url} within {timeout}s")


def _teardown_server(proc: subprocess.Popen) -> None:
    """Stop the server this test started (never touches start.pid)."""
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


@pytest.fixture(scope="module")
def dashboard_server(tmp_path_factory):
    """Boot a private server on a free port (env MONITOK_PORT) and stop it after.

    It does not go through start.sh: that script owns a fixed port and the
    repo-level start.pid, which belong to a dashboard that may already run.
    """
    port = _free_port()
    url = f"http://127.0.0.1:{port}"
    log_path = REPO_ROOT / "tmp" / f"e2e-server-{port}.log"
    log_path.parent.mkdir(exist_ok=True)
    # Own log folder with a few calls: the journey must not depend on the real store of the machine.
    logs = tmp_path_factory.mktemp("e2e-logs")
    now = datetime.now(timezone.utc)
    lines = [
        {"ts": (now - timedelta(minutes=m)).isoformat(), "host": "api.deepseek.com", "provider": "deepseek",
         "app": "test", "method": "POST", "path": "/chat/completions", "status": 200, "latency_s": 0.5,
         "model": "deepseek-v4-flash", "prompt_tokens": 100 + m, "completion_tokens": 20, "total_tokens": 120 + m}
        for m in (1, 5, 20, 90)
    ]
    (logs / f"{now:%Y-%m-%d}.jsonl").write_text("".join(json.dumps(line) + "\n" for line in lines))
    env = dict(os.environ, MONITOK_PORT=str(port), MONITOK_LOG_DIR=str(logs))
    with open(log_path, "w") as log:
        proc = subprocess.Popen(
            [sys.executable, "-m", "monitok", "serve"],
            cwd=str(REPO_ROOT),
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        try:
            _wait_ready(proc, url, log_path, timeout=START_TIMEOUT_S)
            yield url
        finally:
            _teardown_server(proc)
    log_path.unlink(missing_ok=True)


@pytest.mark.e2e
def test_end_to_end_user_journey(dashboard_server: str) -> None:
    """server up → browser → charts → auto-refresh → clean exit."""
    console_errors: list[str] = []
    page_errors: list[str] = []

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        page = browser.new_page()

        # Fake the clock so the 60s auto-refresh tick can be fired instantly by
        # fast_forward() below instead of sleeping ~65s of real time. Must be
        # installed BEFORE the init script that follows, since init scripts run
        # in insertion order and ours needs to wrap the faked setInterval.
        page.clock.install()

        # Record every setInterval delay BEFORE the page's scripts run, and
        # wrap window.fetch to count dashboard polls. NOTE: Playwright's
        # page.on("request") does NOT deliver the periodic setInterval-driven
        # fetch (verified in diagnostics: request-event list stays at 1 while
        # the fetch wrapper sees 2, 30001ms apart) — so we count via the
        # wrapper, which directly observes the network call.
        page.add_init_script(
            """
            window.__refreshIntervals = [];
            window.__pollCount = 0;
            const __origSetInterval = window.setInterval.bind(window);
            window.setInterval = function (fn, ms) {
                window.__refreshIntervals.push(ms);
                return __origSetInterval(fn, ms);
            };
            const __origFetch = window.fetch.bind(window);
            window.fetch = function (url, opts) {
                if (String(url).indexOf('/api/mitm-dashboard') !== -1) {
                    window.__pollCount += 1;
                }
                return __origFetch(url, opts);
            };
            """
        )
        page.on(
            "console",
            lambda msg: console_errors.append(msg.text)
            if msg.type == "error"
            else None,
        )
        page.on("pageerror", lambda exc: page_errors.append(str(exc)))

        page.goto(dashboard_server + "/", wait_until="networkidle", timeout=20000)

        # 1. Scope page loads with the right identity.
        assert page.title().startswith("Scope"), page.title()

        # 2. Charts render (SVG) and the KPI cards are populated.
        page.wait_for_selector("#kpis .kpi", timeout=15000)
        assert page.locator("#timeline").count() == 1
        assert page.locator("#kpis .kpi").count() >= 4

        # 3. Auto-refresh: a 60000ms interval is registered...
        intervals = page.evaluate("() => window.__refreshIntervals || []")
        assert 60000 in intervals, f"no setInterval(60000) registered; got {intervals}"

        # ...and it actually fires. Instead of sleeping ~65s for the real 60s
        # interval, fast-forward the faked clock past it — the tick's fetch
        # wrapper bump is synchronous, so pollCount reaches 2 right away; the
        # short retry only absorbs scheduling jitter.
        assert page.evaluate("() => window.__pollCount") >= 1, (
            "initial /api/mitm-dashboard fetch missing"
        )
        page.clock.fast_forward(61000)
        deadline = time.monotonic() + 5
        poll_count = 0
        while time.monotonic() < deadline:
            poll_count = page.evaluate("() => window.__pollCount || 0")
            if poll_count >= 2:
                break
            time.sleep(0.2)
        assert poll_count >= 2, (
            "auto-refresh did not fire after fast-forward: expected >=2 "
            f"/api/mitm-dashboard polls, got {poll_count}"
        )

        # 5. Zero console / page errors.
        assert console_errors == [], f"console errors: {console_errors}"
        assert page_errors == [], f"page errors: {page_errors}"

        browser.close()
