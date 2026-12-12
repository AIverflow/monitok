"""Tests for the Monitok aggregator.

Synthetic unified records are generated relative to *now* so they fall
inside the day/h3/h1 windows regardless of when the suite runs. Expected
totals are computed by hand in the assertions.
"""
import os
import pytest
from datetime import datetime, timedelta, timezone

from monitok import config
from monitok.aggregator import Aggregator, _compute_models, _model_color


def test_model_uncached_input_is_split_per_call():
    records = [
        {"provider": "OpenAI", "model": "m", "tokens_in": 20, "tokens_cache_read": 80},
        {"provider": "OpenAI", "model": "m", "tokens_in": 0, "tokens_cache_read": 70},
        {"provider": "Anthropic", "model": "a", "tokens_in": 40, "tokens_cache_read": 90},
    ]
    models = {m["provider"]: m for m in _compute_models(records)}
    assert models["OpenAI"]["tokens_in_uncached"] == 20  # tokens_in is uncached for every provider
    assert models["Anthropic"]["tokens_in_uncached"] == 40


def test_app_scorecard_uses_individual_successful_calls():
    from monitok.aggregator import _app_scorecard

    records = [
        {"status": 200, "latency_s": 2, "tokens_in": 10, "tokens_out": 100},
        {"status": 200, "latency_s": 20, "tokens_in": 10, "tokens_out": 200},
        {"status": 200, "latency_s": 4, "tokens_in": 10, "tokens_out": 0},
        {"status": 503, "latency_s": 100, "tokens_in": 10, "tokens_out": 100},
    ]
    result = _app_scorecard(records)
    assert result == {"measurable": 3, "lat_avg_ms": 8666.67, "lat_p95_ms": 20000,
                      "tps_median": 10, "slow_rate": 0.3333, "incomplete_calls": 1}
    assert _app_scorecard([records[-1]])["lat_p95_ms"] is None
from monitok.config import PERIODS
from monitok.pricing import COST_PARTS


def _ts(hours_ago: float) -> str:
    """ISO UTC timestamp `hours_ago` hours before now."""
    now = datetime.now(timezone.utc)
    return (now - timedelta(hours=hours_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _rec(ts, model, provider, tin, tout, cache, cost, sid, source="mitm", status=200, app="", latency=0.0, msgs=0,
         reasoning=0, cache_read=0, cache_write=0, key_fp=None):
    rec = {
        "ts": ts,
        "model": model,
        "provider": provider,
        "source": source,
        "tokens_in": tin,
        "tokens_out": tout,
        "tokens_cache_hit": cache,
        "tokens_reasoning": reasoning,
        "tokens_cache_read": cache_read,
        "tokens_cache_write": cache_write,
        "key_fp": key_fp,
        "cost": cost,
        "session_id": sid,
        "status": status,
        "app": app,
        "latency_s": latency,
        "request_msgs": msgs,
    }
    return rec


# Current-window records (inside day / h3 / h1 windows)
REC1 = _rec(_ts(2.5), "deepseek-v4-flash", "DeepSeek", 1000, 500, 0, 0.001, "a")
REC2 = _rec(_ts(1.5), "deepseek-v4-flash", "DeepSeek", 2000, 1000, 300, 0.002, "b")
REC3 = _rec(_ts(0.5), "claude-sonnet-4", "Anthropic", 500, 250, 0, 0.003, "c")
RECORDS = [REC1, REC2, REC3]

# Previous-window records (inside the *previous* 24h window only)
PREV1 = _rec(_ts(30.0), "deepseek-v4-flash", "DeepSeek", 4000, 2000, 100, 0.005, "p1")
PREV2 = _rec(_ts(26.0), "gpt-5", "OpenRouter", 1000, 500, 0, 0.004, "p2")
PREV_RECORDS = [PREV1, PREV2]


# ---------------------------------------------------------------------------
# config.py constants
# ---------------------------------------------------------------------------

def test_config_constants_exist_and_match_spec():
    assert config.PORT == 8487
    assert config.LOG_DIR == os.path.expanduser("~/.local/share/monitok/logs")
    assert config.TIMEZONE == "Europe/Paris"
    assert config.REFRESH_SECONDS == 30
    assert config.PERIODS == ["month", "week", "day", "h3", "h1"]
    assert config.MAX_POINTS == {
        "model_stacked": 200, "secondary": 100, "sparklines": 12, "cli_timechart": 80,
    }
    assert config.DEFAULT_COLOR == "#8b949e"
    assert config.PROVIDER_PREFIX["DeepSeek"] == "DE"
    assert config.PROVIDER_PREFIX["OpenRouter"] == "OR"
    assert config.PROVIDER_PREFIX["Anthropic"] == "AN"
    assert config.PROVIDER_PREFIX["OpenAI"] == "OA"
    assert config.PROVIDER_PREFIX["Nous"] == "NO"
    assert config.MODEL_COLORS["DE-deepseek-v4-flash"] == "#f73bf7"
    assert config.MODEL_COLORS["OA-deepseek-v4-flash"] == "#d2a8ff"
    assert config.MODEL_COLORS["OR-deepseek-v4-flash"] == "#f0883e"
    assert "openrouter/*" not in config.MODEL_COLORS   # no provider wildcards
    assert "nous/*" not in config.MODEL_COLORS


# ---------------------------------------------------------------------------
# bucket() structure
# ---------------------------------------------------------------------------

def test_bucket_returns_all_periods():
    result = Aggregator(RECORDS).bucket()
    assert list(result.keys()) == ["month", "week", "day", "h3", "h1"]


def test_compute_apps_per_app_breakdown():
    """_compute_apps returns per-app totals/models/providers over the given records."""
    from monitok.aggregator import _compute_apps
    recs = [
        _rec(_ts(1), "deepseek-v4-flash", "DeepSeek", 1000, 500, 100, 0.01, "a", app="opencode"),
        _rec(_ts(1), "claude-sonnet-4", "Anthropic", 500, 250, 0, 0.02, "b", app="hermes"),
        _rec(_ts(1), "deepseek-v4-flash", "DeepSeek", 100, 50, 0, 0.001, "c", app="hermes"),
    ]
    apps = _compute_apps(recs)
    assert set(apps) == {"hermes", "opencode"}
    assert apps["opencode"]["totals"]["api_calls"] == 1
    assert apps["opencode"]["totals"]["cost"] == 0.01
    assert [m["name"] for m in apps["opencode"]["models"]] == ["DE-deepseek-v4-flash"]
    assert apps["hermes"]["totals"]["api_calls"] == 2
    assert set(apps["hermes"]["providers"]) == {"DeepSeek", "Anthropic"}
    assert {m["provider"] for m in apps["hermes"]["models"]} == {"DeepSeek", "Anthropic"}


def test_each_period_has_expected_shape():
    result = Aggregator(RECORDS).bucket()
    for period in PERIODS:
        p = result[period]
        assert set(p.keys()) == {
            "totals", "daily", "previous_daily", "models", "providers", "sparklines",
            "error_breakdown", "previous_period", "request_matrix",
            "top_requests", "apps", "activity_heatmap", "series", "rates", "stops",
        }, period
        assert set(p["totals"].keys()) == {
            "cost",
            "actual_cost", "estimated_cost", "actual_calls", "estimated_calls",
            "tokens_in", "tokens_out", "tokens_cache_hit",
            "tokens_reasoning", "reasoning_calls", "tokens_out_reporting", "tokens_cache_read", "tokens_cache_write",
            "api_calls", "errors", "error_rate", "cache_hit_rate",
            "rate_limited", "outages", "free_calls", "free_rate",
            "avg_latency", "p95_latency", "throughput_tok_s",
            "avg_prompt_tokens", "avg_request_msgs",
            "unpriced_calls",
        } | set(COST_PARTS), period
        assert isinstance(p["daily"], list), period
        assert isinstance(p["models"], list), period
        assert isinstance(p["providers"], dict), period
        assert set(p["sparklines"].keys()) == {"cost", "requests", "tokens", "cache_rate"}, period


def test_bucket_empty_records_is_safe():
    result = Aggregator([]).bucket()
    for period in PERIODS:
        t = result[period]["totals"]
        assert t == {
            "cost": 0.0,
            **dict.fromkeys(COST_PARTS, 0.0),
            "actual_cost": 0.0, "estimated_cost": 0.0,
            "actual_calls": 0, "estimated_calls": 0,
            "tokens_in": 0, "tokens_out": 0, "tokens_cache_hit": 0,
            "tokens_reasoning": 0, "reasoning_calls": 0, "tokens_out_reporting": 0, "tokens_cache_read": 0, "tokens_cache_write": 0,
            "api_calls": 0, "errors": 0, "error_rate": 0.0,
            "cache_hit_rate": 0.0,
            "rate_limited": 0, "outages": 0, "free_calls": 0, "free_rate": 0.0,
            "avg_latency": 0.0, "p95_latency": 0.0, "throughput_tok_s": 0.0,
            "avg_prompt_tokens": 0.0, "avg_request_msgs": 0.0,
            "unpriced_calls": 0,
        }, period
        assert result[period]["error_breakdown"] == {
            "by_status": {}, "by_status_class": {"4xx": 0, "5xx": 0},
            "by_provider": {}, "by_provider_status": {}, "by_app": {},
            "top_provider_app": [], "reliability": {},
        }, period


# ---------------------------------------------------------------------------
# totals match manual calculation
# ---------------------------------------------------------------------------

def test_day_totals_match_manual_calculation():
    """All 3 records are inside the 24h window.

    cost = 0.001+0.002+0.003 = 0.006
    tokens_in = 1000+2000+500 = 3500
    tokens_out = 500+1000+250 = 1750
    tokens_cache_hit = 0+300+0 = 300
    api_calls = 3
    cache_hit_rate = 300/3500
    """
    totals = Aggregator(RECORDS).bucket()["day"]["totals"]
    assert totals["cost"] == pytest.approx(0.006)
    assert totals["tokens_in"] == 3500
    assert totals["tokens_out"] == 1750
    assert totals["tokens_cache_hit"] == 300
    assert totals["api_calls"] == 3
    # rates are rounded to 4 decimals for JSON output
    assert totals["cache_hit_rate"] == pytest.approx(300 / 3500, abs=1e-4)


def test_h1_totals_include_only_recent_records():
    """Only REC3 (0.5h ago) falls inside the 1h window."""
    totals = Aggregator(RECORDS).bucket()["h1"]["totals"]
    assert totals["cost"] == pytest.approx(0.003)
    assert totals["tokens_in"] == 500
    assert totals["tokens_out"] == 250
    assert totals["tokens_cache_hit"] == 0
    assert totals["api_calls"] == 1
    assert totals["cache_hit_rate"] == 0.0


def test_cache_hit_rate_anthropic_style_bound():
    """Anthropic-style rows: prompt_tokens fresh-only, bulk in cache_read.

    Without read/write in the denominator and clamping, hit/in alone
    overshoots 100 %. _cache_hit_rate must bound to [0, 1].
    """
    from monitok.aggregator import _cache_hit_rate
    assert _cache_hit_rate(2, 0, 66322, 386302) == pytest.approx(66322 / (2 + 66322 + 386302), abs=1e-4)
    assert 0 <= _cache_hit_rate(2, 0, 66322, 386302) <= 1
    assert _cache_hit_rate(1_350_000, 12_500_000, 0, 0) == 1.0
    assert _cache_hit_rate(0, 0, 0, 0) == 0.0
    assert _cache_hit_rate(100, 50, 30, 0) == pytest.approx(80 / 130, abs=1e-4)
    assert _cache_hit_rate(100, 50, 0, 0) == pytest.approx(50 / 100, abs=1e-4)


def test_cache_hit_rate_sums_both_fields():
    """read + hit, not "read or hit": OpenAI-style hits vanish under read-wins.

    A mixed aggregate (one Anthropic row with reads, one OpenAI row with only
    cached_tokens) reported 66% of the truth because ``read or hit`` discarded
    every hit as soon as read was non-zero at the aggregate level. The parser
    collapses the duplicate a single row can carry, so summing is exact.
    """
    from monitok.aggregator import _cache_hit_rate
    # Anthropic row: 0 fresh, 100 read, write 0. OpenAI row: 200 in, 50 cached.
    assert _cache_hit_rate(200, 50, 100, 0) == pytest.approx(150 / 300, abs=1e-4)
    assert _cache_hit_rate(200, 50, 0, 0) == pytest.approx(50 / 200, abs=1e-4)
    assert _cache_hit_rate(0, 0, 1_000_000, 0) == pytest.approx(1.0, abs=1e-4)


def test_cache_hit_rate_sparklines_bound():
    """Sparkline cache_rate series is bounded via _cache_hit_rate."""
    recs = [{"ts": _ts(1), "model": "deepseek-v4-flash", "provider": "DeepSeek",
             "tokens_in": 2, "tokens_out": 0, "tokens_cache_hit": 0,
             "tokens_cache_read": 66322, "tokens_cache_write": 386302,
             "cost": 0.0, "status": 200, "latency_s": 1.0}]
    from monitok.aggregator import Aggregator
    spark = Aggregator(recs).bucket()["day"]["sparklines"]
    assert len(spark["cache_rate"]) == 1
    assert 0 <= spark["cache_rate"][0] <= 1


def test_cache_hit_rate_previous_period_bound():
    """previous_period.cache_hit_rate is bounded to [0, 1]."""
    from monitok.aggregator import Aggregator
    recs = [{"ts": _ts(30), "model": "deepseek-v4-flash", "provider": "DeepSeek",
             "tokens_in": 2, "tokens_out": 0, "tokens_cache_hit": 0,
             "tokens_cache_read": 66322, "tokens_cache_write": 386302,
             "cost": 0.0, "status": 200, "latency_s": 1.0}]
    day = Aggregator(recs).bucket()["day"]
    assert 0 <= day["previous_period"]["cache_hit_rate"] <= 1


def test_h3_totals_include_all_records():
    """All 3 records (2.5h, 1.5h, 0.5h ago) fall inside the 3h window."""
    totals = Aggregator(RECORDS).bucket()["h3"]["totals"]
    assert totals["api_calls"] == 3
    assert totals["cost"] == pytest.approx(0.006)


# ---------------------------------------------------------------------------
# model names are provider-prefixed
# ---------------------------------------------------------------------------

def test_model_names_prefixed_per_provider():
    models = Aggregator(RECORDS).bucket()["day"]["models"]
    names = {m["name"] for m in models}
    assert names == {"DE-deepseek-v4-flash", "AN-claude-sonnet-4"}


def test_models_breakdown_values():
    models = {m["name"]: m for m in Aggregator(RECORDS).bucket()["day"]["models"]}
    de = models["DE-deepseek-v4-flash"]
    assert de["cost"] == pytest.approx(0.003)
    assert de["tokens"] == 4500          # 3000 in + 1500 out
    assert de["tokens_in"] == 3000
    assert de["tokens_out"] == 1500
    assert de["tokens_cache_hit"] == 300
    assert de["api_calls"] == 2
    assert de["provider"] == "DeepSeek"
    assert de["source"] == "mitm"
    an = models["AN-claude-sonnet-4"]
    assert an["cost"] == pytest.approx(0.003)
    assert an["tokens"] == 750
    assert an["api_calls"] == 1
    assert an["provider"] == "Anthropic"


def test_unknown_provider_falls_back_to_uppercase_prefix():
    rec = _rec(_ts(0.1), "owl-alpha", "HuggingFace", 10, 10, 0, 0.0001, "x")
    models = Aggregator([rec]).bucket()["day"]["models"]
    assert models[0]["name"] == "HU-owl-alpha"


def test_providers_breakdown():
    providers = Aggregator(RECORDS).bucket()["day"]["providers"]
    assert set(providers.keys()) == {"DeepSeek", "Anthropic"}
    assert providers["DeepSeek"]["cost"] == pytest.approx(0.003)
    assert providers["DeepSeek"]["tokens"] == 4500
    assert providers["DeepSeek"]["api_calls"] == 2
    assert providers["Anthropic"]["cost"] == pytest.approx(0.003)
    assert providers["Anthropic"]["tokens"] == 750
    assert providers["Anthropic"]["api_calls"] == 1


# ---------------------------------------------------------------------------
# daily[] timeline
# ---------------------------------------------------------------------------

def test_daily_entries_have_expected_shape_and_sum_to_totals():
    day = Aggregator(RECORDS).bucket()["day"]
    assert len(day["daily"]) >= 95  # ~97 fifteen-minute slots over 24h (day default 15m)
    total_cost = 0.0
    total_calls = 0
    for entry in day["daily"]:
        assert set(entry.keys()) == {
            "ts", "cost",
            "actual_cost", "estimated_cost", "actual_calls", "estimated_calls", "unpriced_calls",
            "tokens_in", "tokens_out", "tokens_cache_hit",
            "tokens_reasoning", "tokens_cache_read", "tokens_cache_write",
            "api_calls", "errors", "errors_4xx", "errors_5xx", "models",
            "rate_limited", "outages", "free_calls",
            "avg_latency", "latency_sum_s", "latency_count",
            "throughput_tok_s", "throughput_sum_tok_s", "throughput_count",
            "avg_prompt_tokens", "avg_request_msgs",
        } | set(COST_PARTS)
        total_cost += entry["cost"]
        total_calls += entry["api_calls"]
    assert total_cost == pytest.approx(day["totals"]["cost"])
    assert total_calls == day["totals"]["api_calls"]


def test_daily_nonempty_entry_has_model_breakdown():
    day = Aggregator(RECORDS).bucket()["day"]
    populated = [e for e in day["daily"] if e["api_calls"] > 0]
    assert len(populated) == 3
    names = {m["name"] for e in populated for m in e["models"]}
    assert names == {"DE-deepseek-v4-flash", "AN-claude-sonnet-4"}


# ---------------------------------------------------------------------------
# sparklines
# ---------------------------------------------------------------------------

def test_sparklines_have_12_point_shape_and_cover_totals():
    day = Aggregator(RECORDS).bucket()["day"]
    sp = day["sparklines"]
    assert set(sp.keys()) == {"cost", "requests", "tokens", "cache_rate"}
    for series in sp.values():
        assert len(series) <= 12
    # Fewer than 12 non-empty buckets -> all buckets sampled
    assert sum(sp["cost"]) == pytest.approx(day["totals"]["cost"])
    assert sum(sp["requests"]) == day["totals"]["api_calls"]
    assert sum(sp["tokens"]) == day["totals"]["tokens_in"]  # input-only KPI series
    assert max(sp["cache_rate"]) == pytest.approx(300 / 2000)  # REC2's bucket


# ---------------------------------------------------------------------------
# previous_period
# ---------------------------------------------------------------------------

def test_previous_period_counts_only_previous_window_records():
    agg = Aggregator(RECORDS + PREV_RECORDS)
    day = agg.bucket()["day"]
    # Previous 24h window: PREV1 (30h ago) + PREV2 (26h ago) only
    prev = day["previous_period"]
    assert prev["total_cost"] == pytest.approx(0.005 + 0.004)
    assert prev["total_tokens"] == (4000 + 2000) + (1000 + 500)
    assert prev["api_calls"] == 2
    assert prev["cache_hit_rate"] == pytest.approx(100 / 5000)
    # ...and they are excluded from the current window's totals
    assert day["totals"]["cost"] == pytest.approx(0.006)
    assert day["totals"]["api_calls"] == 3
    model_names = {m["name"] for m in day["models"]}
    assert model_names == {"DE-deepseek-v4-flash", "AN-claude-sonnet-4"}


# ---------------------------------------------------------------------------
# incremental processing (module-level store pattern)
# ---------------------------------------------------------------------------

def test_incremental_bucket_accumulates():
    agg = Aggregator()  # module-level store
    result1 = agg.bucket([REC1])
    assert result1["day"]["totals"]["api_calls"] == 1
    result2 = agg.bucket([REC2, REC3])
    assert result2["day"]["totals"]["api_calls"] == 3
    assert result2["day"]["totals"]["cost"] == pytest.approx(0.006)


def test_incremental_instance_store_isolated():
    agg = Aggregator(RECORDS)
    first = agg.bucket()
    second = agg.bucket()
    # Recomputation must be stable: no double counting within one instance
    assert second["day"]["totals"]["api_calls"] == first["day"]["totals"]["api_calls"] == 3


# ---------------------------------------------------------------------------
# error monitoring (status >= 400)
# ---------------------------------------------------------------------------

def test_error_totals_and_rate_count_status_gte_400():
    err_recs = [
        _rec(_ts(2.0), "deepseek-v4-flash", "DeepSeek", 100, 0, 0, 0.001, "a", status=503),
        _rec(_ts(1.0), "deepseek-v4-flash", "DeepSeek", 100, 0, 0, 0.001, "b", status=401),
        _rec(_ts(0.5), "claude-sonnet-4", "Anthropic", 100, 0, 0, 0.001, "c", status=200),
    ]
    totals = Aggregator(err_recs).bucket()["day"]["totals"]
    assert totals["api_calls"] == 3
    assert totals["errors"] == 2          # 503 + 401, not the 200
    assert totals["error_rate"] == pytest.approx(2 / 3, abs=1e-4)
    # model-level split
    models = {m["name"]: m for m in Aggregator(err_recs).bucket()["day"]["models"]}
    de = models["DE-deepseek-v4-flash"]
    assert de["errors"] == 2
    assert de["errors_4xx"] == 1          # 401
    assert de["errors_5xx"] == 1          # 503


def test_error_breakdown_by_status_and_provider_app():
    first_ts, last_ts = _ts(2.0), _ts(1.0)
    err_recs = [
        _rec(first_ts, "deepseek-v4-flash", "DeepSeek", 100, 0, 0, 0.001, "a", status=503, app="hermes"),
        _rec(last_ts, "deepseek-v4-flash", "DeepSeek", 100, 0, 0, 0.001, "b", status=503, app="hermes"),
        _rec(_ts(0.75), "deepseek-v4-flash", "DeepSeek", 100, 0, 0, 0.001, "d", status=200, app="hermes"),
        _rec(_ts(0.5), "claude-sonnet-4", "Anthropic", 100, 0, 0, 0.001, "c", status=401, app="code"),
    ]
    eb = Aggregator(err_recs).bucket()["day"]["error_breakdown"]
    assert eb["by_status"].get(503) == 2
    assert eb["by_status"].get(401) == 1
    assert eb["by_status_class"] == {"4xx": 1, "5xx": 2}
    assert eb["by_provider"].get("DeepSeek") == 2
    assert eb["top_provider_app"][0] == {
        "provider": "DeepSeek", "app": "hermes", "model": "DE-deepseek-v4-flash", "status": 503, "count": 2,
        "pair_calls": 3, "pair_rate": pytest.approx(2 / 3, abs=1e-4),
        "first_ts": first_ts, "last_ts": last_ts,
    }


def test_error_breakdown_splits_one_app_and_provider_by_model():
    recs = [
        _rec(_ts(3.0), "deepseek-v4-flash", "DeepSeek", 100, 0, 0, 0.001, "a", status=429, app="hermes"),
        _rec(_ts(2.5), "deepseek-v4-flash", "DeepSeek", 100, 0, 0, 0.001, "b", status=200, app="hermes"),
        _rec(_ts(2.0), "deepseek-v4-pro", "DeepSeek", 100, 0, 0, 0.001, "c", status=429, app="hermes"),
        _rec(_ts(1.5), "deepseek-v4-pro", "DeepSeek", 100, 0, 0, 0.001, "d", status=429, app="hermes"),
        _rec(_ts(1.0), "deepseek-v4-pro", "DeepSeek", 100, 0, 0, 0.001, "e", status=200, app="hermes"),
        _rec(_ts(0.5), "deepseek-v4-pro", "DeepSeek", 100, 0, 0, 0.001, "f", status=200, app="hermes"),
    ]
    rows = Aggregator(recs).bucket()["day"]["error_breakdown"]["top_provider_app"]
    assert [(r["model"], r["status"], r["count"], r["pair_calls"]) for r in rows] == [
        ("DE-deepseek-v4-pro", 429, 2, 4),
        ("DE-deepseek-v4-flash", 429, 1, 2),
    ]
    assert rows[0]["pair_rate"] == pytest.approx(0.5) and rows[1]["pair_rate"] == pytest.approx(0.5)


def test_empty_status_is_not_an_error():
    rec = _rec(_ts(1.0), "deepseek-v4-flash", "DeepSeek", 100, 0, 0, 0.001, "a")
    totals = Aggregator([rec]).bucket()["day"]["totals"]
    assert totals["errors"] == 0
    assert totals["error_rate"] == 0.0


# ---------------------------------------------------------------------------
# extended metrics: latency / throughput / rate limits / outages / free calls
# ---------------------------------------------------------------------------

def test_totals_extended_metrics():
    """429 -> rate_limited, 503 -> outages, unverified zero-cost -> not free; latency/p95/
    throughput/request-size averages hand-computed."""
    recs = [
        _rec(_ts(2.0), "deepseek-v4-flash", "DeepSeek", 1000, 200, 0, 0.001, "a", latency=2.0, msgs=3),
        _rec(_ts(1.0), "deepseek-v4-flash", "DeepSeek", 1000, 400, 0, 0.0, "b", latency=8.0, msgs=5),
        _rec(_ts(0.5), "claude-sonnet-4", "Anthropic", 500, 100, 0, 0.003, "c", latency=4.0, msgs=1, status=429),
        _rec(_ts(0.2), "claude-sonnet-4", "Anthropic", 500, 0, 0, 0.0, "d", latency=1.0, msgs=0, status=503),
    ]
    t = Aggregator(recs).bucket()["day"]["totals"]
    assert t["rate_limited"] == 1          # one 429
    assert t["outages"] == 1               # one 503
    assert t["free_calls"] == 0            # zero observed cost does not prove a free tariff
    assert t["free_rate"] == 0.0
    assert t["avg_latency"] == pytest.approx((2 + 8 + 4 + 1) / 4, abs=1e-4)
    assert t["p95_latency"] == pytest.approx(8.0, abs=1e-4)  # sorted[3] of 4
    # throughput only over successful calls with output + time:
    #   rec1 200/2=100, rec2 400/8=50 (rec3 429 & rec4 503 excluded) -> 75
    assert t["throughput_tok_s"] == pytest.approx((100 + 50) / 2, abs=1e-2)
    assert t["avg_prompt_tokens"] == pytest.approx((1000 + 1000 + 500 + 500) / 4, abs=1e-2)
    assert t["avg_request_msgs"] == pytest.approx((3 + 5 + 1 + 0) / 4, abs=1e-2)
    # the 429/503 rows are still errors (ties into the existing error path)
    assert t["errors"] == 2


def test_daily_bucket_extended_metrics():
    """Two records in the same 5-min bucket aggregate their raw accumulators
    and expose the derived averages."""
    # Align both timestamps to the SAME 5-min bucket floor: any wall-clock
    # second lands inside a bucket, so records at floor+1s / floor+19s can
    # never straddle a boundary (the previous 18s-apart-from-now version
    # still flaked when now-2.005h had seconds 00-17).
    now = datetime.now(timezone.utc)
    floor_minute = (now - timedelta(hours=2)).replace(second=0, microsecond=0)
    floor = floor_minute.replace(minute=floor_minute.minute - floor_minute.minute % 5)
    ts1 = (floor + timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    ts2 = (floor + timedelta(seconds=19)).strftime("%Y-%m-%dT%H:%M:%SZ")
    recs = [
        _rec(ts1, "deepseek-v4-flash", "DeepSeek", 1000, 200, 0, 0.0, "a", latency=2.0, msgs=3),
        _rec(ts2, "deepseek-v4-flash", "DeepSeek", 1000, 400, 0, 0.001, "b", latency=6.0, msgs=5, status=503),
    ]
    day = Aggregator(recs).bucket()["day"]
    populated = [e for e in day["daily"] if e["api_calls"] > 0]
    assert len(populated) == 1
    b = populated[0]
    assert b["rate_limited"] == 0
    assert b["outages"] == 1
    assert b["free_calls"] == 0            # estimated zero without a known free rate is not proof
    assert b["avg_latency"] == pytest.approx(4.0, abs=1e-4)   # (2+6)/2
    assert b["latency_sum_s"] == pytest.approx(8.0, abs=1e-4)
    assert b["latency_count"] == 2
    assert b["avg_prompt_tokens"] == pytest.approx(1000.0, abs=1e-2)
    assert b["avg_request_msgs"] == pytest.approx(4.0, abs=1e-2)  # (3+5)/2


def test_models_carry_extended_metrics():
    recs = [
        _rec(_ts(2.0), "deepseek-v4-flash", "DeepSeek", 1000, 200, 0, 0.001, "a", latency=2.0, msgs=3),
        _rec(_ts(1.0), "deepseek-v4-flash", "DeepSeek", 1000, 400, 0, 0.0, "b", latency=8.0, msgs=5, status=429),
    ]
    models = {m["name"]: m for m in Aggregator(recs).bucket()["day"]["models"]}
    de = models["DE-deepseek-v4-flash"]
    assert de["rate_limited"] == 1
    assert de["outages"] == 0
    assert de["free_calls"] == 0
    assert de["avg_latency"] == pytest.approx(5.0, abs=1e-4)   # (2+8)/2
    # the 429 record is excluded from throughput (no successful completion):
    #   only rec1 200/2=100 -> 100
    assert de["throughput_tok_s"] == pytest.approx(100.0, abs=1e-2)
    assert de["avg_prompt_tokens"] == pytest.approx(1000.0, abs=1e-2)
    assert de["avg_request_msgs"] == pytest.approx(4.0, abs=1e-2)
    # raw accumulators must not leak into the public model entry
    assert "latency_sum_s" not in de
    assert "throughput_sum_tok_s" not in de
    assert "msgs_sum" not in de


def test_providers_carry_extended_metrics():
    recs = [
        _rec(_ts(2.0), "deepseek-v4-flash", "DeepSeek", 1000, 200, 0, 0.001, "a", latency=2.0, msgs=3, status=503),
        _rec(_ts(1.0), "claude-sonnet-4", "Anthropic", 500, 100, 0, 0.0, "c", latency=4.0, msgs=1, status=429),
    ]
    p = Aggregator(recs).bucket()["day"]["providers"]
    assert p["DeepSeek"]["outages"] == 1
    assert p["DeepSeek"]["rate_limited"] == 0
    assert p["DeepSeek"]["avg_latency"] == pytest.approx(2.0, abs=1e-4)
    assert p["Anthropic"]["rate_limited"] == 1
    assert p["Anthropic"]["free_calls"] == 0
    assert p["Anthropic"]["avg_request_msgs"] == pytest.approx(1.0, abs=1e-2)
    assert "latency_sum_s" not in p["DeepSeek"]


def test_previous_period_carries_extended_metrics():
    recs = [
        # current window (so the non-empty path runs)
        _rec(_ts(2.0), "deepseek-v4-flash", "DeepSeek", 100, 0, 0, 0.001, "c1", latency=2.0, msgs=1),
        # previous window
        _rec(_ts(30.0), "deepseek-v4-flash", "DeepSeek", 1000, 0, 0, 0.0, "p1", latency=3.0, msgs=2, status=429),
        _rec(_ts(26.0), "gpt-5", "OpenRouter", 1000, 0, 0, 0.004, "p2", latency=5.0, msgs=4),
    ]
    prev = Aggregator(recs).bucket()["day"]["previous_period"]
    assert prev["rate_limited"] == 1
    assert prev["outages"] == 0
    assert prev["free_calls"] == 0
    assert prev["avg_latency"] == pytest.approx(4.0, abs=1e-4)
    # KPI baselines for /scope (Avg prompt, Throughput, Estimated spend tiles)
    assert prev["avg_prompt_tokens"] == pytest.approx(1000.0)
    assert "throughput_tok_s" in prev
    assert prev["estimated_cost"] == pytest.approx(0.004)  # legacy missing label counts as estimated


# ---------------------------------------------------------------------------
# model colors
# ---------------------------------------------------------------------------

from monitok.config import COLOR_PALETTE, color_index


def test_model_color_resolution():
    assert _model_color("DeepSeek", "deepseek-v4-flash") == "#f73bf7"   # prefixed exact match
    assert _model_color("DeepSeek", "deepseek-v4-pro") == "#58a6ff"     # prefixed exact match
    assert _model_color("OpenAI", "deepseek-v4-flash") == "#d2a8ff"     # OA ≠ DE pink
    # Unknown model → deterministic COLOR_PALETTE slot keyed on the PREFIXED
    # name (not DEFAULT_COLOR, not a provider-wide wildcard)
    assert _model_color("Anthropic", "claude-sonnet-4") in COLOR_PALETTE
    assert _model_color("Anthropic", "claude-sonnet-4") == COLOR_PALETTE[color_index("AN-claude-sonnet-4")]
    # Unlisted models of the same provider spread across the palette — they
    # must NOT all collapse onto one provider color (old wildcard behaviour)
    or_models = {"kimi-k3", "minimax-m3", "glm-5.2", "gemini-3-flash-preview"}
    or_colors = {_model_color("OpenRouter", m) for m in or_models}
    assert len(or_colors) >= 3


def test_model_color_distinct_per_provider():
    # Same bare model served by different providers gets distinct colors —
    # the deepseek-v4-flash family (DeepSeek vs OpenRouter vs Nous vs OpenAI).
    de = _model_color("DeepSeek", "deepseek-v4-flash")
    or_ = _model_color("OpenRouter", "deepseek-v4-flash")
    no_ = _model_color("Nous", "deepseek/deepseek-v4-flash-0731")
    oa_ = _model_color("OpenAI", "deepseek-v4-flash")
    assert len({de, or_, no_, oa_}) == 4
    assert de == "#f73bf7"          # user palette: DeepSeek direct
    assert or_ == "#f0883e"         # user palette: OpenRouter
    assert no_ == "#007c00"         # user palette: Nous
    assert oa_ == "#d2a8ff"         # OpenAI — no longer pink like DeepSeek


def test_color_index_deterministic():
    assert color_index("deepseek-v4-flash") == color_index("deepseek-v4-flash")
    assert isinstance(color_index("x"), int)
    assert 0 <= color_index("x") < len(COLOR_PALETTE)


# ---------------------------------------------------------------------------
# capture-metrics chain 01/02/03 + 05 migration
# ---------------------------------------------------------------------------

def test_totals_carry_reasoning_cache_split():
    """01/02: totals sum reasoning + cache read/write; legacy hit untouched."""
    recs = [
        _rec(_ts(2.0), "m1", "DeepSeek", 1000, 200, 50, 0.001, "a",
             reasoning=300, cache_read=40, cache_write=10),
        _rec(_ts(1.0), "m1", "DeepSeek", 500, 100, 0, 0.002, "b"),
    ]
    t = Aggregator(recs).bucket()["day"]["totals"]
    assert t["tokens_reasoning"] == 300
    assert t["tokens_cache_read"] == 40
    assert t["tokens_cache_write"] == 10
    assert t["tokens_cache_hit"] == 50  # legacy roll-up unchanged


def test_models_carry_reasoning_cache_split():
    recs = [
        _rec(_ts(1.0), "m1", "DeepSeek", 1000, 200, 0, 0.001, "a",
             reasoning=300, cache_read=40, cache_write=10),
    ]
    (m,) = Aggregator(recs).bucket()["day"]["models"]
    assert m["tokens_reasoning"] == 300
    assert m["tokens_cache_read"] == 40
    assert m["tokens_cache_write"] == 10


def test_request_matrix_uses_key_fingerprint():
    """03: key_fp replaces the '--' placeholder; missing fp stays '--'."""
    recs = [
        _rec(_ts(2.0), "m1", "DeepSeek", 100, 10, 0, 0.001, "a", key_fp="abc123def4567890"),
        _rec(_ts(1.0), "m1", "DeepSeek", 100, 10, 0, 0.002, "b", key_fp="abc123def4567890"),
        _rec(_ts(0.5), "m1", "DeepSeek", 100, 10, 0, 0.004, "c"),  # old: no fp
    ]
    matrix = Aggregator(recs).bucket()["day"]["request_matrix"]
    by_key = {r["api_key"]: r for r in matrix}
    assert set(by_key) == {"abc123def4567890", "--"}
    assert by_key["abc123def4567890"]["requests"] == 2
    assert by_key["abc123def4567890"]["cost"] == pytest.approx(0.003)
    assert by_key["abc123def4567890"]["tokens_in"] == 200
    assert by_key["--"]["requests"] == 1


def test_mixed_legacy_records_without_new_keys():
    """05: records lacking the new keys entirely aggregate safely (no crash,
    no phantom tokens/costs)."""
    legacy = {
        "ts": _ts(1.0), "model": "m1", "provider": "DeepSeek", "source": "mitm",
        "tokens_in": 100, "tokens_out": 10, "tokens_cache_hit": 5,
        "cost": 0.001, "session_id": "x", "status": 200, "app": "",
        "latency_s": 1.0, "request_msgs": 1,
    }
    new = _rec(_ts(0.5), "m1", "DeepSeek", 200, 20, 0, 0.002, "y",
               reasoning=50, cache_read=60, cache_write=7, key_fp="ff00")
    day = Aggregator([legacy, new]).bucket()["day"]
    assert day["totals"]["tokens_reasoning"] == 50
    assert day["totals"]["tokens_cache_read"] == 60
    assert day["totals"]["tokens_cache_write"] == 7
    assert day["totals"]["tokens_cache_hit"] == 5
    assert day["totals"]["cost"] == pytest.approx(0.003)
    assert {r["api_key"] for r in day["request_matrix"]} == {"--", "ff00"}


def test_full_path_record_dict_to_matrix():
    """01/02/03 full path at aggregator level: synthetic addon-shaped record
    (as parser_mitm._to_record would emit) aggregates into totals + matrix."""
    from monitok.parser_mitm import _to_record
    raw = {
        "ts": "2026-08-04T16:26:03+00:00", "provider": "anthropic",
        "model": "claude-sonnet-4", "prompt_tokens": 1200,
        "completion_tokens": 42, "cached_tokens": 800,
        "reasoning_tokens": 0, "cache_read_input_tokens": 800,
        "cache_creation_input_tokens": 100, "key_fp": "beefbeefbeefbeef",
        "total_cost_usd": 0.003, "status": 200, "app": "opencode",
        "latency_s": 2.0, "request_msgs": 3, "prompt_preview": "hi",
    }
    rec = _to_record(raw)
    assert rec is not None
    assert rec["tokens_cache_read"] == 800
    assert rec["tokens_cache_write"] == 100
    assert rec["key_fp"] == "beefbeefbeefbeef"
    fresh = {**rec, "ts": _ts(0.5)}  # inside the day window
    day = Aggregator([fresh]).bucket()["day"]
    assert day["totals"]["tokens_cache_read"] == 800
    assert day["totals"]["tokens_cache_write"] == 100
    # cached_tokens == cache_read_input_tokens on this row (the addon's roll-up
    # duplicates the split field): collapsed, so read alone carries the hit.
    assert day["totals"]["tokens_cache_hit"] == 0
    assert day["request_matrix"][0]["api_key"] == "beefbeefbeefbeef"


def test_request_matrix_carries_latency_sum():
    """request_matrix cells accumulate latency_sum so the GUI app-audit can
    recompute per-app avg latency after client-side filtering."""
    recs = [
        _rec(_ts(0.5), "m", "DeepSeek", 10, 5, 0, 0.001, "a", latency=2.0),
        _rec(_ts(0.4), "m", "DeepSeek", 10, 5, 0, 0.001, "b", latency=4.0),
    ]
    matrix = Aggregator(recs).bucket()["day"]["request_matrix"]
    assert len(matrix) == 1
    assert matrix[0]["latency_sum"] == pytest.approx(6.0)
    assert matrix[0]["latency_sum"] / matrix[0]["requests"] == pytest.approx(3.0)


def test_request_matrix_cost_matches_models():
    """Matrix cell costs must equal models[] costs exactly.

    The matrix used to round cost to 4dp on every record, drifting away
    from models[] (which rounds once): e.g. 0.3835 vs 0.3840 for the same
    model, making the pulse $/req-by-app chart disagree with the ledger.
    """
    recs = [
        _rec(_ts(0.01 * i + 0.1), "m", "DeepSeek", 1000, 100, 0, 0.00093, f"s{i}", app="a")
        for i in range(200)
    ]
    day = Aggregator(recs).bucket()["day"]
    (cell,) = [r for r in day["request_matrix"] if r["model"] == "m"]
    (model,) = [m for m in day["models"] if m["name"] == "DE-m"]
    assert cell["requests"] == model["api_calls"] == 200
    assert cell["cost"] == model["cost"] == pytest.approx(200 * 0.00093, abs=1e-4)
    assert cell["cost"] / cell["requests"] == pytest.approx(
        model["cost"] / model["api_calls"]
    )


def test_cost_page_metrics_top_requests_no_fictional_money():
    """Cost page backend: top_requests (cost desc, zero-cost excluded);
    totals/models/providers carry no cache_savings or waste_cost."""
    recs = [
        _rec(_ts(2), "deepseek-v4-flash", "DeepSeek", 2_000_000, 1000,
             1_000_000, 0.14, "s1", status=200, app="hermes"),
        _rec(_ts(1), "deepseek-v4-flash", "DeepSeek", 1000, 500,
             0, 0.05, "s2", status=500, app="hermes"),
        _rec(_ts(0.5), "qwen/qwen3.7-flash", "OpenRouter", 1000, 500,
             0, 0.0, "s3", status=200),
    ]
    day = Aggregator(recs).bucket()["day"]
    t = day["totals"]
    assert "cache_savings" not in t
    assert "waste_cost" not in t
    top = day["top_requests"]
    assert len(top) == 2  # zero-cost row excluded
    assert top[0]["model"] == "deepseek-v4-flash"
    assert top[0]["cost"] == pytest.approx(0.14)
    assert top[1]["status"] == 500
    assert top[0]["app"] == "hermes"
    by_name = {m["name"]: m for m in day["models"]}
    assert "cache_savings" not in by_name["DE-deepseek-v4-flash"]
    assert "waste_cost" not in by_name["DE-deepseek-v4-flash"]
    assert "cache_savings" not in day["providers"]["DeepSeek"]


def test_daily_bucket_errors_4xx_5xx_summing():
    """Daily buckets carry errors_4xx and errors_5xx split at the bucket level."""
    recs = [
        _rec(_ts(0.1), "m", "P", 10, 5, 0, 0.001, "a", status=401, app="app1"),
        _rec(_ts(0.1), "m", "P", 10, 5, 0, 0.001, "b", status=403, app="app1"),
        _rec(_ts(0.1), "m", "P", 10, 5, 0, 0.001, "c", status=500, app="app1"),
        _rec(_ts(0.1), "m", "P", 10, 5, 0, 0.001, "d", status=502, app="app1"),
        _rec(_ts(0.1), "m", "P", 10, 5, 0, 0.001, "e", status=200, app="app1"),
    ]
    day = Aggregator(recs).bucket()["day"]
    daily_entries = [b for b in day["daily"] if b["api_calls"] > 0]
    assert len(daily_entries) >= 1
    bucket = daily_entries[0]
    assert bucket["errors"] == 4
    assert bucket["errors_4xx"] == 2
    assert bucket["errors_5xx"] == 2


def test_classify_reliability_ok():
    """_classify_reliability returns 'ok' when records have no errors."""
    from monitok.aggregator import _classify_reliability

    recs = [
        _rec(_ts(1), "m", "P", 10, 5, 0, 0.001, "a", status=200),
        _rec(_ts(0.5), "m", "P", 10, 5, 0, 0.001, "b", status=200),
    ]
    assert _classify_reliability(recs) == "ok"


def test_classify_reliability_flaky():
    """_classify_reliability returns 'flaky' when errors exist but recovery follows."""
    from monitok.aggregator import _classify_reliability

    recs = [
        _rec(_ts(2), "m", "P", 10, 5, 0, 0.001, "a", status=500),
        _rec(_ts(1.5), "m", "P", 10, 5, 0, 0.001, "b", status=200),
    ]
    assert _classify_reliability(recs) == "flaky"


def test_classify_reliability_down():
    """_classify_reliability returns 'down' when errors exist with no recovery after."""
    from monitok.aggregator import _classify_reliability

    recs = [
        _rec(_ts(2), "m", "P", 10, 5, 0, 0.001, "a", status=200),
        _rec(_ts(1), "m", "P", 10, 5, 0, 0.001, "b", status=500),
        _rec(_ts(0.5), "m", "P", 10, 5, 0, 0.001, "c", status=503),
    ]
    assert _classify_reliability(recs) == "down"


def test_error_breakdown_includes_reliability():
    """error_breakdown return dict includes reliability key with provider|app mapping."""
    recs = [
        _rec(_ts(1), "m", "P", 10, 5, 0, 0.001, "a", status=200, app="app1"),
        _rec(_ts(0.5), "m", "P", 10, 5, 0, 0.001, "b", status=200, app="app2"),
    ]
    day = Aggregator(recs).bucket()["day"]
    eb = day["error_breakdown"]
    assert "reliability" in eb
    # No errors in these records, so both should be "ok"
    assert eb["reliability"]["P|app1"] == "ok"
    assert eb["reliability"]["P|app2"] == "ok"


def test_error_breakdown_reliability_down_case():
    """Reliability correctly identifies down status in error breakdown."""
    recs = [
        _rec(_ts(2), "m1", "DeepSeek", 10, 5, 0, 0.001, "a", status=200, app="app1"),
        _rec(_ts(1.5), "m1", "DeepSeek", 10, 5, 0, 0.001, "b", status=500, app="app1"),
        _rec(_ts(1), "m1", "DeepSeek", 10, 5, 0, 0.001, "c", status=502, app="app1"),
    ]
    day = Aggregator(recs).bucket()["day"]
    assert day["error_breakdown"]["reliability"]["DeepSeek|app1"] == "down"


def test_compute_activity_heatmap_returns_7x24_matrix():
    """Activity heatmap is a 7x24 matrix indexed by [weekday][hour], Paris tz."""
    from monitok.aggregator import _compute_activity_heatmap

    # Monday 2026-09-07 10:00 UTC = 12:00 Paris (CEST, UTC+2 in September).
    records = [{"ts": "2026-09-07T10:00:00Z"}]
    heatmap = _compute_activity_heatmap(records)
    assert len(heatmap) == 7
    assert all(len(row) == 24 for row in heatmap)
    assert heatmap[0][12] == 1  # Monday, hour 12 Paris


def test_compute_activity_heatmap_empty_records():
    from monitok.aggregator import _compute_activity_heatmap

    heatmap = _compute_activity_heatmap([])
    assert len(heatmap) == 7
    assert all(all(cell == 0 for cell in row) for row in heatmap)


def test_compute_models_includes_context_length():
    """_compute_models() output includes context_length field per entry."""
    from monitok.aggregator import _compute_models
    import monitok.autopricing as ap

    original_context_for = ap.context_for
    ap.context_for = lambda model: 4096 if model == "test-model" else None
    try:
        records = [
            {"ts": "2026-09-01T10:00:00Z", "model": "test-model", "provider": "test",
             "app": "test", "tokens_in": 100, "tokens_out": 50,
             "cost": 1.0, "status": 200, "latency_s": 1.0},
        ]
        models = _compute_models(records)
        model_entry = next(m for m in models if m["name"].endswith("test-model"))
        assert model_entry["context_length"] == 4096
    finally:
        ap.context_for = original_context_for


def test_compute_models_context_length_null_when_unknown():
    from monitok.aggregator import _compute_models

    records = [
        {"ts": "2026-09-01T10:00:00Z", "model": "unknown-model-xyz", "provider": "test",
         "app": "test", "tokens_in": 100, "tokens_out": 50,
         "cost": 1.0, "status": 200, "latency_s": 1.0},
    ]
    models = _compute_models(records)
    assert models[0]["context_length"] is None


def test_classify_reliability_only_considers_recent_window():
    """A stale error from long ago (outside RELIABILITY_WINDOW) must not
    keep marking a pair "flaky" forever once enough clean calls follow."""
    from monitok.aggregator import _classify_reliability, RELIABILITY_WINDOW

    records = [{"ts": _ts(100 - i), "status": 200} for i in range(RELIABILITY_WINDOW)]
    records.insert(0, {"ts": _ts(1000), "status": 500})  # ancient error, way outside window
    assert _classify_reliability(records) == "ok"


def test_compute_models_incomplete_calls():
    # Status 200 + tin>0 + tout==0 counts as incomplete; errors and
    # zero-input rows do not.
    recs = [
        {"ts": "2026-09-05T10:00:00", "model": "m1", "provider": "OpenAI",
         "status": 200, "tokens_in": 50, "tokens_out": 0, "cost": 0.0, "latency_s": 1.0},
        {"ts": "2026-09-05T10:01:00", "model": "m1", "provider": "OpenAI",
         "status": 200, "tokens_in": 50, "tokens_out": 10, "cost": 0.001, "latency_s": 1.0},
        {"ts": "2026-09-05T10:02:00", "model": "m1", "provider": "OpenAI",
         "status": 500, "tokens_in": 50, "tokens_out": 0, "cost": 0.0, "latency_s": 1.0},
        {"ts": "2026-09-05T10:03:00", "model": "m1", "provider": "OpenAI",
         "status": 200, "tokens_in": 0, "tokens_out": 0, "cost": 0.0, "latency_s": 0.5},
    ]
    (m,) = [m for m in _compute_models(recs) if m["name"].endswith("m1")]
    assert m["api_calls"] == 4
    assert m["incomplete_calls"] == 1
    assert m["incomplete_rate"] == 0.25


def test_compute_models_opencode_out_per_mtok_non_null():
    """Opencode-billed models must have non-null out_per_mtok
    via rate_for (which walks _resolve_price), not the bare
    price_for that ignores the provider argument."""
    from monitok.aggregator import _compute_models
    from monitok.pricing import rate_for

    recs = [
        {"ts": _ts(1), "model": "omen-alpha", "provider": "opencode",
         "status": 200, "tokens_in": 1000, "tokens_out": 500,
         "cost": 0.0, "latency_s": 1.0, "tokens_cache_hit": 0,
         "tokens_cache_read": 0, "tokens_cache_write": 0},
    ]
    models = _compute_models(recs)
    m = next(mm for mm in models if mm["name"].endswith("omen-alpha"))
    assert m["out_per_mtok"] is not None
    assert m["out_per_mtok"] == rate_for("omen-alpha", "opencode")[1]


def test_compute_models_price_source_and_out_per_mtok_consistent():
    """price_source in ('fixed', 'autopriced') implies out_per_mtok is not None.
    price_source == 'unknown' implies out_per_mtok is None."""
    from monitok.aggregator import _compute_models

    recs = [
        {"ts": _ts(1), "model": "omen-alpha", "provider": "opencode",
         "status": 200, "tokens_in": 1000, "tokens_out": 500,
         "cost": 0.0, "latency_s": 1.0, "tokens_cache_hit": 0,
         "tokens_cache_read": 0, "tokens_cache_write": 0},
    ]
    models = _compute_models(recs)
    m = next(mm for mm in models if mm["name"].endswith("omen-alpha"))
    assert m["price_source"] in ("fixed", "autopriced")
    assert m["out_per_mtok"] is not None
    from monitok.pricing import rate_for
    assert m["cache_read_per_mtok"] == rate_for("omen-alpha", "opencode")[2]
    assert m["cache_write_per_mtok"] == rate_for("omen-alpha", "opencode")[3]

    recs2 = [
        {"ts": _ts(1), "model": "some-unknown-xyz", "provider": "Foo",
         "status": 200, "tokens_in": 1000, "tokens_out": 500,
         "cost": 0.0, "latency_s": 1.0, "tokens_cache_hit": 0,
         "tokens_cache_read": 0, "tokens_cache_write": 0},
    ]
    models2 = _compute_models(recs2)
    m2 = next(mm for mm in models2 if mm["name"].endswith("some-unknown-xyz"))
    assert m2["price_source"] == "unknown"
    assert m2["out_per_mtok"] is None


def test_avg_prompt_tokens_never_none():
    """avg_prompt_tokens is 0.0, never None — even for records with
    tokens_in missing/unset (Anthropic-shaped), in every emitted shape
    (totals, per-model, per-bucket)."""
    from monitok.aggregator import (
        _compute_models, _compute_totals, _compute_daily,
    )

    recs = [
        {"ts": _ts(1), "model": "claude-x", "provider": "Anthropic",
         "status": 200, "tokens_out": 100,
         "cost": 0.001, "latency_s": 1.0, "tokens_cache_hit": 0,
         "tokens_cache_read": 500, "tokens_cache_write": 0},
        {"ts": _ts(2), "model": "claude-x", "provider": "Anthropic",
         "status": 200, "tokens_in": None, "tokens_out": 50,
         "cost": 0.001, "latency_s": 1.0, "tokens_cache_hit": 0,
         "tokens_cache_read": 0, "tokens_cache_write": 0},
    ]
    for m in _compute_models(recs):
        assert m["avg_prompt_tokens"] is not None
        # record1 has tokens_cache_read=500, so avg_prompt_tokens = (0+500+0 + 0+0+0) / 2 = 250.0
        assert m["avg_prompt_tokens"] == 250.0
    totals = _compute_totals(recs)
    assert totals["avg_prompt_tokens"] is not None
    daily = _compute_daily(recs, "day", datetime.now(timezone.utc))
    for b in daily:
        assert b["avg_prompt_tokens"] is not None
        for m in b.get("models", []):
            assert m["avg_prompt_tokens"] is not None


def test_totals_count_unpriced_calls_and_models():
    from monitok.aggregator import _compute_totals
    base = {"ts": "2026-10-01T00:00:00", "tokens_in": 10, "tokens_out": 1, "cost": 0.0, "status": 200}
    recs = [
        dict(base, provider="Mystery", model="m1", price_label="unpriced"),
        dict(base, provider="Mystery", model="m1", price_label="unpriced"),
        dict(base, provider="Mystery", model="m2", price_label="unpriced"),
        dict(base, provider="Deepseek", model="deepseek-chat", price_label="estimated", cost=1.0),
        dict(base, provider="Deepseek", model="deepseek-chat"),  # no label = priced
    ]
    t = _compute_totals(recs)
    assert t["unpriced_calls"] == 3
    assert _compute_totals([])["unpriced_calls"] == 0


def test_actual_estimated_split_reconciles_across_aggregate_slices():
    from monitok.aggregator import _compute_period

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    ts = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    base = _rec(ts, "shared-model", "OpenRouter", 10, 2, 0, 0.0, "s", app="alpha")
    records = [
        dict(base, cost=0.0042, price_label="actual"),
        dict(base, cost=0.0, price_label="actual", app="beta"),
        dict(base, provider="DeepSeek", cost=0.0031, price_label="estimated", app="alpha"),
        dict(base, provider="Mystery", model="unpriced-model", cost=0.0,
             price_label="unpriced", app="beta"),
        dict(base, provider="DeepSeek", model="legacy-model", cost=0.0022, app="beta"),
    ]

    period = _compute_period(records, "day", now)
    totals = period["totals"]
    assert totals["cost"] == pytest.approx(0.0095)
    assert totals["actual_cost"] == pytest.approx(0.0042)
    assert totals["estimated_cost"] == pytest.approx(0.0053)
    assert totals["actual_calls"] == 2
    assert totals["estimated_calls"] == 2
    assert totals["unpriced_calls"] == 1
    assert totals["free_calls"] == 1  # the zero OpenRouter charge is a valid actual
    assert totals["actual_calls"] + totals["estimated_calls"] + totals["unpriced_calls"] == totals["api_calls"]
    assert totals["actual_cost"] + totals["estimated_cost"] == pytest.approx(totals["cost"], abs=0.0001)

    def assert_split(rows):
        assert sum(row["actual_calls"] for row in rows) == totals["actual_calls"]
        assert sum(row["estimated_calls"] for row in rows) == totals["estimated_calls"]
        assert sum(row["unpriced_calls"] for row in rows) == totals["unpriced_calls"]
        assert sum(row["free_calls"] for row in rows) == totals["free_calls"]
        assert sum(row["actual_cost"] for row in rows) == pytest.approx(totals["actual_cost"], abs=0.0001)
        assert sum(row["estimated_cost"] for row in rows) == pytest.approx(totals["estimated_cost"], abs=0.0001)

    assert_split(period["models"])
    assert_split(list(period["providers"].values()))
    assert_split([app["totals"] for app in period["apps"].values()])

    populated = [bucket for bucket in period["daily"] if bucket["api_calls"]]
    assert len(populated) == 1
    bucket = populated[0]
    for key in ("actual_cost", "estimated_cost", "actual_calls", "estimated_calls", "unpriced_calls", "free_calls"):
        assert bucket[key] == totals[key]
    assert_split(bucket["models"])
    empty_bucket = next(item for item in period["daily"] if item["api_calls"] == 0)
    assert all(empty_bucket[key] == 0 for key in (
        "actual_cost", "estimated_cost", "actual_calls", "estimated_calls", "unpriced_calls", "free_calls",
    ))
    empty = _compute_period([], "day", now)["totals"]
    assert all(empty[key] == 0 for key in (
        "actual_cost", "estimated_cost", "actual_calls", "estimated_calls", "unpriced_calls", "free_calls",
    ))


def test_verified_free_calls_do_not_use_zero_cost_as_evidence(monkeypatch):
    from monitok import aggregator
    rates = {
        "listed-free": (0.0, 0.0, 0.0, 0.0),
        "tiny-paid": (1.0, 1.0, 1.0, 1.0),
        "mixed": (0.0, 0.0, 0.0, 0.0),
        "cached-only": (1.0, 1.0, 0.0, 1.0),
    }
    monkeypatch.setattr(aggregator, "rate_for", lambda model, provider, ts, tin=0: rates.get(model))
    monkeypatch.setattr(aggregator, "price_source_for", lambda model, provider, ts: "unknown" if model == "mystery" else "fixed")
    ts = _ts(1)
    base = _rec(ts, "listed-free", "OpenRouter", 10, 2, 0, 0.0, "a")
    records = [
        dict(base, price_label="estimated"),  # known zero tariff + usage
        dict(base, model="mystery", price_label="unpriced"),  # unknown
        dict(base, model="tiny-paid", cost=0.0000001, price_label="estimated"),  # positive micro-cost
        dict(base, model="listed-free", tokens_in=0, tokens_out=0, status=503, price_label="estimated"),  # no usage
        dict(base, model="cached-only", tokens_in=0, tokens_out=0, tokens_cache_hit=10, price_label="estimated"),
        dict(base, model="mixed", price_label="estimated"),
        dict(base, model="mixed", price_label="actual", cost=0.0),  # reported zero charge
        dict(base, model="mixed", price_label="unpriced"),
        dict(base, model="mixed", price_label="estimated", cost=0.000001),  # positive observed charge
    ]
    totals = aggregator._compute_totals(records)
    assert totals["free_calls"] == 4
    assert totals["free_rate"] == pytest.approx(4 / 9, abs=0.0001)
    models = {m["name"]: m for m in aggregator._compute_models(records)}
    assert models["OR-mixed"]["free_calls"] == 2
    assert models["OR-mixed"]["actual_calls"] == 1
    assert models["OR-mixed"]["estimated_calls"] == 2
    assert models["OR-mixed"]["unpriced_calls"] == 1
    assert models["OR-mystery"]["free_calls"] == 0
    assert models["OR-tiny-paid"]["free_calls"] == 0


def test_provider_avg_prompt_counts_each_token_component_once():
    """Provider avg prompt = (in + cache_read + cache_write) / calls,
    and agrees with the per-model and totals figures."""
    from monitok.aggregator import _compute_providers, _compute_totals

    recs = [
        _rec(_ts(1), "claude-x", "Anthropic", 10, 5, 0, 0.001, "a", cache_read=500, cache_write=100),
        _rec(_ts(2), "claude-x", "Anthropic", 30, 5, 0, 0.001, "b"),
    ]
    prov = _compute_providers(recs)["Anthropic"]
    assert prov["avg_prompt_tokens"] == pytest.approx((10 + 500 + 100 + 30) / 2)
    assert prov["avg_prompt_tokens"] == pytest.approx(_compute_totals(recs)["avg_prompt_tokens"])
    assert prov["avg_prompt_tokens"] == pytest.approx(_compute_models(recs)[0]["avg_prompt_tokens"])


def test_compute_models_price_source_uses_record_timestamp(monkeypatch):
    """A model priced from the dated cache (OpenRouter/Nous) is labelled
    'autopriced', not 'unknown', because the label lookup gets the call ts."""
    from monitok import autopricing as ap
    from monitok.aggregator import _compute_models

    epoch = datetime(2000, 1, 1, tzinfo=timezone.utc)
    rate = {"input": 1.0, "output": 2.0, "cache_read": 0.1}
    monkeypatch.setattr(ap, "ENABLED", True)
    monkeypatch.setattr(ap, "_lookup", {"acme/dated-only": ([epoch], [rate])})
    recs = [{"ts": _ts(1), "model": "acme/dated-only", "provider": "openrouter",
             "status": 200, "tokens_in": 1000, "tokens_out": 500,
             "cost": 0.0, "latency_s": 1.0, "tokens_cache_hit": 0,
             "tokens_cache_read": 0, "tokens_cache_write": 0}]
    m = next(mm for mm in _compute_models(recs) if mm["name"].endswith("dated-only"))
    assert m["out_per_mtok"] == 2.0
    assert m["price_source"] == "autopriced"


def _rgb_distance(a: str, b: str) -> float:
    ca, cb = (tuple(int(h[i:i + 2], 16) for i in (1, 3, 5)) for h in (a, b))
    return sum((x - y) ** 2 for x, y in zip(ca, cb)) ** 0.5


def test_models_charted_together_get_clearly_different_colors():
    """GPT-6 Luna, Claude Opus 5.5 and Codex Auto Review used to land on near-identical yellows."""
    from itertools import combinations
    colors = {
        "luna": _model_color("OpenAI", "gpt-6-luna"),
        "opus": _model_color("Anthropic", "claude-opus-5-5"),
        "codex": _model_color("OpenAI", "codex-auto-review"),
        "sonnet": _model_color("Anthropic", "claude-sonnet-5-5"),
        "haiku": _model_color("Anthropic", "claude-haiku-5-5"),
        "fable": _model_color("Anthropic", "claude-fable-5-2"),
        "sol": _model_color("OpenAI", "gpt-6.1-sol"),
        "terra": _model_color("OpenAI", "gpt-6.1-terra"),
    }
    for (a, ca), (b, cb) in combinations(colors.items(), 2):
        if {a, b} == {"opus", "sonnet"}:
            continue   # established gold/orange pair, kept as is
        assert _rgb_distance(ca, cb) > 85, (a, b, ca, cb)
    assert len({colors["luna"], colors["opus"], colors["codex"]}) == 3
    # stable: the same call twice, and not dependent on what else is on screen
    assert _model_color("OpenAI", "gpt-6-luna") == colors["luna"]


def test_palette_has_no_near_duplicate_yellows():
    yellows = [c for c in COLOR_PALETTE if int(c[1:3], 16) > 0xd0 and int(c[3:5], 16) > 0xa0 and int(c[5:7], 16) < 0x80]
    assert len(yellows) <= 1, yellows
