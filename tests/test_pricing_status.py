"""Price-update log: success / failure / no-attempt, resolved errors, cache kept on failure, log survives restart. No network."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from monitok import autopricing as ap


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(ap, "CACHE_FILE", str(tmp_path / "cache.json"))
    monkeypatch.setattr(ap, "CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(ap, "LOG_FILE", str(tmp_path / "log.jsonl"))
    monkeypatch.setattr(ap, "ENABLED", True)
    monkeypatch.setattr(ap, "PRICING_SOURCE", "direct")
    monkeypatch.setattr(ap, "_cache_memo", None, raising=False)
    monkeypatch.setattr(ap, "_lookup", None)
    return tmp_path


def _price():
    return {"input": 1.0, "output": 2.0, "cache_read": 0.1}


def _fetchers(monkeypatch, or_=None, nous=None, oc=None):
    def mk(val):
        def f():
            if isinstance(val, Exception):
                raise val
            return val
        return f
    monkeypatch.setattr(ap, "_fetch_openrouter_pricing", mk(or_ if or_ is not None else {"a/m": _price()}))
    monkeypatch.setattr(ap, "_fetch_nous_pricing", mk(nous if nous is not None else {"n": _price()}))
    monkeypatch.setattr(ap, "_fetch_opencode_pricing", mk(oc if oc is not None else {"o": _price()}))
    monkeypatch.setattr(ap, "_fetch_anthropic_pricing", mk({"an": _price()}))
    monkeypatch.setattr(ap, "_fetch_openai_pricing", mk({"oa": _price()}))


def _lines(env):
    return [json.loads(x) for x in (env / "log.jsonl").read_text().splitlines()]


def test_no_attempt_yet(env):
    st = ap.pricing_status()
    assert st["errors_recent"] == 0 and st["enabled"] is True
    assert all(not s["attempted"] and s["last_try"] is None for s in st["sources"].values())


def test_success_logged(env, monkeypatch):
    _fetchers(monkeypatch)
    ap.refresh_pricing()
    rows = _lines(env)
    assert [r["source"] for r in rows] == ["openrouter", "nous", "opencode", "anthropic", "openai"]
    assert all(r["ok"] and r["error"] is None and r["models"] == 1 for r in rows)
    st = ap.pricing_status()
    assert st["errors_recent"] == 0
    assert st["sources"]["nous"]["attempted"] and st["sources"]["nous"]["last_ok"]


def test_failure_logged_and_cache_survives(env, monkeypatch):
    _fetchers(monkeypatch)
    ap.refresh_pricing()
    before = json.loads((env / "cache.json").read_text())["models"]
    _fetchers(monkeypatch, nous=RuntimeError("boom portal"))
    ap.refresh_pricing()
    after = json.loads((env / "cache.json").read_text())["models"]
    assert "nous/n" in after and after["nous/n"] == before["nous/n"]
    st = ap.pricing_status()
    assert st["errors_recent"] == 1
    n = st["sources"]["nous"]
    assert "boom portal" in n["last_error"] and n["recent_errors"][0]["resolved"] is False
    assert st["sources"]["openrouter"]["recent_errors"] == []
    assert ap.errors_recent() == 1


def test_error_then_success_is_resolved(env, monkeypatch):
    _fetchers(monkeypatch, oc=RuntimeError("down"))
    ap.refresh_pricing()
    assert ap.errors_recent() == 1
    _fetchers(monkeypatch)
    ap.refresh_pricing()
    st = ap.pricing_status()
    assert st["errors_recent"] == 0
    assert st["sources"]["opencode"]["recent_errors"][0]["resolved"] is True  # still listed


def test_old_errors_not_recent_and_log_survives_restart(env):
    old = (datetime.now(timezone.utc) - timedelta(hours=60)).strftime(ap.TS_FORMAT)
    new = (datetime.now(timezone.utc) - timedelta(hours=1)).strftime(ap.TS_FORMAT)
    (env / "log.jsonl").write_text("\n".join(json.dumps(x) for x in [
        {"ts": old, "source": "nous", "ok": False, "models": 0, "error": "old"},
        {"ts": new, "source": "openrouter", "ok": False, "models": 0, "error": "fresh"},
    ]) + "\nnot json\n")
    st = ap.pricing_status()  # fresh read, as after a process restart
    assert st["errors_recent"] == 1
    assert st["sources"]["nous"]["recent_errors"] == []
    assert st["sources"]["openrouter"]["last_error"] == "fresh"


def test_log_is_bounded_and_write_never_raises(env, monkeypatch):
    for i in range(ap.LOG_KEEP + 25):
        ap._log_attempt("nous", True, i)
    assert len(_lines(env)) == ap.LOG_KEEP
    monkeypatch.setattr(ap, "LOG_FILE", str(env / "log.jsonl" / "x" / "y"))  # parent is a file
    ap._log_attempt("nous", False, error="x")  # no exception


def test_note_model_attempt_is_logged(env, monkeypatch):
    _fetchers(monkeypatch, or_=RuntimeError("net"))
    monkeypatch.setattr(ap, "_noted", set())
    assert ap.note_model("vendor/brand-new-model") is True
    assert ap.pricing_status()["sources"]["openrouter"]["last_error"].endswith("net")


def test_disabled_reports_off(env, monkeypatch):
    monkeypatch.setattr(ap, "ENABLED", False)
    assert ap.pricing_status()["enabled"] is False and ap.errors_recent() == 0
