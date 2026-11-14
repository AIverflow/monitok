"""Rates table (`periods[p].rates`): the list rate in force per bucket and model.

Rates cannot be recovered from cost, so the payload carries them. They are the
token-weighted mean of ``pricing.rate_for`` over the records of the bucket
(peak/off-peak, prompt tiers and an override's ``effective_from`` all flip
inside a bucket), one row per (bucket ts, provider, model) — never per app.
"""

from __future__ import annotations

from datetime import datetime

import pytest

from monitok import aggregator, pricing
from monitok.aggregator import RATES_COLS, _compute_period, _compute_rates
from monitok.presenter import _resample_rates, to_api_response

NOW = datetime(2026, 11, 17, 1, 6, 6)   # Tuesday: DeepSeek peak windows apply
IX = {c: i for i, c in enumerate(RATES_COLS)}
# 2026-11-17 is a Tuesday. Peak = Mon-Fri 01:00-04:00 and 06:00-10:00 UTC.
# 01:30Z is peak; 10:30Z is off-peak; both are 2026-11-17 in Europe/Paris.
PEAK_TS = "2026-11-17T01:30:00Z"
OFF_TS = "2026-11-17T10:30:00Z"


def _rec(ts: str, *, model: str = "deepseek-v4-flash", provider: str = "DeepSeek", app: str = "alpha",
         status: int = 200, tokens_in: int = 0, tokens_out: int = 0, cache_read: int = 0,
         cache_write: int = 0) -> dict:
    return {"ts": ts, "app": app, "provider": provider, "model": model, "status": status, "latency_s": 1.0,
            "tokens_in": tokens_in, "tokens_out": tokens_out, "tokens_cache_read": cache_read,
            "tokens_cache_hit": 0, "tokens_cache_write": cache_write, "tokens_reasoning": 0, "cost": 0.0}


def _rows(table: dict) -> dict:
    return {(r[IX["provider"]], r[IX["model"]]): r for r in table["rows"]}


def test_rate_is_the_token_weighted_mean_of_the_bucket_hours():
    peak, off = _rec(PEAK_TS, tokens_in=1000), _rec(OFF_TS, tokens_in=3000)
    table = _compute_rates([peak, off], "day")
    assert table["cols"] == list(RATES_COLS)
    row = _rows(table)[("DeepSeek", "DE-deepseek-v4-flash")]   # prefixed name, same key as the series
    r_peak = pricing.rate_for("deepseek-v4-flash", "DeepSeek", PEAK_TS, 1000)
    r_off = pricing.rate_for("deepseek-v4-flash", "DeepSeek", OFF_TS, 3000)
    assert r_peak[0] != r_off[0], "fixture is wrong: the two calls must sit either side of a peak boundary"
    for rate_col, k in (("rate_in", 0), ("rate_out", 1), ("rate_cache_read", 2), ("rate_cache_write", 3)):
        assert row[IX[rate_col]] == pytest.approx((r_peak[k] * 1000 + r_off[k] * 3000) / 4000)
    assert row[IX["weight"]] == 4000 and row[IX["ts"]] == "2026-11-17"


def test_one_row_per_provider_and_model_not_per_app():
    table = _compute_rates([_rec(PEAK_TS, app="alpha", tokens_in=100), _rec(PEAK_TS, app="beta", tokens_in=100)], "day")
    assert len(table["rows"]) == 1 and table["rows"][0][IX["weight"]] == 200


def test_rate_follows_an_override_effective_from(tmp_path, monkeypatch):
    monkeypatch.setenv("MONITOK_PRICE_OVERRIDES_FILE", str(tmp_path / "ov.json"))
    pricing._ov_cache = None
    (tmp_path / "ov.json").write_text('{"overrides": [{"provider": "DeepSeek", "model": "deepseek-v4-flash",'
                                      ' "in": 9.0, "out": 9.0, "cache_read": 9.0, "effective_from": "2026-11-17"}]}')
    try:
        key = ("DeepSeek", "DE-deepseek-v4-flash")
        rows = _rows(_compute_rates([_rec("2026-11-16T12:00:00Z", tokens_in=10),
                                     _rec("2026-11-17T12:00:00Z", tokens_in=10)], "day"))
        assert rows[key][IX["ts"]] == "2026-11-17"
        before = _rows(_compute_rates([_rec("2026-11-16T12:00:00Z", tokens_in=10)], "day"))
        assert before[key][IX["rate_in"]] != 9.0
        after = _rows(_compute_rates([_rec("2026-11-17T12:00:00Z", tokens_in=10)], "day"))
        assert after[key][IX["rate_in"]] == pytest.approx(9.0)
    finally:
        pricing._ov_cache = None


def test_token_less_calls_keep_the_rate_in_force_not_zero():
    """A 429 has a rate but no tokens: $0 would be a lie, so report the rate itself."""
    table = _compute_rates([_rec(PEAK_TS, status=429)], "day")
    (row,) = _rows(table).values()
    assert row[IX["weight"]] == 0
    assert row[IX["rate_in"]] == pytest.approx(pricing.rate_for("deepseek-v4-flash", "DeepSeek", PEAK_TS, 0)[0])


def test_model_with_no_rate_gets_no_row():
    assert _compute_rates([_rec(PEAK_TS, model="mystery-model", provider="Nowhere")], "day")["rows"] == []


def test_rate_lookup_uses_the_bare_model_and_the_record_timestamp(monkeypatch):
    seen: list[tuple] = []

    def fake_rate_for(model, provider, ts=None, tokens_in=0):
        seen.append((model, provider, ts, tokens_in))
        return (1.0, 2.0, 3.0, 4.0)

    monkeypatch.setattr(aggregator, "rate_for", fake_rate_for)   # aggregator binds it at import
    facts = aggregator._facts([_rec(PEAK_TS, model="deepseek-v4-flash", tokens_in=77)])
    seen.clear()   # _facts itself prices a record (free verdict); only the rates pass is under test here
    aggregator._rates_from_facts(facts, "day")
    assert seen == [("deepseek-v4-flash", "DeepSeek", PEAK_TS, 77)]   # not "DE-deepseek-v4-flash"


def test_resample_merges_rates_weighted_and_sums_the_weight():
    def row(ts: str, rate_in: float, weight: int) -> list:
        return [ts, "DeepSeek", "m", rate_in, rate_in * 2, 0.0, rate_in, weight]

    table = {"cols": list(RATES_COLS), "rows": [row("t0", 1.0, 100), row("t1", 2.0, 300)]}
    out = _resample_rates(table, ["t0", "t1"], 1)          # ceil(2 / 1): both buckets in one group
    assert out["cols"] == list(RATES_COLS)
    (merged,) = out["rows"]
    assert merged[IX["ts"]] == "t0"
    assert merged[IX["rate_in"]] == pytest.approx(1.75)     # (1*100 + 2*300) / 400, never 3.0
    assert merged[IX["weight"]] == 400


def test_the_payload_carries_rates():
    recs = [_rec("2026-11-16T12:00:00Z", tokens_in=10)]
    resp = to_api_response({"periods": {"day": _compute_period(recs, "day", NOW)}}, "day")
    assert resp["periods"]["day"]["rates"]["cols"] == list(RATES_COLS)
    assert resp["periods"]["day"]["rates"]["rows"]
    empty = to_api_response({"periods": {"day": _compute_period([], "day", NOW)}}, "day")
    assert empty["periods"]["day"]["rates"] == {"cols": list(RATES_COLS), "rows": []}


def test_rates_table_matches_the_series_buckets():
    """Every rates row must sit on a bucket the series also reports (same ts strings)."""
    recs = [_rec(PEAK_TS, tokens_in=10), _rec(OFF_TS, tokens_in=10), _rec("2026-11-16T12:00:00Z")]
    pd = _compute_period(recs, "week", NOW, "4h")
    series_ts = {r[0] for r in pd["series"]["rows"]}
    assert all(r[IX["ts"]] in series_ts for r in pd["rates"]["rows"])
