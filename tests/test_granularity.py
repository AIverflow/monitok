"""Granularity selector: bucket counts scale with ?granularity=."""

from datetime import datetime, timedelta, timezone

from monitok.aggregator import _compute_period
from monitok.presenter import to_api_response
from monitok.server import _canonical_granularity


def _recs(n=60, step_min=1):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    return [
        {"ts": (now - timedelta(minutes=i * step_min)).isoformat(),
         "model": "m", "provider": "Nous", "app": "a", "source": "mitm",
         "tokens_in": 10, "tokens_out": 5, "cost": 0.01, "status": 200}
        for i in range(n)
    ]


def test_day_1h_vs_15m_bucket_counts():
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    recs = _recs(120, 12)  # 24h span
    coarse = _compute_period(recs, "day", now, "1h")
    fine = _compute_period(recs, "day", now, "15m")
    assert len(coarse["daily"]) == 25  # 24h window + inclusive endpoints
    assert len(fine["daily"]) == 97
    # totals identical — granularity only re-buckets
    assert coarse["totals"]["api_calls"] == fine["totals"]["api_calls"] == 120


def test_canonical_granularity_fallback():
    assert _canonical_granularity("day", "bogus") == "15m"
    assert _canonical_granularity("month", "4h") == "4h"
    assert _canonical_granularity("day", "1h") == "1h"  # explicit option
    assert _canonical_granularity("day", "5min") == "5m"  # legacy alias, valid day option


def test_api_response_echoes_granularity():
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    agg = {"periods": {"day": _compute_period(_recs(), "day", now, "1h")},
           "meta": {"total_records": 60}}
    resp = to_api_response(agg, "day", "1h")
    assert resp["meta"]["granularity"] == "1h"
    # absent granularity → old shape unchanged (backward compat)
    assert "granularity" not in to_api_response(agg, "day")["meta"]
