"""Tests for autopricing.py — dated price cache overlay + new-model detection.

The suite runs with MONITOK_AUTOPRICING=0 (conftest) so the network is never
touched; these tests re-enable autopricing with a fake cache file and
monkeypatched urlopen.
"""

import json
import os
import sys
from datetime import datetime, timedelta, timezone

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import monitok.autopricing as ap
from monitok.pricing import cost_for, price_for


@pytest.fixture()
def fake_cache(tmp_path, monkeypatch):
    """Isolated cache file + autopricing enabled, no network."""
    cache_file = tmp_path / "pricing.json"
    monkeypatch.setattr(ap, "CACHE_FILE", str(cache_file))
    monkeypatch.setattr(ap, "CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(ap, "ENABLED", True)
    monkeypatch.setattr(ap, "PRICING_SOURCE", "direct")
    ap._lookup = None
    ap._noted = set()
    return cache_file


def _or_models():
    """Two OpenRouter models with distinct rates; terra carries an override."""
    return {
        "acme/new-model-x": {"input": 0.5, "output": 1.5, "cache_read": 0.0, "context_length": 8000},
        "sao10k/l3-lunaris-8b": {"input": 0.04, "output": 0.05, "cache_read": 0.0, "context_length": 4096},
        "openai/gpt-5.6-terra": {"input": 1.0, "output": 6.0, "cache_read": 0.1, "context_length": 200000,
                                 "overrides": [{"min_prompt_tokens": 272_000,
                                                "input": 2.0, "output": 9.0,
                                                "cache_read": 0.2}]},
    }


def _nous_models():
    return {
        "deepseek/deepseek-v4-flash-0731": {"input": 0.01, "output": 0.02, "cache_read": 0.0},
    }


def _patch_urlopen(monkeypatch, or_models, nous_models, opencode_models=None):
    """Patch the three top-level fetch functions autopricing dispatches to
    (selected by PRICING_SOURCE). Patching at this level keeps tests isolated
    from provider networks and independent of adapter implementation details.
    """
    calls = {"n": 0}

    def fake_or():
        calls["n"] += 1
        return dict(or_models)

    def fake_nous():
        calls["n"] += 1
        return dict(nous_models)

    def fake_opencode():
        calls["n"] += 1
        return dict(opencode_models or {})

    monkeypatch.setattr(ap, "_fetch_openrouter_pricing", fake_or)
    monkeypatch.setattr(ap, "_fetch_nous_pricing", fake_nous)
    monkeypatch.setattr(ap, "_fetch_opencode_pricing", fake_opencode)
    monkeypatch.setattr(ap, "_fetch_anthropic_pricing", lambda: {})
    monkeypatch.setattr(ap, "_fetch_openai_pricing", lambda: {})
    return calls


def test_refresh_pricing_writes_cache_with_both_sources(fake_cache, monkeypatch):
    """refresh_pricing() persists OR + Nous models and sets both timestamps."""
    _patch_urlopen(monkeypatch, _or_models(), _nous_models())

    n = ap.refresh_pricing()

    assert n == 3  # OR model count
    data = json.loads(fake_cache.read_text())
    assert "openrouter_pricing_last_update" in data
    assert "nous_pricing_last_update" in data
    assert "acme/new-model-x" in data["models"]
    assert "nous/deepseek/deepseek-v4-flash-0731" in data["models"]
    assert data["models"]["acme/new-model-x"]["history"][0][1] == {
        "input": 0.5, "output": 1.5, "cache_read": 0.0, "source": "direct"
    }
    # terra's prompt-size override is persisted in the cache
    terra = data["models"]["openai/gpt-5.6-terra"]["history"][0][1]
    assert terra["overrides"][0]["min_prompt_tokens"] == 272_000
    assert terra["overrides"][0]["input"] == 2.0


def test_refresh_pricing_if_stale_no_cache_always_refreshes(fake_cache, monkeypatch):
    """No cache file → stale → refresh runs."""
    calls = _patch_urlopen(monkeypatch, _or_models(), _nous_models())
    assert ap.refresh_pricing_if_stale() is True
    assert calls["n"] == 3
    assert fake_cache.exists()


def test_refresh_pricing_if_stale_fresh_cache_skips(fake_cache, monkeypatch):
    """Fresh cache (<24h) → no network."""
    calls = _patch_urlopen(monkeypatch, _or_models(), _nous_models())
    now = datetime.now(timezone.utc).strftime(ap.TS_FORMAT)
    fake_cache.write_text(json.dumps({
        "openrouter_pricing_last_update": now,
        "nous_pricing_last_update": now,
        "models": {},
    }))
    assert ap.refresh_pricing_if_stale() is False
    assert calls["n"] == 0


def test_refresh_pricing_disabled_is_noop(fake_cache, monkeypatch):
    """MONITOK_AUTOPRICING=0 (module ENABLED=False) → refresh never runs."""
    monkeypatch.setattr(ap, "ENABLED", False)
    assert ap.refresh_pricing_if_stale() is False
    assert not fake_cache.exists()


def test_price_for_uses_dated_history(fake_cache, monkeypatch):
    """A price change at date D prices earlier records at the old rate."""
    _patch_urlopen(monkeypatch, _or_models(), _nous_models())
    ap.refresh_pricing()

    today = datetime.now(timezone.utc)
    earlier = (today - timedelta(days=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    later = (today + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")

    # Before the first dated row: use the earliest fetched price.
    p_early = ap.price_for(earlier, "sao10k/l3-lunaris-8b")
    assert p_early["input"] == 0.04
    # After fetch: same rate — no change recorded (identical values)
    p_now = ap.price_for(later, "sao10k/l3-lunaris-8b")
    assert p_now["input"] == 0.04


def test_price_change_creates_history(fake_cache, monkeypatch):
    """A genuinely different rate at a later date is recorded as a new entry."""
    first = _or_models()
    monkeypatch.setattr(
        ap, "_fetch_openrouter_pricing", lambda: dict(first)
    )
    monkeypatch.setattr(
        ap, "_fetch_nous_pricing", lambda: dict(_nous_models())
    )
    monkeypatch.setattr(ap, "_fetch_opencode_pricing", lambda: {})
    ap.refresh_pricing()

    # Simulate the rate changing on the provider side.
    changed = dict(first)
    changed["acme/new-model-x"] = {"input": 0.9, "output": 2.7, "cache_read": 0.0}
    monkeypatch.setattr(ap, "_fetch_openrouter_pricing", lambda: changed)
    ap.refresh_pricing()

    data = json.loads(fake_cache.read_text())
    hist = data["models"]["acme/new-model-x"]["history"]
    assert len(hist) == 2
    assert hist[0][1]["input"] == 0.5
    assert hist[1][1]["input"] == 0.9

    # Dated lookup: old ts → old price, new ts → new price.
    today = datetime.now(timezone.utc)
    yesterday = (today - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    tomorrow = (today + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert ap.price_for(yesterday, "acme/new-model-x")["input"] == 0.5
    assert ap.price_for(tomorrow, "acme/new-model-x")["input"] == 0.9


def test_note_model_unknown_trigger_throttled_refresh(fake_cache, monkeypatch):
    """Unknown model with '/' triggers one refresh; repeat calls throttle."""
    calls = _patch_urlopen(monkeypatch, _or_models(), _nous_models())

    assert ap.note_model("acme/new-model-x") is True
    assert calls["n"] == 3
    assert ap.note_model("acme/new-model-x") is False  # in _noted set
    assert calls["n"] == 3  # no second fetch


def test_note_model_bare_model_skipped(fake_cache, monkeypatch):
    """Bare model ids (no '/') never trigger a fetch."""
    calls = _patch_urlopen(monkeypatch, _or_models(), _nous_models())
    assert ap.note_model("deepseek-v4-flash") is False
    assert calls["n"] == 0


def test_note_model_disabled_is_noop(fake_cache, monkeypatch):
    monkeypatch.setattr(ap, "ENABLED", False)
    calls = _patch_urlopen(monkeypatch, _or_models(), _nous_models())
    assert ap.note_model("acme/new-model-x") is False
    assert calls["n"] == 0


def test_cost_for_consults_cache_with_ts(fake_cache, monkeypatch):
    """cost_for(ts=...) resolves the new model's rate from the cache."""
    _patch_urlopen(monkeypatch, _or_models(), _nous_models())
    ap.refresh_pricing()

    today = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    # 1M in + 1M out @ 0.5/1.5 per M
    cost = cost_for("acme/new-model-x", "openrouter", 1_000_000, 1_000_000, 0, ts=today)
    assert cost == pytest.approx(2.0, abs=1e-4)

    # Same model WITHOUT ts → static table fallback (unknown → 0.0)
    assert cost_for("acme/new-model-x", "openrouter", 1_000_000, 1_000_000) == 0.0


def test_cost_for_cache_miss_falls_back_to_static(fake_cache, monkeypatch):
    """ts given but model not in cache → static substring table still works."""
    _patch_urlopen(monkeypatch, _or_models(), _nous_models())
    ap.refresh_pricing()
    today = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    # deepseek-v4-flash-0731 is in the static table; cache has the nous/ key
    cost = cost_for("deepseek-v4-flash-0731", "nous", 100, 200, 0, ts=today)
    assert cost == pytest.approx(0.000005, abs=1e-6)


def test_cost_for_override_applied_from_cache(fake_cache, monkeypatch):
    """Prompt-size overrides stored in the cache apply when tokens_in crosses
    the threshold — the terra >=272k doubling must flow through cost_for."""
    _patch_urlopen(monkeypatch, _or_models(), _nous_models())
    ap.refresh_pricing()
    today = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    # tokens_in is the uncached input; the tier reads the whole prompt (in + cache).
    # 300k prompt >= 272k → 2.0/9.0/0.2 override. 250k cached:
    # 50k miss @ 2.0 + 250k cached @ 0.2 = 0.1 + 0.05 = 0.15
    cost = cost_for("openai/gpt-5.6-terra", "openrouter", 50_000, 0, 250_000, ts=today)
    assert cost == pytest.approx(0.15, abs=1e-6)

    # Below threshold: base rate, cache @ 0.1. 90k cached of 100k:
    # 10k @ 1.0 + 90k @ 0.1 = 0.01 + 0.009 = 0.019
    cost_below = cost_for("openai/gpt-5.6-terra", "openrouter", 10_000, 0, 90_000, ts=today)
    assert cost_below == pytest.approx(0.019, abs=1e-6)


def test_cost_for_direct_deepseek_ignores_or_cache(fake_cache, monkeypatch):
    """Provider isolation: a direct deepseek record must NOT resolve through
    the OpenRouter cache entry (which carries cache_read 0.028, not the
    direct 0.0028) — it uses the static table with the direct cache rate.
    An OpenRouter record of the same model resolves through the OR cache."""
    # OR cache holds deepseek with OR's cache rate + a bare-key model.
    or_models = {
        "deepseek/deepseek-v4-flash": {"input": 0.14, "output": 0.28, "cache_read": 0.028},
        "sao10k/l3-lunaris-8b": {"input": 0.04, "output": 0.05, "cache_read": 0.01},
    }
    _patch_urlopen(monkeypatch, or_models, _nous_models())
    ap.refresh_pricing()
    today = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    # Direct provider: DeepSeek's own table wins (cache_read 0.003), NOT the OR 0.028.
    # Fixed off-peak time (Tue 12:00 UTC): 900k*0.003 + 100k*0.15 = 0.0027 + 0.015
    cost = cost_for("deepseek-v4-flash", "deepseek", 100_000, 0, 900_000, ts="2026-10-06T12:00:00Z")
    assert cost == pytest.approx(0.0177, abs=1e-6)

    # OpenRouter provider with a bare-key model: cache entry wins.
    # 900k*0.01 + 100k*0.04 = 0.009 + 0.004 = 0.013
    cost_or = cost_for("sao10k/l3-lunaris-8b", "openrouter", 100_000, 0, 900_000, ts=today)
    assert cost_or == pytest.approx(0.013, abs=1e-6)


def test_price_for_static_seed_still_resolves_without_cache():
    """No cache: static PRICING table is the fallback for price_for()."""
    assert price_for("deepseek-v4-flash") == (0.14, 0.28, 0.0028, 0.14)  # direct cache_read
    assert price_for("tencent/hy3:free") == (0, 0, 0.0, 0)            # free tier
    assert price_for("unknown-model-xyz") is None


def test_context_for_returns_context_length_from_cache(fake_cache, monkeypatch):
    """context_for() resolves context_length for a model in the OpenRouter cache."""
    _patch_urlopen(monkeypatch, _or_models(), _nous_models())
    ap.refresh_pricing()

    # Known model with context_length
    assert ap.context_for("sao10k/l3-lunaris-8b") == 4096
    assert ap.context_for("acme/new-model-x") == 8000
    assert ap.context_for("openai/gpt-5.6-terra") == 200000


def test_context_for_returns_none_for_unknown_model(fake_cache, monkeypatch):
    """context_for() returns None for models not in the cache."""
    _patch_urlopen(monkeypatch, _or_models(), _nous_models())
    ap.refresh_pricing()

    # Unknown model
    assert ap.context_for("totally-unknown-model") is None
    # Model not cached (from Nous Portal only)
    assert ap.context_for("nous/deepseek/deepseek-v4-flash-0731") is None
