"""OpenRouter daily time windows: a window with ``utc_start``/``utc_end`` and no ``utc_days``
applies every day.

The stored top-level price is only the window active at fetch time, so the windows must be
kept. Fake data only; the real price cache is never read.
"""

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from monitok import pricing, pricing_sources


def test_daily_time_window_without_days_is_parsed():
    # minimax-m3.1-flash / tencent/hy4-preview shape: HHMM window, no utc_days.
    payload = {"data": [{"id": "acme/win", "pricing": {
        "prompt": "0.00000015", "completion": "0.0000006", "input_cache_read": "0",
        "overrides": [
            {"utc_start": 1500, "utc_end": 100, "prompt": "0.000000075", "completion": "0.0000003"},
            {"utc_start": 100, "utc_end": 1500, "prompt": "0.00000015", "completion": "0.0000006"}]}}]}
    entry = pricing_sources._parse_openai_style_models(payload, with_context=False)["acme/win"]
    assert len(entry["overrides"]) == 2 and len(entry["overrides"][0]["utc_days"]) == 7
    rate = lambda ts: pricing._pick_override(0.15, 0.6, 0.0, 0.15, entry["overrides"], 0, ts)[0]  # noqa: E731
    assert rate("2026-11-17T11:00:00Z") == pytest.approx(0.15)   # day window
    assert rate("2026-11-17T16:00:00Z") == pytest.approx(0.075)  # evening window
    assert rate("2026-11-18T00:30:00Z") == pytest.approx(0.075)  # wraps past midnight
