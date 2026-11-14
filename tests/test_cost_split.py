"""Cost split per call (cost_in / cost_out / cost_cache_read / cost_cache_write / cost_unsplit)."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from monitok import pricing
from monitok.aggregator import Aggregator
from monitok.parser_mitm import parse, reprice
from monitok.presenter import _resample_daily, to_api_response
from monitok.pricing import COST_PARTS

TS = "2026-10-10T10:00:00+00:00"


def _rows(tmp_path, *lines: dict) -> list[dict]:
    p = tmp_path / "2026-10-10.jsonl"
    p.write_text("\n".join(json.dumps({"ts": TS, "status": 200, "app": "x", **ln}) for ln in lines) + "\n")
    return parse(str(p))[0]


def _sum(rec: dict) -> float:
    return sum(rec[k] for k in COST_PARTS)


@pytest.fixture(autouse=True)
def _no_overrides(tmp_path, monkeypatch):
    monkeypatch.setenv("MONITOK_PRICE_OVERRIDES_FILE", str(tmp_path / "ov.json"))
    pricing._ov_cache = None
    yield
    pricing._ov_cache = None


def test_estimated_parts_are_tokens_times_rate(tmp_path):
    rate = pricing.rate_for("deepseek-v4-flash", "deepseek", TS[:19], 1000)
    (r,) = _rows(tmp_path, {"provider": "deepseek", "model": "deepseek-v4-flash", "prompt_tokens": 1000,
                            "completion_tokens": 500, "cached_tokens": 400})
    assert r["price_label"] == "estimated"
    assert r["cost_in"] == pytest.approx(600 / 1e6 * rate[0])
    assert r["cost_cache_read"] == pytest.approx(400 / 1e6 * rate[2])
    assert r["cost_out"] == pytest.approx(500 / 1e6 * rate[1])
    assert r["cost_cache_write"] == 0 and r["cost_unsplit"] == 0
    assert _sum(r) == pytest.approx(r["cost"], abs=1e-6)


def test_cache_write_part(tmp_path):
    (r,) = _rows(tmp_path, {"provider": "anthropic", "model": "claude-3-5-haiku", "prompt_tokens": 100,
                            "completion_tokens": 10, "cache_creation_input_tokens": 5000})
    assert r["cost_cache_write"] > 0
    assert _sum(r) == pytest.approx(r["cost"], abs=1e-6)


def test_unpriced_is_all_zero(tmp_path):
    (r,) = _rows(tmp_path, {"provider": "acme", "model": "mystery", "prompt_tokens": 100, "completion_tokens": 10})
    assert r["price_label"] == "unpriced" and r["cost"] == 0
    assert all(r[k] == 0 for k in COST_PARTS)


def test_actual_is_split_pro_rata(tmp_path):
    base = {"provider": "openrouter", "model": "deepseek-v4-flash", "prompt_tokens": 1000, "completion_tokens": 500}
    (est,) = _rows(tmp_path, base)
    (r,) = _rows(tmp_path, {**base, "reported_cost_usd": 0.5, "reported_cost_source": "openrouter.usage.cost"})
    assert r["price_label"] == "actual" and r["cost"] == 0.5
    assert _sum(r) == pytest.approx(0.5, abs=1e-6) and r["cost_unsplit"] == 0
    assert r["cost_in"] / r["cost_out"] == pytest.approx(est["cost_in"] / est["cost_out"], rel=1e-3)


def test_actual_without_catalog_rate_goes_unsplit(tmp_path):
    (r,) = _rows(tmp_path, {"provider": "openrouter", "model": "no/such-model", "prompt_tokens": 1000,
                            "completion_tokens": 500, "reported_cost_usd": 0.25,
                            "reported_cost_source": "openrouter.usage.cost"})
    assert r["price_label"] == "actual" and r["cost"] == 0.25
    assert r["cost_unsplit"] == pytest.approx(0.25)
    assert r["cost_in"] == r["cost_out"] == r["cost_cache_read"] == r["cost_cache_write"] == 0


def test_actual_zero_cost_all_zero(tmp_path):
    (r,) = _rows(tmp_path, {"provider": "openrouter", "model": "deepseek-v4-flash", "prompt_tokens": 10,
                            "completion_tokens": 5, "reported_cost_usd": 0,
                            "reported_cost_source": "openrouter.usage.cost"})
    assert all(r[k] == 0 for k in COST_PARTS)


def test_legacy_embedded_cost_is_split_pro_rata(tmp_path):
    (r,) = _rows(tmp_path, {"provider": "deepseek", "model": "deepseek-v4-flash", "prompt_tokens": 1000,
                            "completion_tokens": 500, "total_cost_usd": 0.01})
    assert r["cost"] == 0.01 and _sum(r) == pytest.approx(0.01, abs=1e-6)
    assert r["cost_unsplit"] == 0 and r["cost_in"] > 0 and r["cost_out"] > 0


def test_legacy_embedded_cost_without_rate_goes_unsplit(tmp_path):
    (r,) = _rows(tmp_path, {"provider": "acme", "model": "mystery", "prompt_tokens": 1000,
                            "completion_tokens": 500, "total_cost_usd": 0.01})
    assert r["cost_unsplit"] == pytest.approx(0.01) and _sum(r) == pytest.approx(0.01)


def test_manual_override_and_reprice_keep_invariant(tmp_path):
    base = {"provider": "deepseek", "model": "deepseek-chat", "prompt_tokens": 1_000_000,
            "completion_tokens": 1_000_000, "cached_tokens": 200_000}
    (r,) = _rows(tmp_path, base)
    pricing.set_override({"provider": "DeepSeek", "model": "deepseek-chat", "in": 1.0, "out": 2.0, "cache_read": 0.5})
    assert reprice(r) is True
    assert (r["cost_in"], r["cost_out"], r["cost_cache_read"]) == pytest.approx((0.8, 2.0, 0.1))
    assert _sum(r) == pytest.approx(r["cost"], abs=1e-6)
    # a fresh parse under the override also splits as tokens x rate
    (r2,) = _rows(tmp_path, {**base, "total_cost_usd": 99})
    assert r2["cost_in"] == pytest.approx(0.8) and _sum(r2) == pytest.approx(r2["cost"], abs=1e-6)
    assert pricing.delete_override("DeepSeek", "deepseek-chat")
    reprice(r)
    assert _sum(r) == pytest.approx(r["cost"], abs=1e-6) and r["cost_in"] != pytest.approx(0.8)


def test_reprice_leaves_actual_alone(tmp_path):
    (r,) = _rows(tmp_path, {"provider": "openrouter", "model": "deepseek-v4-flash", "prompt_tokens": 1000,
                            "completion_tokens": 500, "reported_cost_usd": 0.5,
                            "reported_cost_source": "openrouter.usage.cost"})
    before = {k: r[k] for k in COST_PARTS}
    assert reprice(r) is False and {k: r[k] for k in COST_PARTS} == before


def test_cost_with_status_is_sum_of_breakdown():
    parts, priced = pricing.cost_breakdown("deepseek-v4-flash", "deepseek", 1000, 500, 100, 0, TS[:19])
    assert priced and pricing.cost_with_status("deepseek-v4-flash", "deepseek", 1000, 500, 100, 0, TS[:19])[0] \
        == pytest.approx(round(sum(parts.values()), 6))


# ---- aggregation -----------------------------------------------------------

def _recent(tmp_path, n_ago_min=(5, 5, 20)):
    now = datetime.now(timezone.utc)
    lines = []
    for i, m in enumerate(n_ago_min):
        lines.append({"ts": (now - timedelta(minutes=m)).isoformat(), "provider": "deepseek" if i < 2 else "openrouter",
                      "model": "deepseek-v4-flash", "prompt_tokens": 1000 + i, "completion_tokens": 100,
                      "cached_tokens": 100, "status": 200, "app": "x"})
    p = tmp_path / "r.jsonl"
    p.write_text("\n".join(json.dumps(x) for x in lines) + "\n")
    return parse(str(p))[0]


def _check_parts(entry: dict, recs: list[dict]) -> None:
    for k in COST_PARTS:
        assert entry[k] == pytest.approx(sum(r[k] for r in recs), abs=1e-5), k
    assert sum(entry[k] for k in COST_PARTS) == pytest.approx(entry["cost"], abs=1e-3)


def test_aggregates_carry_parts(tmp_path):
    recs = _recent(tmp_path)
    day = Aggregator(recs).bucket()["day"]
    _check_parts(day["totals"], recs)
    _check_parts({k: sum(d[k] for d in day["daily"]) for k in (*COST_PARTS, "cost")}, recs)
    by_name = {m["name"]: m for m in day["models"]}
    assert set(by_name) == {"DE-deepseek-v4-flash", "OR-deepseek-v4-flash"}
    _check_parts(by_name["DE-deepseek-v4-flash"], recs[:2])
    _check_parts(by_name["OR-deepseek-v4-flash"], recs[2:])
    daily_models = [m for d in day["daily"] for m in d["models"]]
    assert daily_models and all(set(COST_PARTS) <= set(m) for m in daily_models)
    for d in day["daily"]:
        for m in d["models"]:
            assert sum(m[k] for k in COST_PARTS) == pytest.approx(m["cost"], abs=1e-3)


def test_resample_sums_parts(tmp_path):
    recs = _recent(tmp_path)
    day = Aggregator(recs).bucket()["day"]
    out = _resample_daily(day["daily"], 10)
    assert len(out) < len(day["daily"])
    _check_parts({k: sum(d[k] for d in out) for k in (*COST_PARTS, "cost")}, recs)
    _check_parts({k: sum(m[k] for d in out for m in d["models"]) for k in (*COST_PARTS, "cost")}, recs)


def test_api_response_has_parts_after_resampling(tmp_path):
    recs = _recent(tmp_path)
    resp = to_api_response(Aggregator(recs).bucket(), "day")
    pd = resp["periods"]["day"]
    assert set(COST_PARTS) <= set(pd["totals"]) and all(set(COST_PARTS) <= set(d) for d in pd["daily"])
    assert all(set(COST_PARTS) <= set(m) for m in pd["models"])


# --- tokens_in = uncached input for every provider ---
def test_anthropic_shape_bills_read_and_input_separately():
    parts, priced = pricing.cost_breakdown(
        "claude-opus-5-5", "anthropic", 100, 1000, tokens_cache_hit=100_000, tokens_cache_write=2000)
    assert priced
    assert parts["cost_in"] == pytest.approx(100 * 4.0 / 1e6)
    assert parts["cost_cache_read"] == pytest.approx(100_000 * 0.20 / 1e6)  # was cut to 100 tokens
    assert parts["cost_cache_write"] == pytest.approx(2000 * 5.0 / 1e6)
    assert parts["cost_out"] == pytest.approx(1000 * 20.0 / 1e6)


def test_openai_shape_is_unchanged_after_parse(tmp_path):
    """prompt_tokens 100 000 incl. 90 000 cached: 10 000 billed as input, 90 000 as cache."""
    path = tmp_path / "2026-11-20.jsonl"
    path.write_text(json.dumps({
        "ts": "2026-11-20T12:00:00+00:00", "provider": "openai", "model": "gpt-6.1-sol",
        "status": 200, "prompt_tokens": 100_000, "completion_tokens": 0, "cached_tokens": 90_000,
    }) + "\n")
    (rec,) = parse(str(path))[0]
    assert rec["tokens_in"] == 10_000
    assert rec["tokens_cache_read"] == 90_000
    assert rec["tokens_in"] + rec["tokens_cache_read"] + rec["tokens_cache_write"] == 100_000
    assert rec["cost"] == pytest.approx(10_000 * 2.0 / 1e6 + 90_000 * 0.10 / 1e6)


@pytest.mark.parametrize("model", ["claude-opus-5-5", "claude-opus-5.5"])
def test_opus_55_standard_rates(model):
    assert pricing.price_for(model, "anthropic") == (4.0, 20.0, 0.20, 5.0)


def test_opus_5_keeps_its_row():
    assert pricing.price_for("claude-opus-5", "anthropic") == (8.0, 40.0, 0.80, 10.0)
