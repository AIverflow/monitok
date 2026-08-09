"""Direct Anthropic / OpenAI prices from a frozen models.dev payload. No network."""
import json
import urllib.request
from pathlib import Path

import pytest

from monitok import pricing
from monitok import autopricing as ap
from monitok import pricing_sources as ps

FIX = Path(__file__).parent / "fixtures" / "pricing_sources" / "models_dev_direct.json"
M = 1_000_000


def _payload():
    return json.loads(FIX.read_text())


@pytest.fixture
def cache(tmp_path, monkeypatch):
    monkeypatch.setattr(ap, "CACHE_FILE", str(tmp_path / "mitm_pricing.json"))
    monkeypatch.setattr(ap, "CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(ap, "LOG_FILE", str(tmp_path / "log.jsonl"))
    monkeypatch.setattr(ap, "ENABLED", True)
    monkeypatch.setattr(ap, "PRICING_SOURCE", "direct")
    monkeypatch.setattr(ap, "_lookup", None)
    monkeypatch.setattr(ap, "_cache_memo", None)
    return tmp_path


@pytest.fixture
def refreshed(cache, monkeypatch):
    """One refresh against the frozen payload; OpenRouter / Nous return nothing."""
    urls = []

    def fake_http(url, headers=None):
        urls.append(url)
        return _payload() if url == ps.MODELS_DEV_URL else {"data": []}

    monkeypatch.setattr(ps, "_http_json", fake_http)
    ap.refresh_pricing()
    return urls


def _ts():
    return ap._now().strftime(ap.TS_FORMAT)


def test_parse_models_dev_direct_shapes():
    an = ps._parse_models_dev(_payload(), "anthropic")
    assert an["claude-fable-9"] == {"input": 7.0, "output": 35.0, "cache_read": 0.7, "cache_write": 8.75,
                                    "context_length": 1000000}
    assert an["claude-mystery-1"]["cache_write"] == pytest.approx(2.5)  # missing -> 1.25x input
    assert an["claude-haiku-5-5"]["overrides"] == [
        {"min_prompt_tokens": 100_001, "input": 0.5, "output": 2.5, "cache_read": 0.05, "cache_write": 0.625}]
    oa = ps._parse_models_dev(_payload(), "openai")
    assert "gpt-image-2" not in oa  # no numeric cost
    assert "cache_write" not in oa["gpt-4o"]  # input rate applies at pricing time
    assert oa["gpt-7-sol"]["overrides"][0]["min_prompt_tokens"] == 272_001


def test_other_sources_have_no_direct_data(monkeypatch):
    monkeypatch.setattr(ps, "_run_json", lambda *a: pytest.fail("sibling catalog queried"))
    for src in ("llm-pricing", "models-pricing"):
        assert ps.fetch(src, "anthropic") == {} and ps.fetch(src, "openai") == {}


def test_one_download_for_all_models_dev_providers(cache, monkeypatch, refreshed):
    assert refreshed.count(ps.MODELS_DEV_URL) == 1  # opencode + anthropic + openai share it


def test_failed_models_dev_download_is_attempted_once(cache, monkeypatch):
    calls = []

    def boom(url, headers=None):
        calls.append(url)
        raise OSError("offline")

    monkeypatch.setattr(ps, "_http_json", boom)
    ap.refresh_pricing()
    assert calls.count(ps.MODELS_DEV_URL) == 1  # one timeout, not one per provider
    assert ps._models_dev_memo is None  # no state kept after the refresh


def test_new_models_get_a_price_and_source(refreshed):
    ts = _ts()
    # Absent from the static tables: unpriced before the refresh, priced now.
    assert pricing.price_for("claude-fable-9", "Anthropic") is None
    assert pricing.price_for("gpt-7-sol", "OpenAI") is None
    assert pricing.rate_for("claude-fable-9", "Anthropic", ts) == (7.0, 35.0, 0.7, 8.75)
    assert pricing.rate_for("gpt-7-sol", "OpenAI", ts) == (3.0, 12.0, 0.3, 3.5)
    assert pricing.cost_for("claude-fable-9", "Anthropic", M, M, ts=ts) == pytest.approx(42.0)
    assert pricing.cost_with_status("gpt-7-sol", "OpenAI", 100_000, 0, ts=ts) == (pytest.approx(0.3), True)
    for model, prov in (("claude-fable-9", "Anthropic"), ("gpt-7-sol", "OpenAI")):
        assert pricing.price_source_for(model, prov, ts) == "autopriced"
        assert pricing.adapter_for(model, prov) == "direct"
    assert ap.pricing_status()["sources"]["anthropic"]["last_ok"]
    assert ap.pricing_status()["sources"]["openai"]["last_ok"]


def test_dated_cache_wins_over_static_and_dated_ids_resolve(refreshed):
    ts = _ts()
    assert pricing.price_for("claude-sonnet-5", "Anthropic")[:2] == (1.6, 8.0)  # static seed
    assert pricing.rate_for("claude-sonnet-5", "Anthropic", ts) == (2.0, 10.0, 0.2, 2.5)
    assert pricing.rate_for("claude-sonnet-5-20261101", "Anthropic", ts) == (2.0, 10.0, 0.2, 2.5)
    assert pricing.rate_for("gpt-4o", "OpenAI", ts) == (2.5, 10.0, 1.25, 2.5)  # cache_write = input


def test_missing_cache_write_is_1_25x_for_anthropic(refreshed):
    assert pricing.rate_for("claude-mystery-1", "Anthropic", _ts())[3] == pytest.approx(2.5)


def test_existing_tiers_keep_working(refreshed):
    ts = _ts()
    # feed tier (new model): strictly above 272K
    assert pricing.rate_for("gpt-7-sol", "OpenAI", ts, 272_000)[0] == 3.0
    assert pricing.rate_for("gpt-7-sol", "OpenAI", ts, 272_001) == (6.0, 18.0, 0.6, 7.0)
    # feed without tier: the hand-coded 272K tier is re-attached
    assert pricing.rate_for("gpt-5.6-sol", "OpenAI", ts, 272_000)[:2] == (4.0, 20.0)
    assert pricing.rate_for("gpt-5.6-sol", "OpenAI", ts, 272_001)[:2] == (8.0, 30.0)
    # Haiku 5.5: feed tier above 100K
    assert pricing.rate_for("claude-haiku-5-5", "Anthropic", ts, 100_000)[:2] == (0.1, 0.5)
    assert pricing.rate_for("claude-haiku-5-5", "Anthropic", ts, 100_001) == (0.5, 2.5, 0.05, 0.625)


def test_other_providers_keep_their_own_rates(refreshed, cache):
    ts = _ts()
    # same model id via another provider never reads the direct entries
    assert pricing.rate_for("claude-sonnet-5", "Nous", ts)[:2] == (1.6, 8.0)  # not the direct 2 / 10
    assert pricing.rate_for("claude-fable-9", "OpenRouter", ts) is None
    assert pricing.rate_for("gpt-5.6-terra", "OpenAI", ts)[:2] == (2.0, 12.0)  # direct entry
    # OpenRouter's own "openai/gpt-5.6-terra" key is untouched by the direct one
    ap_models = json.loads((cache / "mitm_pricing.json").read_text())["models"]
    assert "openai:gpt-5.6-terra" in ap_models and "openai/gpt-5.6-terra" not in ap_models
    assert pricing.rate_for("deepseek-chat", "DeepSeek", ts) == tuple(pricing.PRICING["deepseek-chat"])


def test_prefixed_ids_never_reach_openrouter_entries(refreshed):
    ts = _ts()
    # entry_for() retries a "/" key without its first segment: that would land on the
    # OpenRouter / static-seed entry, so a prefixed id on a direct provider keeps the static table.
    assert pricing.rate_for("anthropic/claude-haiku-4-5", "Anthropic", ts) == tuple(pricing.PRICING["claude-haiku-4-5"])
    assert pricing.price_source_for("anthropic/claude-haiku-4-5", "Anthropic", ts) == "fixed"


def test_manual_override_beats_cache(refreshed, monkeypatch):
    ts = _ts()
    monkeypatch.setattr(pricing, "manual_rate", lambda m, p, t=None: (1.0, 2.0, 0.5, 1.0))
    assert pricing.rate_for("claude-fable-9", "Anthropic", ts) == (1.0, 2.0, 0.5, 1.0)


def test_autopricing_off_keeps_static_tables_and_never_fetches(cache, monkeypatch):
    monkeypatch.setattr(ap, "ENABLED", False)
    monkeypatch.setattr(ps, "_http_json", lambda *a, **k: pytest.fail("network call"))
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: pytest.fail("network call"))
    assert ap.refresh_pricing_if_stale() is False
    ts = _ts()
    assert pricing.rate_for("claude-sonnet-5", "Anthropic", ts)[:2] == (1.6, 8.0)
    assert pricing.rate_for("gpt-4o", "OpenAI", ts)[:2] == (2.5, 10.0)
    assert pricing.rate_for("claude-fable-9", "Anthropic", ts) is None
    assert pricing.price_source_for("gpt-4o", "OpenAI", ts) == "fixed"


def test_failed_fetch_keeps_static_fallback(cache, monkeypatch):
    def boom(url, headers=None):
        raise OSError("offline")
    monkeypatch.setattr(ps, "_http_json", boom)
    ap.refresh_pricing()
    assert pricing.rate_for("gpt-4o", "OpenAI", _ts())[:2] == (2.5, 10.0)
    st = ap.pricing_status()["sources"]
    assert st["anthropic"]["recent_errors"] and st["openai"]["recent_errors"]


def test_api_prices_shows_source_for_direct_models(refreshed, cache, dashboard_server, capture_line, monkeypatch):
    monkeypatch.setattr(ap, "refresh_pricing_if_stale", lambda *a, **k: False)
    ts = (ap._now()).strftime("%Y-%m-%dT%H:%M:%S")
    lines = [capture_line(ts, model="claude-fable-9", provider="anthropic", tokens_in=1000, tokens_out=10),
             capture_line(ts, model="gpt-7-sol", provider="openai", tokens_in=1000, tokens_out=10),
             capture_line(ts, model="gpt-4o", provider="openai", tokens_in=1000, tokens_out=10)]
    today = ap._now().strftime("%Y-%m-%d") + ".jsonl"
    port = dashboard_server({today: "\n".join(lines) + "\n"})
    data = json.load(urllib.request.urlopen(f"http://127.0.0.1:{port}/api/prices?period=week"))
    rows = {r["model"]: r for r in data["prices"]}
    assert rows["claude-fable-9"]["source"] == "direct" and rows["claude-fable-9"]["rate_in"] == 7.0
    assert rows["gpt-7-sol"]["source"] == "direct" and rows["gpt-7-sol"]["rate_out"] == 12.0
    assert rows["gpt-4o"]["source"] == "direct"
    assert set(data["pricing_status"]["sources"]) >= {"anthropic", "openai"}
