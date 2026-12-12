"""Pytest configuration for Monitok."""
import os
import sys
from pathlib import Path

import pytest

# Ensure the package is importable
sys.path.insert(0, str(Path(__file__).parent.parent))

# Add analytics source as reference
sys.path.insert(0, str(Path(__file__).parent.parent.parent / "analytics" / "src"))

# Tests must never touch the network: autopricing is disabled unless a test
# explicitly re-enables it (MONITOK_AUTOPRICING=1) with a fake cache file.
os.environ.setdefault("MONITOK_CONFIG", str(Path(__file__).parent.parent / "tmp" / "no-such-monitok.env"))  # tests never read the real settings file
os.environ.setdefault("MONITOK_AUTOPRICING", "0")
os.environ.setdefault("MONITOK_TIMEZONE", "Europe/Paris")  # fixtures assume Paris; test_timezone.py covers the other zones
os.environ.setdefault("MONITOK_RESPONSE_CACHE_S", "0")  # the API response cache is off; test_response_cache.py turns it on
os.environ.setdefault("MONITOK_EDITION", "full")  # most tests exercise every page; test_edition.py covers public
os.environ.setdefault("MONITOK_PRICE_OVERRIDES_FILE", str(Path(__file__).parent / "tmp_price_overrides.json"))
os.environ.setdefault("MONITOK_PRICING_LOG_FILE", str(Path(__file__).parent.parent / "tmp" / "test_pricing_refresh_log.jsonl"))
os.environ.setdefault("MONITOK_DB_FILE", str(Path(__file__).parent.parent / "tmp" / "test_monitok.db"))  # per-test file set by _isolated_db
os.environ.setdefault("MONITOK_PRICING_FILE", str(Path(__file__).parent / "tmp_pricing.json"))

# The mockup pages exist in the full tree only; tests that load one skip when it is absent.
DEV_PAGES = (Path(__file__).parent.parent / "monitok" / "web" / "v4" / "v4-to-improve.html").exists()
needs_dev_pages = pytest.mark.skipif(not DEV_PAGES, reason="needs monitok/web/v4/v4-to-improve.html")


def pytest_configure(config):
    config.addinivalue_line("markers", "smoke: quick smoke test")
    config.addinivalue_line("markers", "e2e: end-to-end browser test")


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(config, items):
    """Tag every test whose body drives Playwright ``e2e``.

    The default run (pytest.ini: ``-m "not e2e"``) then stays pure unit/API; run the
    browser suite with ``python3 -m pytest -m e2e``.
    """
    import inspect

    for item in items:
        func = getattr(item, "function", None)
        if func is not None and "sync_playwright" in inspect.getsource(func):
            item.add_marker(pytest.mark.e2e)


@pytest.fixture()
def capture_line():
    """Factory: one monitok_capture.py-shaped JSONL line.

    ``capture_line(ts, app=..., model=..., provider=..., ...) -> str``
    """
    import json as _json

    def _line(
        ts: str,
        app: str = "test",
        model: str = "deepseek-v4-flash",
        provider: str = "deepseek",
        latency_s: float = 0.5,
        tokens_in: int = 10,
        tokens_out: int = 20,
        status: int = 200,
        cost: float = 0.0,
        cached_tokens: int | None = None,
        cache_read_input_tokens: int | None = None,
        cache_creation_input_tokens: int | None = None,
    ) -> str:
        return _json.dumps(
            {
                "ts": ts,
                "host": "api.example.test",
                "provider": provider,
                "app": app,
                "method": "POST",
                "path": "/chat/completions",
                "status": status,
                "latency_s": latency_s,
                "model": model,
                "request_msgs": 1,
                "prompt_preview": "hello",
                "prompt_tokens": tokens_in,
                "completion_tokens": tokens_out,
                "total_tokens": tokens_in + tokens_out,
                "cached_tokens": cached_tokens,
                "cache_read_input_tokens": cache_read_input_tokens,
                "cache_creation_input_tokens": cache_creation_input_tokens,
                "total_cost_usd": cost,
                "input_cost_usd": 0.0,
                "output_cost_usd": 0.0,
                "cost_source": "test",
            }
        )

    return _line


@pytest.fixture()
def load_records():
    """Factory: insert partial parser-shaped records into the per-test tmp DB (``store.insert_records``).

    Missing fields get neutral defaults; ``ts`` is required. Read back through the API or ``store.records_since``.
    """
    from monitok import store

    defaults = {"model": "m", "provider": "test", "source": "mitm", "status": 200, "app": "test", "tokens_in": 0,
                "tokens_out": 0, "tokens_cache_hit": 0, "tokens_reasoning": 0, "reasoning_reported": False,
                "tokens_cache_read": 0, "tokens_cache_write": 0, "key_fp": None, "cost": 0.0,
                "price_label": "estimated", "latency_s": 0.0, "request_msgs": 0, "session_id": ""}
    for part in store.COST_PARTS:
        defaults.setdefault(part, None)

    def _load(records: list[dict]) -> None:
        store.insert_records([{**defaults, **r} for r in records])

    return _load


@pytest.fixture()
def dashboard_server(tmp_path, monkeypatch):
    """Factory: serve the real dashboard module in-process on an ephemeral port.

    ``start(files) -> port`` writes capture-log files (name -> content) into a
    temp LOG_DIR, resets the aggregator store and serves. Browser tests point
    Playwright at the returned port; the process is shut down at teardown.
    """
    import threading

    from monitok import server

    started: list = []

    def _start(files: dict[str, str]) -> int:
        log_dir = tmp_path / "logs"
        log_dir.mkdir(exist_ok=True)
        for name, content in files.items():
            (log_dir / name).write_text(content)
        monkeypatch.setattr(server, "LOG_DIR", str(log_dir))
        httpd = server.create_server(host="127.0.0.1", port=0)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        started.append(httpd)
        return httpd.server_address[1]

    yield _start

    for httpd in started:
        httpd.shutdown()
        httpd.server_close()
    # The seeded server ingests into the module-level store: clear it so tests
    # that drive Aggregator() directly still start from an empty store.


@pytest.fixture(autouse=True)
def _isolated_db(tmp_path, monkeypatch):
    """Each test gets its own SQLite file; no connection leaks across tests."""
    from monitok import aggregator, db, server
    db.close()
    server._wide_memo.clear()
    server._breakdown_memo[:] = [None, {}]
    aggregator._rate_memo[:] = [None, {}]
    monkeypatch.setattr(db, "DB_FILE", str(tmp_path / "monitok.db"))
    yield
    db.close()
