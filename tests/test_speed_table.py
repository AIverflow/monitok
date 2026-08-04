"""Speed metrics per model (TDD red)."""
from monitok.aggregator import _compute_models


def _r(model, lat, tout, status=200, provider="DeepSeek"):
    return {"ts": "2026-09-01T10:00:00", "model": model, "provider": provider,
            "status": status, "tokens_in": 10, "tokens_out": tout,
            "tokens_cache_hit": 0, "cost": 0.001, "latency_s": lat,
            "request_msgs": 1, "app": "t", "source": "mitm"}


def test_speed_fields_rate_of_sums():
    recs = [_r("m1", 2.0, 100), _r("m1", 4.0, 300), _r("m1", 20.0, 50)]
    m = _compute_models(recs)[0]
    assert m["requests"] == 3
    assert m["tps_overall"] == round(450 / 26.0, 4)
    assert m["slow_rate"] == round(1 / 3, 4)
    assert m["lat_avg_ms"] == round(26.0 / 3 * 1000, 2)
    assert m["lat_max_ms"] == 20000.0
    assert m["total_out"] == 450
    assert m["total_dur_s"] == round(26.0, 4)
    # bands: <200 -> (100+50)/(2+20)=6.8182 ; 200-1000 -> 300/4=75 ; >1000 empty
    assert m["tps_band_s"] == round(150 / 22.0, 4)
    assert m["tps_band_m"] == 75.0
    assert m["tps_band_l"] is None
    # error excluded
    m2 = _compute_models([_r("m1", 1.0, 100), _r("m1", 0.0, 100, status=500)])[0]
    assert m2["requests"] == 2  # raw count incl error? measurable separate
    assert m2["measurable"] == 1


def test_value_fields_priced_first():
    priced = _compute_models([_r("deepseek-chat", 2.0, 100, provider="deepseek")])[0]
    assert priced["out_per_mtok"] == 0.28
    assert priced["tps_per_dollar"] == round(priced["tps_overall"] * 1e6 / 0.28, 2)
    unpriced = _compute_models([_r("some-unknown-xyz", 2.0, 100, provider="Foo")])[0]
    assert unpriced["out_per_mtok"] is None
    assert unpriced["tps_per_dollar"] is None
