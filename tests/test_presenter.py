"""Tests for monitok.presenter — API response shape,
CLI data prep, and MAX_POINTS resampling.

TDD: written BEFORE presenter.py existed (RED: ModuleNotFoundError), then
implemented to GREEN.
"""

import json

import pytest
from datetime import datetime

from monitok.pricing import COST_PARTS
from monitok.aggregator import Aggregator, compute_buckets
from monitok.config import (
    MAX_POINTS,
    TIMEZONE,
)
from monitok.presenter import (
    _resample_daily,
    _resample_series,
    to_api_response,
    to_cli,
)

# Fixed "now" so period windows are deterministic across runs.
NOW = datetime(2026, 8, 4, 16, 0)


def _records():
    return [
        {
            "ts": "2026-08-04T14:22:00",
            "model": "deepseek-v4-flash",
            "provider": "DeepSeek",
            "source": "mitm",
            "tokens_in": 1000,
            "tokens_out": 500,
            "tokens_cache_hit": 0,
            "cost": 0.001,
            "session_id": "a",
        },
        {
            "ts": "2026-08-04T15:00:00",
            "model": "deepseek-v4-flash",
            "provider": "OpenRouter",
            "source": "mitm",
            "tokens_in": 2000,
            "tokens_out": 100,
            "tokens_cache_hit": 0,
            "cost": 0.002,
            "session_id": "b",
        },
    ]


def _bucketed(records=None):
    """Deterministic aggregator result (pure compute_buckets, fixed now)."""
    return compute_buckets(_records() if records is None else records, now=NOW)


# ---------------------------------------------------------------- to_api_response

def test_api_response_top_level_shape():
    resp = to_api_response(_bucketed(), "day")
    assert set(resp) == {
        "meta", "periods", "providers",
        "kpi_sparklines", "error_breakdown", "previous_period",
        "top_requests",
    }
    assert set(resp["meta"]) == {
        "timezone", "total_records", "sources", "period", "version",
    }
    assert resp["meta"]["sources"] == ["mitm"]
    assert resp["meta"]["period"] == "day"
    assert resp["meta"]["timezone"] == TIMEZONE
    assert resp["meta"]["total_records"] == 2
    # periods now contains only the requested period (single key)
    assert set(resp["periods"]) == {"day"}
    assert set(resp["kpi_sparklines"]) == {"cost", "requests", "tokens", "cache_rate"}
    assert set(resp["error_breakdown"]) == {
        "by_status", "by_status_class", "by_provider", "by_provider_status", "by_app", "top_provider_app",
        "reliability",
    }
    assert set(resp["previous_period"]) == {
        "total_cost", "total_tokens", "tokens_in", "tokens_out", "api_calls", "errors",
        "cache_hit_rate", "rate_limited", "outages", "free_calls", "avg_latency",
        "avg_prompt_tokens", "throughput_tok_s", "estimated_cost",
    }


def test_api_response_period_entries_shape():
    resp = to_api_response(_bucketed(), "day")
    # periods now contains only the requested period
    assert len(resp["periods"]) == 1
    for name, period in resp["periods"].items():
        assert set(period) == {
            "totals", "daily", "previous_daily", "models", "providers", "sparklines",
            "error_breakdown", "previous_period", "request_matrix",
            "top_requests", "apps", "activity_heatmap", "series", "rates", "stops",
        }, name
        assert set(period["totals"]) == {
            "cost",
            "actual_cost", "estimated_cost", "actual_calls", "estimated_calls",
            "tokens_in", "tokens_out", "tokens_cache_hit",
            "tokens_reasoning", "reasoning_calls", "tokens_out_reporting", "tokens_cache_read", "tokens_cache_write",
            "api_calls", "errors", "error_rate", "cache_hit_rate",
            "rate_limited", "outages", "free_calls", "free_rate",
            "avg_latency", "p95_latency", "throughput_tok_s",
            "avg_prompt_tokens", "avg_request_msgs",
            "unpriced_calls",
        } | set(COST_PARTS), name


def test_api_response_top_level_matches_selected_period():
    data = _bucketed()
    resp = to_api_response(data, "day")
    assert resp["periods"]["day"]["models"] == data["day"]["models"]
    assert "models" not in resp and "request_matrix" not in resp
    assert resp["providers"] == data["day"]["providers"]
    assert resp["kpi_sparklines"] == data["day"]["sparklines"]
    assert resp["previous_period"] == data["day"]["previous_period"]
    # ...and a different selection switches the top-level data
    resp_h3 = to_api_response(data, "h3")
    assert resp_h3["periods"]["h3"]["models"] == data["h3"]["models"]


def test_api_response_model_prefixes_and_fields():
    resp = to_api_response(_bucketed(), "day")
    names = {m["name"] for m in resp["periods"]["day"]["models"]}
    assert names == {"DE-deepseek-v4-flash", "OR-deepseek-v4-flash"}
    by_name = {m["name"]: m for m in resp["periods"]["day"]["models"]}
    de = by_name["DE-deepseek-v4-flash"]
    assert de["provider"] == "DeepSeek"
    assert de["source"] == "mitm"
    assert de["cost"] == 0.001
    assert de["tokens"] == 1500
    assert de["tokens_in"] == 1000
    assert de["tokens_out"] == 500
    assert de["api_calls"] == 1
    assert set(de) == {
        "name", "cost", "actual_cost", "estimated_cost", "actual_calls", "estimated_calls",
        "tokens", "tokens_in", "tokens_in_uncached", "tokens_out",
        "tokens_cache_hit", "tokens_reasoning", "reasoning_calls", "tokens_out_reporting", "tokens_cache_read", "tokens_cache_write",
        "api_calls", "errors", "errors_4xx", "errors_5xx", "provider", "source",
        "rate_limited", "outages", "free_calls", "unpriced_calls",
        "avg_latency", "p95_latency", "throughput_tok_s", "avg_prompt_tokens", "avg_request_msgs",
        "requests", "measurable", "tps_overall", "tps_median", "tps_p95",
        "tps_band_s", "tps_band_m", "tps_band_l",
        "lat_avg_ms", "lat_p50_ms", "lat_p90_ms", "lat_p95_ms", "lat_max_ms",
        "slow_rate", "total_out", "total_dur_s", "in_per_mtok", "out_per_mtok", "tps_per_dollar",
        "price_source", "context_length", "incomplete_calls", "incomplete_rate",
        "cache_read_per_mtok", "cache_write_per_mtok",
    } | set(COST_PARTS)


def test_api_response_providers_and_prefix_map():
    resp = to_api_response(_bucketed(), "day")
    assert set(resp["providers"]) == {"DeepSeek", "OpenRouter"}
    assert resp["providers"]["DeepSeek"] == {
        "cost": 0.001,
        "actual_cost": 0.0, "estimated_cost": 0.001,
        "actual_calls": 0, "estimated_calls": 1, "unpriced_calls": 0,
        "tokens": 1500, "api_calls": 1,
        "rate_limited": 0, "outages": 0, "free_calls": 0,
        "avg_latency": 0.0, "throughput_tok_s": 0.0,
        "avg_prompt_tokens": 1000.0, "avg_request_msgs": 0.0,
    }


def test_api_response_accepts_wrapped_periods_shape():
    """process() returns {'periods': {...}, 'meta': {...}} — must work too."""
    wrapped = {"periods": _bucketed(), "meta": {"total_records": 99}}
    resp = to_api_response(wrapped, "day")
    # periods now contains only the requested period (single key)
    assert set(resp["periods"]) == {"day"}
    assert resp["meta"]["total_records"] == 99  # meta override wins


def test_api_response_only_requested_period_in_response():
    """Periods dict contains only the requested period (single key), not all 5."""
    data = _bucketed()

    # Request day period
    resp_day = to_api_response(data, "day")
    assert set(resp_day["periods"]) == {"day"}
    assert "month" not in resp_day["periods"]
    assert "week" not in resp_day["periods"]
    assert "h3" not in resp_day["periods"]
    assert "h1" not in resp_day["periods"]

    # Request different period
    resp_month = to_api_response(data, "month")
    assert set(resp_month["periods"]) == {"month"}
    assert "day" not in resp_month["periods"]

    # Both have same meta.period value
    assert resp_day["meta"]["period"] == "day"
    assert resp_month["meta"]["period"] == "month"


def test_api_response_invalid_period_falls_back_to_day():
    resp = to_api_response(_bucketed(), "bogus")
    assert resp["meta"]["period"] == "day"
    # even on fallback, only the fallback period (day) is in periods
    assert set(resp["periods"]) == {"day"}


def test_api_response_empty_input_is_safe():
    resp = to_api_response({}, "day")
    assert resp["meta"]["sources"] == ["mitm"]
    assert resp["meta"]["period"] == "day"
    assert resp["meta"]["total_records"] == 0
    assert resp["periods"]["day"]["models"] == []
    assert resp["providers"] == {}
    assert resp["kpi_sparklines"] == {}


def test_api_response_daily_entry_shape():
    resp = to_api_response(_bucketed(), "day")
    nonempty = [d for d in resp["periods"]["day"]["daily"] if d["api_calls"] > 0]
    assert len(nonempty) == 2
    entry = nonempty[0]
    assert set(entry) == {
        "ts", "cost", "actual_cost", "estimated_cost", "actual_calls", "estimated_calls", "unpriced_calls",
        "tokens_in", "tokens_out",
        "tokens_cache_hit", "tokens_reasoning", "tokens_cache_read", "tokens_cache_write",
        "api_calls", "errors", "errors_4xx", "errors_5xx", "models",
        "rate_limited", "outages", "free_calls",
        "avg_latency", "latency_sum_s", "latency_count",
        "throughput_tok_s", "throughput_sum_tok_s", "throughput_count",
        "avg_prompt_tokens", "avg_request_msgs",
    } | set(COST_PARTS)
    model = entry["models"][0]
    assert set(model) == {
        "name", "cost", "actual_cost", "estimated_cost", "actual_calls", "estimated_calls", "unpriced_calls",
        "tokens_in", "tokens_out",
        "tokens_cache_hit", "tokens_reasoning", "tokens_cache_read", "tokens_cache_write",
        "api_calls", "errors", "errors_4xx", "errors_5xx", "provider",
        "rate_limited", "outages", "free_calls",
        "avg_latency", "p95_latency", "throughput_tok_s", "avg_prompt_tokens", "avg_request_msgs",
        "measurable", "slow_rate",
    } | set(COST_PARTS)


def test_api_response_json_serializable():
    resp = to_api_response(_bucketed(), "day")
    text = json.dumps(resp, default=str)
    parsed = json.loads(text)
    assert parsed["meta"]["period"] == "day"
    assert parsed["meta"]["sources"] == ["mitm"]


def test_api_response_is_pure_no_input_mutation():
    data = _bucketed()
    before = json.dumps(data, default=str, sort_keys=True)
    to_api_response(data, "day")
    to_cli(data, "day")
    assert json.dumps(data, default=str, sort_keys=True) == before


# ------------------------------------------------------------------ resampling

def test_api_response_day_daily_resampled_to_model_stacked_limit():
    data = _bucketed()
    raw_day_len = len(data["day"]["daily"])
    # 24h of 15-min buckets (day default), inclusive of the end slot -> 97 <= 200
    assert raw_day_len == 24 * 4 + 1
    assert raw_day_len <= MAX_POINTS["model_stacked"]
    resp = to_api_response(data, "day")
    # periods now contains only the requested period
    assert len(resp["periods"]) == 1
    for name in resp["periods"]:
        assert len(resp["periods"][name]["daily"]) <= MAX_POINTS["model_stacked"], name
    # No merge needed: all buckets survive, 2 non-empty
    merged_nonempty = [
        d for d in resp["periods"]["day"]["daily"] if d["api_calls"] > 0
    ]
    assert len(merged_nonempty) == 2


def test_sparklines_capped_at_config_limit():
    resp = to_api_response(_bucketed(), "day")
    for name, arr in resp["kpi_sparklines"].items():
        assert len(arr) <= MAX_POINTS["sparklines"], name
    for period in resp["periods"].values():
        for name, arr in period["sparklines"].items():
            assert len(arr) <= MAX_POINTS["sparklines"], name


def test_resample_daily_merges_adjacent_buckets():
    daily = [
        {
            "ts": f"2026-08-04T{i:02d}:00",
            "cost": 1.0,
            "tokens_in": 10,
            "tokens_out": 5,
            "tokens_cache_hit": 0,
            "api_calls": 1,
            "models": [
                {
                    "name": "DE-m",
                    "cost": 1.0,
                    "tokens_in": 10,
                    "tokens_out": 5,
                    "tokens_cache_hit": 0,
                    "api_calls": 1,
                    "provider": "DeepSeek",
                }
            ],
        }
        for i in range(10)
    ]
    out = _resample_daily(daily, 5)
    assert len(out) == 5
    assert [d["ts"] for d in out] == [
        f"2026-08-04T{i:02d}:00" for i in (0, 2, 4, 6, 8)
    ]
    assert out[0]["cost"] == 2.0
    assert out[0]["api_calls"] == 2
    assert out[0]["tokens_in"] == 20
    assert out[0]["tokens_out"] == 10
    assert out[0]["models"][0]["cost"] == 2.0
    assert out[0]["models"][0]["api_calls"] == 2
    # no-op when already under the limit (same object identity is fine, no copy)
    assert _resample_daily(daily, 100) is daily


def test_resample_daily_preserves_actual_estimated_split():
    daily = [
        {
            "ts": "2026-10-07T00:00:00Z", "cost": 0.004, "actual_cost": 0.004,
            "estimated_cost": 0.0, "actual_calls": 1, "estimated_calls": 0,
            "unpriced_calls": 0, "api_calls": 1, "errors": 0,
            "tokens_in": 10, "tokens_out": 20, "tokens_cache_hit": 0,
            "tokens_reasoning": 0, "tokens_cache_read": 0, "tokens_cache_write": 0,
            "rate_limited": 0, "outages": 0, "free_calls": 0,
            "latency_sum_s": 1.0, "latency_count": 1,
            "throughput_sum_tok_s": 20.0, "throughput_count": 1,
            "avg_prompt_tokens": 10.0, "avg_request_msgs": 1.0,
            "models": [{
                "name": "OR-model", "provider": "OpenRouter", "cost": 0.004,
                "actual_cost": 0.004, "estimated_cost": 0.0,
                "actual_calls": 1, "estimated_calls": 0, "unpriced_calls": 0,
                "api_calls": 1, "errors": 0, "tokens_in": 10, "tokens_out": 20,
                "tokens_cache_hit": 0, "tokens_reasoning": 0, "tokens_cache_read": 0,
                "tokens_cache_write": 0, "rate_limited": 0, "outages": 0,
                "free_calls": 0, "throughput_tok_s": 20.0, "avg_latency": 1.0,
                "p95_latency": 1.0, "avg_prompt_tokens": 10.0, "avg_request_msgs": 1.0,
                "measurable": 1, "slow_rate": 0.0, "_lat_vals": [1.0],
                "_tp_count": 1,
            }],
        },
        {
            "ts": "2026-10-07T00:05:00Z", "cost": 0.006, "actual_cost": 0.0,
            "estimated_cost": 0.006, "actual_calls": 0, "estimated_calls": 1,
            "unpriced_calls": 1, "api_calls": 2, "errors": 0,
            "tokens_in": 30, "tokens_out": 40, "tokens_cache_hit": 0,
            "tokens_reasoning": 0, "tokens_cache_read": 0, "tokens_cache_write": 0,
            "rate_limited": 0, "outages": 0, "free_calls": 1,
            "latency_sum_s": 2.0, "latency_count": 2,
            "throughput_sum_tok_s": 20.0, "throughput_count": 1,
            "avg_prompt_tokens": 15.0, "avg_request_msgs": 2.0,
            "models": [{
                "name": "OR-model", "provider": "OpenRouter", "cost": 0.006,
                "actual_cost": 0.0, "estimated_cost": 0.006,
                "actual_calls": 0, "estimated_calls": 1, "unpriced_calls": 1,
                "api_calls": 2, "errors": 0, "tokens_in": 30, "tokens_out": 40,
                "tokens_cache_hit": 0, "tokens_reasoning": 0, "tokens_cache_read": 0,
                "tokens_cache_write": 0, "rate_limited": 0, "outages": 0,
                "free_calls": 1, "throughput_tok_s": 20.0, "avg_latency": 1.0,
                "p95_latency": 1.0, "avg_prompt_tokens": 15.0, "avg_request_msgs": 1.0,
                "measurable": 2, "slow_rate": 0.0, "_lat_vals": [1.0, 1.0],
                "_tp_count": 1,
            }],
        },
    ]

    (merged,) = _resample_daily(daily, 1)
    assert merged["actual_cost"] == pytest.approx(0.004)
    assert merged["estimated_cost"] == pytest.approx(0.006)
    assert merged["actual_calls"] == 1
    assert merged["estimated_calls"] == 1
    assert merged["unpriced_calls"] == 1
    (model,) = merged["models"]
    assert model["actual_cost"] == pytest.approx(0.004)
    assert model["estimated_cost"] == pytest.approx(0.006)
    assert model["actual_calls"] == 1
    assert model["estimated_calls"] == 1
    assert model["unpriced_calls"] == 1


def test_resample_daily_merges_throughput_without_zeroing():
    """Regression: a per-model bucket from the aggregator never carries the
    internal ``_tp_count`` field (it's popped before being returned), so the
    merge's weighted average must fall back to ``api_calls`` for BOTH the
    numerator and denominator symmetrically — not just the numerator — or
    every merged model's throughput_tok_s collapses to 0.0 regardless of the
    real per-bucket values (this only shows up once a period's raw bucket
    count exceeds MAX_POINTS and _resample_daily's merge path runs, e.g. the
    week view's default 15m granularity giving 672 buckets)."""
    daily = [
        {
            "ts": f"2026-08-04T{i:02d}:00",
            "cost": 1.0,
            "tokens_in": 10,
            "tokens_out": 5,
            "tokens_cache_hit": 0,
            "api_calls": 2,
            "throughput_sum_tok_s": 100.0,
            "throughput_count": 2,
            "models": [
                {
                    "name": "DE-m",
                    "cost": 1.0,
                    "tokens_in": 10,
                    "tokens_out": 5,
                    "tokens_cache_hit": 0,
                    "api_calls": 2,
                    "provider": "DeepSeek",
                    "throughput_tok_s": 50.0,
                }
            ],
        }
        for i in range(10)
    ]
    out = _resample_daily(daily, 5)
    assert out[0]["models"][0]["throughput_tok_s"] == 50.0


def test_resample_series_kept_from_analytics_merge_logic():
    time = [f"t{i}" for i in range(10)]
    series = {
        "P": {
            "M": {
                "req": [1] * 10,
                "tokens_in": [10] * 10,
                "tokens_out": [5] * 10,
                "tokens_cache_hit": [0] * 10,
                "cost": [0.1] * 10,
                "sessions": [1] * 10,
            }
        }
    }
    new_time, new_series = _resample_series(time, series, 5)
    assert new_time == ["t0", "t2", "t4", "t6", "t8"]
    assert new_series["P"]["M"]["req"] == [2] * 5
    assert new_series["P"]["M"]["tokens_in"] == [20] * 5
    assert new_series["P"]["M"]["cost"] == [round(0.2, 4)] * 5
    assert new_series["P"]["M"]["sessions"] == [1] * 5


# ----------------------------------------------------------------------- to_cli

def test_to_cli_shape_and_values():
    cli = to_cli(_bucketed(), "day")
    assert set(cli) == {"kpis", "time_chart", "model_costs", "model_requests",
                        "key_costs", "token_extras"}
    assert set(cli["kpis"]) == {"spent", "requests", "tokens", "cache_hit"}
    assert cli["kpis"]["spent"] == 0.003
    assert cli["kpis"]["requests"] == 2
    assert cli["kpis"]["tokens"] == 3600  # 1000+500 + 2000+100
    assert len(cli["time_chart"]) <= MAX_POINTS["cli_timechart"]
    assert cli["time_chart"][0][0].startswith("2026-08-")
    # models sorted by cost desc -> OpenRouter record (0.002) first
    assert cli["model_costs"][0]["name"] == "OR-deepseek-v4-flash"
    assert cli["model_costs"][0]["cost"] == 0.002
    assert 0.0 < cli["model_costs"][0]["pct"] <= 1.0
    assert cli["model_requests"][0]["name"] == "OR-deepseek-v4-flash"


def test_to_cli_invalid_period_falls_back_to_day():
    cli = to_cli(_bucketed(), "bogus")
    assert cli["kpis"]["requests"] == 2


# ------------------------------------------------- capture-metrics chain

def _chain_records():
    """Synthetic addon record dicts (post-metrics schema) with fresh ts."""
    from datetime import timedelta, timezone
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    base = {
        "provider": "anthropic", "model": "claude-sonnet-4",
        "prompt_tokens": 1200, "completion_tokens": 42, "total_tokens": 1242,
        "cached_tokens": 800, "reasoning_tokens": 150,
        "cache_read_input_tokens": 800, "cache_creation_input_tokens": 100,
        "key_fp": "beefbeefbeefbeef", "total_cost_usd": 0.003,
        "status": 200, "app": "opencode", "latency_s": 2.0,
        "request_msgs": 3, "prompt_preview": "hi",
    }
    return [
        {**base, "ts": (now - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S")},
        {**base, "ts": (now - timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%S"),
         "key_fp": None, "reasoning_tokens": None},  # old-style: no fp/reasoning
    ]


def _chain_aggregated():
    from monitok.parser_mitm import _to_record
    recs = [_to_record(r) for r in _chain_records()]
    assert all(r is not None for r in recs)
    return Aggregator(recs).bucket()


def test_chain_full_path_api_shape():
    """01/02/03 full path: addon dict → parse → aggregate → API shape."""
    agg = _chain_aggregated()
    resp = to_api_response(agg, "day")
    totals = resp["periods"]["day"]["totals"]
    assert totals["tokens_reasoning"] == 150  # only the new-schema line reports it
    assert totals["tokens_cache_read"] == 1600  # 800 x2 lines
    assert totals["tokens_cache_write"] == 200  # 100 x2 lines
    # The addon's legacy roll-up duplicates cache_read_input_tokens on Anthropic
    # shapes; the parser collapses it so `read + hit` counts each hit once.
    assert totals["tokens_cache_hit"] == 0
    assert totals["cache_hit_rate"] == pytest.approx(1600 / (2400 + 1600 + 200), abs=1e-4)
    (m,) = resp["periods"]["day"]["models"]
    assert m["tokens_reasoning"] == 150
    assert m["tokens_cache_read"] == 1600
    keys = {r["api_key"] for r in resp["periods"]["day"]["request_matrix"]}
    assert keys == {"beefbeefbeefbeef", "--"}
    # JSON-serializable end to end
    json.dumps(resp, default=str)


def test_chain_to_cli_key_costs():
    """03: to_cli exposes the per-key cost view (Rich wiring is follow-up)."""
    cli = to_cli(_chain_aggregated(), "day")
    by_key = {k["api_key"]: k for k in cli["key_costs"]}
    assert by_key["beefbeefbeefbeef"]["cost"] == pytest.approx(0.003)
    assert by_key["beefbeefbeefbeef"]["requests"] == 1
    assert by_key["--"]["requests"] == 1
    assert cli["token_extras"] == {"reasoning": 150, "cache_read": 1600, "cache_write": 200}


def test_chain_mixed_fixture_renders_without_crash(tmp_path):
    """05: mixed old/new JSONL → parse → aggregate → API response renders."""
    import json as _json
    from monitok.parser_mitm import parse as _parse
    old = {"ts": "2026-08-04T16:26:03+00:00", "provider": "deepseek",
           "model": "deepseek-v4-flash", "prompt_tokens": 10,
           "completion_tokens": 20, "total_cost_usd": 0.00007}
    new = {**_chain_records()[0]}
    path = tmp_path / "2026-08-04.jsonl"
    path.write_text(_json.dumps(old) + "\n" + _json.dumps(new) + "\n", encoding="utf-8")
    recs, _ = _parse(str(path))
    assert len(recs) == 2
    assert recs[0]["key_fp"] is None and recs[0]["tokens_reasoning"] == 0
    agg = Aggregator(recs).bucket()
    resp = to_api_response(agg, "day")
    json.dumps(resp, default=str)
    # no phantom costs: old line keeps its embedded cost
    assert recs[0]["cost"] == 0.00007
