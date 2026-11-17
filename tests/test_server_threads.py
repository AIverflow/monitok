"""Threaded server: pages never wait for a slow API answer; /api/* stays serial."""
import http.client
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest

from monitok import aggregator, pricing, server


@pytest.fixture
def slow(tmp_path, monkeypatch):
    monkeypatch.setenv("MONITOK_PRICE_OVERRIDES_FILE", str(tmp_path / "ov.json"))
    pricing._ov_cache = None
    logs = tmp_path / "logs"
    logs.mkdir()
    now = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0) - timedelta(minutes=2)
    (logs / f"{now:%Y-%m-%d}.jsonl").write_text(json.dumps({
        "ts": now.isoformat(), "host": "h", "provider": "deepseek", "app": "t", "status": 200,
        "latency_s": 0.5, "model": "deepseek-chat", "request_msgs": 1, "prompt_preview": "x",
        "prompt_tokens": 1000, "completion_tokens": 10}) + "\n")
    monkeypatch.setattr(server, "LOG_DIR", str(logs))
    server.clear_response_cache()
    aggregator._records.clear()
    aggregator._prev_cache.clear()
    server.DashboardHandler.cursors = {}
    server.DashboardHandler._ov_seen = {}
    state = {"active": 0, "max": 0, "delay": 0.0}
    guard = threading.Lock()
    real = server._compute_period

    def patched(*a, **k):
        with guard:
            state["active"] += 1
            state["max"] = max(state["max"], state["active"])
        try:
            time.sleep(state["delay"])
            return real(*a, **k)
        finally:
            with guard:
                state["active"] -= 1

    monkeypatch.setattr(server, "_compute_period", patched)
    httpd = server.create_server("127.0.0.1", 0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    state["port"] = httpd.server_address[1]
    yield state
    httpd.shutdown()
    httpd.server_close()


def _get(port, path):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
    c.request("GET", path)
    r = c.getresponse()
    body = r.read()
    c.close()
    return r.status, body


def test_page_answers_while_api_is_slow(slow):
    slow["delay"] = 1.0
    with ThreadPoolExecutor(1) as ex:
        fut = ex.submit(_get, slow["port"], "/api/mitm-dashboard?period=day")
        time.sleep(0.2)  # the API request is inside the patched compute
        t0 = time.monotonic()
        status, _ = _get(slow["port"], "/")
        assert status == 200
        assert time.monotonic() - t0 < 0.2
        assert fut.result()[0] == 200


def test_parallel_api_requests_all_answer_and_run_serially(slow):
    slow["delay"] = 0.05
    paths = [f"/api/mitm-dashboard?period=day&granularity={g}" for g in
             ("1h", "30m", "15m", "5m", "1h", "30m", "15m", "5m", "1h", "30m")]
    with ThreadPoolExecutor(10) as ex:
        results = list(ex.map(lambda p: _get(slow["port"], p), paths))
    assert [s for s, _ in results] == [200] * 10
    assert slow["max"] == 1


def test_no_duplicated_top_level_models_or_matrix(slow):
    status, body = _get(slow["port"], "/api/mitm-dashboard?period=day")
    assert status == 200
    data = json.loads(body)
    assert "models" not in data and "request_matrix" not in data
    assert data["periods"]["day"]["models"] and "request_matrix" in data["periods"]["day"]


def test_server_class_backlog_and_daemon_threads():
    # The constructor calls listen() with the class attribute, so it must be set on the class.
    assert server._Server.request_queue_size == 64
    assert server._Server.daemon_threads is True
