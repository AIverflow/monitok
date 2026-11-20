"""rate_gaps: our token x rate cost vs the provider-reported cost. Pure, no network."""

from __future__ import annotations

from datetime import datetime

import pytest

from monitok import aggregator, server

SINCE = datetime(2026, 1, 1)


@pytest.fixture(autouse=True)
def _rates(monkeypatch):
    # 1.0 USD / 1M input, 2.0 USD / 1M output, 0.5 USD / 1M cache read; "nope" has no rate.
    def fake(model, provider, tin, tout, cached=0, written=0, ts=None):
        if model == "nope":
            return dict.fromkeys(("cost_in",), 0.0), False
        return {"cost_in": (tin - cached) / 1e6 * 1.0 + tout / 1e6 * 2.0 + cached / 1e6 * 0.5}, True
    monkeypatch.setattr(aggregator, "cost_breakdown", fake)


def _rec(model="m", cost=1.0, label="actual", tin=1_000_000, tout=0, read=0, hit=0,
         ts="2026-02-01T00:00:00Z"):
    return {"ts": ts, "provider": "OpenRouter", "model": model, "cost": cost, "price_label": label,
            "tokens_in": tin, "tokens_out": tout, "tokens_cache_read": read, "tokens_cache_hit": hit,
            "tokens_cache_write": 0}


def test_gap_pct():
    rows = aggregator.rate_gaps([_rec(cost=0.8), _rec(cost=0.8)], SINCE)
    assert len(rows) == 1
    r = rows[0]
    assert (r["calls"], r["real_cost"], r["our_cost"], r["unpriced"]) == (2, 1.6, 2.0, False)
    assert r["gap_pct"] == 25.0


def test_cache_numerator_is_read_plus_hit():
    rows = aggregator.rate_gaps([_rec(cost=1.0, read=400_000, hit=200_000)], SINCE)
    assert rows[0]["our_cost"] == round(0.4 * 1.0 + 0.6 * 0.5, 6)


def test_zero_real_cost_and_non_actual_ignored():
    rows = aggregator.rate_gaps([_rec(cost=0.0), _rec(label="estimated"), _rec(cost=1.0)], SINCE)
    assert rows[0]["calls"] == 1


def test_before_since_ignored():
    assert aggregator.rate_gaps([_rec(ts="2025-12-01T00:00:00Z")], SINCE) == []


def test_unpriced_model():
    r = aggregator.rate_gaps([_rec(model="nope")], SINCE)[0]
    assert r["unpriced"] is True and r["our_cost"] is None and r["gap_pct"] is None


def test_alert_needs_min_calls(monkeypatch):
    monkeypatch.setattr(server.config, "PRICE_GAP_MIN_CALLS", 3)
    monkeypatch.setattr(server.config, "PRICE_GAP_ALERT_PCT", 10)
    monkeypatch.setattr(server, "records_since", lambda s: [])
    recs = [_rec(cost=0.5)] * 2 + [_rec(model="b", cost=0.5)] * 3 + [_rec(model="nope")] * 3
    monkeypatch.setattr(server, "records_since", lambda s: recs)
    for r in recs:
        r["ts"] = datetime.now().strftime("%Y-%m-%dT%H:%M:%SZ")
    out = {r["model"]: r for r in server.rate_gap_status()["rows"]}
    assert out["m"]["alert"] is False   # 2 calls < 3
    assert out["b"]["alert"] is True    # +100%
    assert out["nope"]["alert"] is False
