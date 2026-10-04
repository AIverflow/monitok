"""Price-source adapters, single-source selection, independence. No network."""
import ast
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import urllib.error

import pytest

from monitok import autopricing as ap
from monitok import pricing, pricing_sources as ps

FIX = Path(__file__).parent / "fixtures" / "pricing_sources"
PKG = Path(__file__).resolve().parent.parent / "monitok"


def _fx(name):
    return json.loads((FIX / name).read_text())


def test_llm_pricing_adapter(monkeypatch):
    calls = []
    monkeypatch.setattr(ps, "_run_json", lambda repo, mod, args: calls.append((mod, args)) or _fx("llm_pricing_openrouter.json"))
    models = ps.fetch("llm-pricing", "openrouter")
    assert calls == [("llm_pricing", ["prices", "current", "--provider", "openrouter"])]
    assert models
    for item in models.values():
        assert item["input"] >= 0 and item["output"] >= 0 and "cache_read" in item
    first = _fx("llm_pricing_openrouter.json")["offerings"][0]
    assert models[first["stable_model_id"]]["input"] == first["rates"]["uncached_input"]
    assert models[first["stable_model_id"]]["context_length"] == first["context_length"]


def test_llm_pricing_opencode_uses_opencode_go_provider(monkeypatch):
    calls = []
    monkeypatch.setattr(ps, "_run_json", lambda repo, mod, args: calls.append(args) or {"offerings": []})
    assert ps.fetch("llm-pricing", "opencode") == {}
    assert calls[0][-1] == "opencode-go"


def test_models_pricing_adapter(monkeypatch):
    calls = []
    monkeypatch.setattr(ps, "_run_json", lambda repo, mod, args: calls.append((mod, args)) or _fx("models_pricing_opencode.json"))
    models = ps.fetch("models-pricing", "opencode")
    assert calls == [("models_pricing", ["prices", "current", "--provider", "opencode"])]
    rows = _fx("models_pricing_opencode.json")["current"]
    haiku = next(r for r in rows if r["model_id"] == "claude-haiku-4-5")
    assert models["claude-haiku-4-5"] == {
        "input": haiku["rates"]["input"], "output": haiku["rates"]["output"],
        "cache_read": haiku["rates"]["cache_read"], "cache_write": haiku["rates"]["cache_write"],
        "context_length": haiku["context"],
    }
    free = next(r for r in rows if r["is_free"])
    assert models[free["model_id"]]["input"] == 0.0  # free offerings stay priced at $0


def test_models_pricing_cache_write_zero_and_missing(monkeypatch):
    monkeypatch.setattr(ps, "_run_json", lambda *args: {"current": [
        {"model_id": "zero-cache-write", "rates": {"input": 2, "output": 3, "cache_write": 0}},
        {"model_id": "missing-cache-write", "rates": {"input": 2, "output": 3}},
    ]})

    models = ps.fetch_models_pricing("opencode")

    assert models["zero-cache-write"]["cache_write"] == 0.0
    assert "cache_write" not in models["missing-cache-write"]


def test_direct_adapter_openrouter_and_opencode(monkeypatch):
    def fake_http(url, headers=None):
        return _fx("openrouter_models.json") if "openrouter" in url else _fx("models_dev_api.json")
    monkeypatch.setattr(ps, "_http_json", fake_http)
    or_models = ps.fetch("direct", "openrouter")
    assert or_models == {"acme/model-a": {"input": pytest.approx(1.0), "output": pytest.approx(4.0),
                                          "cache_read": pytest.approx(0.1), "context_length": 128000}}
    oc = ps.fetch("direct", "opencode")
    dev = _fx("models_dev_api.json")["opencode-go"]["models"]
    for mid, m in dev.items():
        assert oc[mid]["input"] == m["cost"]["input"]
        assert oc[mid]["output"] == m["cost"]["output"]
        assert oc[mid]["context_length"] == m["limit"]["context"]


def test_direct_opencode_request_uses_browser_user_agent(monkeypatch):
    payload = json.dumps(_fx("models_dev_api.json")).encode()
    requests = []

    def fake_urlopen(request, timeout):
        requests.append(request)
        if request.get_header("User-agent") != ps._BROWSER_UA:
            raise urllib.error.HTTPError(request.full_url, 403, "Forbidden", {}, None)
        return io.BytesIO(payload)

    monkeypatch.setattr(ps.urllib.request, "urlopen", fake_urlopen)

    models = ps.fetch_direct("opencode")

    assert len(models) == len(_fx("models_dev_api.json")["opencode-go"]["models"])
    assert len(requests) == 1
    assert requests[0].full_url == ps.MODELS_DEV_URL
    assert requests[0].get_header("User-agent") == ps._BROWSER_UA


def test_models_dev_cache_write_zero_and_missing():
    models = ps._parse_models_dev({"opencode-go": {"models": {
        "zero-cache-write": {"cost": {"input": 2, "output": 3, "cache_write": 0}},
        "missing-cache-write": {"cost": {"input": 2, "output": 3}},
    }}}, "opencode")

    assert models["zero-cache-write"]["cache_write"] == 0.0
    assert "cache_write" not in models["missing-cache-write"]


def test_unknown_source_rejected():
    with pytest.raises(ValueError):
        ps.fetch("nope", "openrouter")


def test_fetch_uses_only_selected_adapter(monkeypatch):
    calls = []
    expected = {"x": {"input": 1.0, "output": 1.0, "cache_read": 0.0}}
    monkeypatch.setitem(ps.ADAPTERS, "direct", lambda provider: calls.append(provider) or expected)
    assert ps.fetch("direct", "openrouter") == expected
    assert calls == ["openrouter"]


def test_default_source_ignores_legacy_fallback_env():
    env = os.environ.copy()
    env.pop("MONITOK_PRICING_SOURCE", None)
    env["MONITOK_AUTOPRICING"] = "0"
    result = subprocess.run(
        [sys.executable, "-c", "from monitok import autopricing; print(autopricing.PRICING_SOURCE)"],
        cwd=PKG.parent, env=env, capture_output=True, text=True, check=True,
    )
    assert result.stdout.strip() == "direct"


@pytest.fixture
def cache(tmp_path, monkeypatch):
    f = tmp_path / "mitm_pricing.json"
    monkeypatch.setattr(ap, "CACHE_FILE", str(f))
    monkeypatch.setattr(ap, "CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(ap, "ENABLED", True)
    monkeypatch.setattr(ap, "_lookup", None)
    return f


def test_source_switch_reaches_adapter_and_cache_records_it(cache, monkeypatch):
    seen = []

    def fake_fetch(source, provider):
        seen.append((source, provider))
        if provider == "openrouter":
            return {"acme/m": {"input": 1.0, "output": 2.0, "cache_read": 0.1, "context_length": 8000}}
        return {}
    monkeypatch.setattr(ps, "fetch", fake_fetch)
    monkeypatch.setattr(ap, "PRICING_SOURCE", "direct")
    ap.refresh_pricing()
    assert seen == [("direct", p) for p in ("openrouter", "nous", "opencode", "anthropic", "openai")]
    entry = json.loads(cache.read_text())["models"]["acme/m"]
    assert entry["source"] == "direct" and entry["context_length"] == 8000
    assert all(p["source"] == "direct" and "context_length" not in p for _, p in entry["history"])
    assert ap.source_for("acme/m") == "direct"
    assert pricing.adapter_for("acme/m", "openrouter") == "direct"
    assert pricing.adapter_for("acme/m", "deepseek") is None


def test_source_change_records_history_provenance(cache, monkeypatch):
    item = {"input": 1.0, "output": 2.0, "cache_read": 0.0}
    for src in ("llm-pricing", "models-pricing"):
        monkeypatch.setattr(ps, "fetch", lambda s, p, _s=src: {"acme/m": dict(item)} if p == "openrouter" and s == _s else {})
        monkeypatch.setattr(ap, "PRICING_SOURCE", src)
        ap.refresh_pricing()
    entry = json.loads(cache.read_text())["models"]["acme/m"]
    assert len(entry["history"]) == 2 and entry["source"] == "models-pricing"
    assert [row[1]["source"] for row in entry["history"]] == ["llm-pricing", "models-pricing"]
    assert ap.source_for("acme/m") == "models-pricing"
    assert pricing.adapter_for("acme/m", "openrouter") == "models-pricing"


def test_cache_lookup_uses_only_selected_source_rows(cache, monkeypatch):
    cache.write_text(json.dumps({"models": {"acme/m": {"history": [
        ["2026-10-01T00:00:00Z", {"input": 1, "output": 2, "source": "llm-pricing"}],
        ["2026-10-02T00:00:00Z", {"input": 3, "output": 4, "source": "direct"}],
        ["2026-10-03T00:00:00Z", {"input": 5, "output": 6}],
    ]}}}))
    monkeypatch.setattr(ap, "PRICING_SOURCE", "direct")
    ap._lookup = None
    assert ap.price_for("2026-10-04T00:00:00Z", "acme/m")["input"] == 3

    monkeypatch.setattr(ap, "PRICING_SOURCE", "llm-pricing")
    ap._lookup = None
    assert ap.price_for("2026-10-04T00:00:00Z", "acme/m")["input"] == 1


def test_empty_selected_source_does_not_fill_from_another_source(cache, monkeypatch):
    seen = []

    def selected(provider):
        seen.append(provider)
        return {}

    monkeypatch.setattr(ap, "PRICING_SOURCE", "direct")
    monkeypatch.setitem(ps.ADAPTERS, "direct", selected)
    monkeypatch.setitem(ps.ADAPTERS, "llm-pricing", lambda provider: pytest.fail("fallback queried"))
    monkeypatch.setitem(ps.ADAPTERS, "models-pricing", lambda provider: pytest.fail("fallback queried"))

    ap.refresh_pricing()

    assert seen == ["openrouter", "nous", "opencode", "anthropic", "openai"]
    assert "not-returned/model" not in json.loads(cache.read_text())["models"]
    assert pricing.price_for("gpt-4o")[0] > 0  # static table remains available
    assert pricing.rate_for("gpt-4o", "openrouter", "2026-10-07T00:00:00Z")[0] > 0
    assert pricing.cost_with_status("not-returned/model", "openrouter", 100, 100,
                                    ts="2026-10-07T00:00:00Z") == (0.0, False)


def test_partial_selected_source_failure_preserves_only_failed_provider_timestamp(cache, monkeypatch):
    old_ts = "2026-10-06T10:00:00Z"
    cache.write_text(json.dumps({
        "openrouter_pricing_last_update": old_ts,
        "nous_pricing_last_update": old_ts,
        "models": {"nous/legacy/model": {"history": [[old_ts, {"input": 7, "output": 8}]]},
                   "opencode/legacy/model": {"history": [[old_ts, {"input": 9, "output": 10}]]}},
    }))
    selected_calls = []

    def selected(provider):
        selected_calls.append(provider)
        if provider in ("nous", "opencode"):
            raise RuntimeError("fixture failure")
        return {"fresh/model": {"input": 1, "output": 2}} if provider == "openrouter" else {}

    monkeypatch.setattr(ap, "PRICING_SOURCE", "direct")
    monkeypatch.setitem(ps.ADAPTERS, "direct", selected)
    monkeypatch.setitem(ps.ADAPTERS, "llm-pricing", lambda provider: pytest.fail("fallback queried"))
    monkeypatch.setitem(ps.ADAPTERS, "models-pricing", lambda provider: pytest.fail("fallback queried"))

    ap.refresh_pricing()
    data = json.loads(cache.read_text())

    assert selected_calls == ["openrouter", "nous", "opencode", "anthropic", "openai"]
    assert data["openrouter_pricing_last_update"] != old_ts
    assert data["nous_pricing_last_update"] == old_ts
    assert data["models"]["nous/legacy/model"]["history"] == [[old_ts, {"input": 7, "output": 8}]]
    assert data["models"]["opencode/legacy/model"]["history"] == [[old_ts, {"input": 9, "output": 10}]]
    assert "fresh/model" in data["models"]
    assert ap.entry_for(old_ts, "nous/legacy/model") is None
    assert ap.entry_for(old_ts, "opencode/legacy/model") is None


def test_total_selected_source_failure_preserves_cache_and_timestamps(cache, monkeypatch):
    old_ts = "2026-10-06T10:00:00Z"
    original = {
        "openrouter_pricing_last_update": old_ts,
        "nous_pricing_last_update": old_ts,
        "models": {"legacy/model": {"history": [[old_ts, {"input": 7, "output": 8}]]}},
    }
    cache.write_text(json.dumps(original))
    calls = []

    def selected(provider):
        calls.append(provider)
        raise RuntimeError("fixture failure")

    monkeypatch.setattr(ap, "PRICING_SOURCE", "direct")
    monkeypatch.setitem(ps.ADAPTERS, "direct", selected)
    monkeypatch.setitem(ps.ADAPTERS, "llm-pricing", lambda provider: pytest.fail("fallback queried"))
    monkeypatch.setitem(ps.ADAPTERS, "models-pricing", lambda provider: pytest.fail("fallback queried"))

    ap.refresh_pricing()

    assert calls == ["openrouter", "nous", "opencode", "anthropic", "openai"]
    assert json.loads(cache.read_text()) == original
    assert ap.is_stale()


@pytest.mark.parametrize("source", ["models-pricing", "direct"])
@pytest.mark.parametrize(("cache_write", "expected_cost"), [(0, 0.0), (None, 2.0)])
def test_cache_write_rate_survives_refresh(source, cache_write, expected_cost, cache, monkeypatch):
    def fake_run_json(repo, module, args):
        if args[-1] != "opencode":
            return {"current": []}
        rates = {"input": 2.0, "output": 3.0}
        if cache_write is not None:
            rates["cache_write"] = cache_write
        return {"current": [{"model_id": "cache-write-model", "rates": rates}]}

    def fake_http_json(url, headers=None):
        if url == ps.MODELS_DEV_URL:
            cost = {"input": 2.0, "output": 3.0}
            if cache_write is not None:
                cost["cache_write"] = cache_write
            return {"opencode-go": {"models": {"cache-write-model": {"cost": cost}}}}
        return {"data": []}

    monkeypatch.setattr(ps, "_run_json", fake_run_json)
    monkeypatch.setattr(ps, "_http_json", fake_http_json)
    monkeypatch.setattr(ap, "PRICING_SOURCE", source)

    ap.refresh_pricing()
    ts = ap._now().strftime(ap.TS_FORMAT)
    cost = pricing.cost_for(
        "cache-write-model", "opencode", 0, 0, tokens_cache_write=1_000_000, ts=ts,
    )

    assert cost == pytest.approx(expected_cost)


def test_refresh_cadence_is_one_hour():
    assert ap.MAX_AGE_HOURS == 1


def test_pricing_modules_are_independent():
    banned = {"aggregator", "server", "parser_mitm", "presenter"}
    for name in ("pricing", "autopricing", "pricing_sources"):
        tree = ast.parse((PKG / f"{name}.py").read_text())
        for node in ast.walk(tree):
            mods = []
            if isinstance(node, ast.Import):
                mods = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                mods = [node.module or ""] + [a.name for a in node.names]
            for m in mods:
                assert not (set(m.split(".")) & banned), f"{name}.py imports {m}"


# ---- OpenRouter time-of-day overrides (DeepSeek peak) end to end

def _or_peak_payload():
    off = {"prompt": "0.00000066", "completion": "0.00000198", "input_cache_read": "0.000000022"}
    peak = {"prompt": "0.00000132", "completion": "0.00000396", "input_cache_read": "0.000000044"}
    wk = ["monday", "tuesday", "wednesday", "thursday", "friday"]
    return {"data": [{"id": "deepseek/deepseek-v4-pro-0813", "context_length": 1000000,
                      "pricing": {**off, "overrides": [
                          {"utc_days": ["saturday", "sunday"], **off},
                          {"utc_days": wk, "utc_start": 0, "utc_end": 100, **off},
                          {"utc_days": wk, "utc_start": 100, "utc_end": 400, **peak},
                          {"utc_days": wk, "utc_start": 400, "utc_end": 600, **off},
                          {"utc_days": wk, "utc_start": 600, "utc_end": 1000, **peak},
                          {"utc_days": wk, "utc_start": 1000, "utc_end": 0, **off},
                      ]}}]}


def test_openrouter_time_overrides_are_parsed_and_priced(monkeypatch):
    from datetime import datetime, timezone
    from monitok import autopricing, pricing, pricing_sources

    models = pricing_sources._parse_openai_style_models(_or_peak_payload(), with_context=True)
    entry = models["deepseek/deepseek-v4-pro-0813"]
    assert len(entry["overrides"]) == 6 and entry["overrides"][2]["utc_start"] == 100
    monkeypatch.setattr(autopricing, "ENABLED", True)
    monkeypatch.setattr(autopricing, "_lookup", {
        "deepseek/deepseek-v4-pro-0813": ([datetime(2026, 8, 1, tzinfo=timezone.utc)], [entry])})

    def rate(ts):
        return pricing._resolve_price("deepseek/deepseek-v4-pro-0813", "openrouter", ts, 0)

    assert rate("2026-09-01T12:00:00Z") == pytest.approx((0.66, 1.98, 0.022, 0.66))   # Tue off-peak
    assert rate("2026-09-01T02:00:00Z") == pytest.approx((1.32, 3.96, 0.044, 1.32))   # Tue peak
    assert rate("2026-09-01T07:00:00Z") == pytest.approx((1.32, 3.96, 0.044, 1.32))   # Tue peak
    assert rate("2026-09-01T23:00:00Z") == pytest.approx((0.66, 1.98, 0.022, 0.66))   # wrap window
    assert rate("2026-09-05T02:00:00Z") == pytest.approx((0.66, 1.98, 0.022, 0.66))   # Saturday
