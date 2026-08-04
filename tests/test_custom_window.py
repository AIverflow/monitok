"""Free from/to window: pure parser (custom_window) and the two API routes."""

from __future__ import annotations

import http.client
import json
from datetime import datetime, timedelta

import pytest

from monitok.aggregator import custom_window

NOW = datetime(2026, 11, 17, 12, 0, 0)  # naive UTC


# -- parsing ---------------------------------------------------------------

def test_iso_z_is_an_absolute_instant():
    (start, end, _), _ = custom_window("2026-11-12T14:00:00Z", "2026-11-12T16:00:00Z", NOW)
    assert (start, end) == (datetime(2026, 11, 12, 14, 0), datetime(2026, 11, 12, 16, 0))


def test_iso_offset_is_converted_to_utc():
    (start, end, _), _ = custom_window("2026-11-12T14:00:00+01:00", "2026-11-12T16:30:00+01:00", NOW)
    assert (start, end) == (datetime(2026, 11, 12, 13, 0), datetime(2026, 11, 12, 15, 30))


def test_naive_datetime_is_local_time():
    # Paris is UTC+1 in November.
    (start, end, _), _ = custom_window("2026-11-12T14:00", "2026-11-12T16:00", NOW)
    assert (start, end) == (datetime(2026, 11, 12, 13, 0), datetime(2026, 11, 12, 15, 0))


def test_bare_date_is_local_midnight():
    (start, end, _), _ = custom_window("2026-11-10", "2026-11-12", NOW)
    assert (start, end) == (datetime(2026, 11, 9, 23, 0), datetime(2026, 11, 11, 23, 0))


def test_dst_change_day_is_25_hours_and_does_not_raise():
    (start, end, _), _ = custom_window("2026-10-25", "2026-10-26", NOW)
    assert start == datetime(2026, 10, 24, 22, 0)
    assert end == datetime(2026, 10, 25, 23, 0)
    assert end - start == timedelta(hours=25)


def test_nonexistent_and_ambiguous_local_hours_do_not_raise():
    # 2026-03-29 02:30 does not exist in Paris; 2026-10-25 02:30 happens twice.
    custom_window("2026-03-29T02:30", "2026-03-29T04:00", NOW)
    custom_window("2026-10-25T02:30", "2026-10-25T04:00", NOW)


# -- base period and previous window ---------------------------------------

@pytest.mark.parametrize("length, base", [
    (timedelta(minutes=30), "h1"),
    (timedelta(hours=1), "h1"),
    (timedelta(hours=2), "h3"),
    (timedelta(hours=24), "day"),
    (timedelta(hours=36), "day"),
    (timedelta(days=7), "week"),
    (timedelta(days=10), "week"),
    (timedelta(days=30), "month"),
    (timedelta(days=60), "month"),
])
def test_base_period_follows_window_length(length, base):
    start = datetime(2026, 5, 1, 0, 0)
    f = start.strftime("%Y-%m-%dT%H:%M:%SZ")
    t = (start + length).strftime("%Y-%m-%dT%H:%M:%SZ")
    (s, e, _), got = custom_window(f, t, NOW)
    assert e - s == length
    assert got == base


def test_previous_window_has_the_same_length():
    (start, end, prev), _ = custom_window("2026-11-10T00:00:00Z", "2026-11-12T00:00:00Z", NOW)
    assert prev == start - (end - start) == datetime(2026, 11, 8, 0, 0)


def test_to_after_now_is_clamped_to_now():
    (start, end, prev), base = custom_window("2026-11-17T10:00:00Z", "2026-12-01T00:00:00Z", NOW)
    assert end == NOW
    assert prev == start - (NOW - start)
    assert base == "h3"


# -- errors ----------------------------------------------------------------

@pytest.mark.parametrize("f, t", [
    ("garbage", "2026-11-12"),
    ("2026-11-10", "nope"),
    ("", "2026-11-12"),
    ("2026-11-12", "2026-11-12"),                          # from == to
    ("2026-11-12", "2026-11-10"),                          # from > to
    ("2026-11-12T10:00:00Z", "2026-11-12T10:00:30Z"),      # under 1 minute
    ("2025-01-01", "2026-11-12"),                          # over 400 days
    ("2026-11-18", "2026-11-19"),                          # from in the future
    ("2026-11-17T12:00:00Z", "2026-11-17T13:00:00Z"),      # from == now: clamped to empty
])
def test_invalid_windows_raise_value_error(f, t):
    with pytest.raises(ValueError):
        custom_window(f, t, NOW)


def test_one_minute_window_is_accepted():
    (start, end, _), base = custom_window("2026-11-12T10:00:00Z", "2026-11-12T10:01:00Z", NOW)
    assert end - start == timedelta(minutes=1)
    assert base == "h1"


# -- server ----------------------------------------------------------------

def _line(ts: str, cost: float, app: str = "a", provider: str = "openrouter") -> str:
    row = {
        "ts": ts, "host": "x.test", "provider": provider, "app": app, "method": "POST",
        "path": "/chat/completions", "status": 200, "latency_s": 0.5,
        "model": "some-model", "request_msgs": 1, "prompt_preview": "hi",
        "prompt_tokens": 10, "completion_tokens": 20, "total_tokens": 30,
        "total_cost_usd": 0.0 if provider == "openrouter" else cost, "input_cost_usd": 0.0, "output_cost_usd": 0.0,
        "cost_source": "test",
    }
    if provider == "openrouter":
        row.update(reported_cost_usd=cost, reported_cost_source="openrouter.usage.cost")
    return json.dumps(row)


def _get(port: int, path: str) -> tuple[int, dict]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request("GET", path)
        resp = conn.getresponse()
        return resp.status, json.loads(resp.read())
    finally:
        conn.close()


@pytest.fixture()
def port(dashboard_server):
    # Window 2026-01-10 -> 2026-01-12 local (Paris, UTC+1) = [01-09 23:00Z, 01-11 23:00Z).
    rows = [
        ("2026-01-08T12:00:00", 0.002, "a", "openrouter"),    # previous window
        ("2026-01-09T22:59:59", 0.001, "a", "openrouter"),    # previous window, last second
        ("2026-01-09T23:00:00", 0.01, "a", "openrouter"),     # inside (lower bound inclusive)
        ("2026-01-10T12:00:00", 0.02, "b", "deepseek"),       # inside
        ("2026-01-11T22:59:59", 0.04, "a", "openrouter"),     # inside
        ("2026-01-11T23:00:00", 0.1, "a", "openrouter"),      # after (upper bound exclusive)
        ("2026-01-13T12:00:00", 0.2, "a", "openrouter"),      # after
    ]
    files = {"2026-01-all.jsonl": "\n".join(_line(ts, c, a, p) for ts, c, a, p in rows) + "\n"}
    return dashboard_server(files)


WINDOW = "from=2026-01-10&to=2026-01-12"


def test_dashboard_counts_only_records_in_window(port):
    status, d = _get(port, f"/api/mitm-dashboard?{WINDOW}")
    assert status == 200
    assert d["meta"]["custom"] is True
    assert d["meta"]["period"] == "week"
    assert d["meta"]["window_start"] == "2026-01-09T23:00:00Z"
    assert d["meta"]["window_end"] == "2026-01-11T23:00:00Z"
    assert "offset" not in d["meta"]
    t = d["periods"]["week"]["totals"]
    assert t["api_calls"] == 3
    assert t["cost"] == pytest.approx(0.07)
    prev = d["previous_period"]
    assert prev["api_calls"] == 2


def test_dashboard_filters_still_apply(port):
    _, d = _get(port, f"/api/mitm-dashboard?{WINDOW}&apps=a")
    t = d["periods"]["week"]["totals"]
    assert t["api_calls"] == 2 and t["cost"] == pytest.approx(0.05)
    _, d = _get(port, f"/api/mitm-dashboard?{WINDOW}&providers=DeepSeek")
    assert d["periods"]["week"]["totals"]["api_calls"] == 1


def test_dashboard_ignores_period_and_offset(port):
    _, d = _get(port, f"/api/mitm-dashboard?{WINDOW}&period=h1&offset=3")
    assert d["meta"]["period"] == "week"
    assert d["periods"]["week"]["totals"]["api_calls"] == 3


def test_dashboard_granularity_default_and_explicit(port):
    _, d = _get(port, f"/api/mitm-dashboard?{WINDOW}")
    assert d["meta"]["granularity"] == "15m"
    _, d = _get(port, f"/api/mitm-dashboard?{WINDOW}&granularity=1h")
    assert d["meta"]["granularity"] == "1h"
    _, d = _get(port, f"/api/mitm-dashboard?{WINDOW}&granularity=bogus")
    assert d["meta"]["granularity"] == "15m"


def test_dashboard_long_window_uses_day_buckets(port):
    status, d = _get(port, "/api/mitm-dashboard?from=2025-12-01&to=2026-02-01")
    assert status == 200
    assert d["meta"]["period"] == "month"
    assert d["meta"]["granularity"] == "day"
    assert d["periods"]["month"]["totals"]["api_calls"] == 7


@pytest.mark.parametrize("qs", [
    "from=2026-01-10",
    "to=2026-01-12",
    "from=2026-01-12&to=2026-01-10",
    "from=2026-01-10&to=2026-01-10",
    "from=garbage&to=2026-01-12",
    "from=&to=2026-01-12",
])
def test_dashboard_bad_window_is_400(port, qs):
    status, body = _get(port, f"/api/mitm-dashboard?{qs}")
    assert status == 400
    assert body["error"]


def test_prices_bounded_by_window(port):
    status, d = _get(port, f"/api/prices?{WINDOW}")
    assert status == 200
    assert d["meta"]["custom"] is True
    assert d["meta"]["window_start"] == "2026-01-09T23:00:00Z"
    assert d["meta"]["window_end"] == "2026-01-11T23:00:00Z"
    assert "offset" not in d["meta"]
    assert sum(r["calls"] for r in d["prices"]) == 3
    assert sum(r["cost"] for r in d["prices"]) == pytest.approx(0.07)


@pytest.mark.parametrize("qs", ["from=2026-01-10", "from=2026-01-12&to=2026-01-10", "from=x&to=y"])
def test_prices_bad_window_is_400(port, qs):
    assert _get(port, f"/api/prices?{qs}")[0] == 400


def test_without_from_to_responses_have_no_custom_keys(port):
    _, d = _get(port, "/api/mitm-dashboard?period=week&offset=1")
    assert "custom" not in d["meta"] and d["meta"]["offset"] == 1
    _, p = _get(port, "/api/prices?period=week&offset=1")
    assert "custom" not in p["meta"] and p["meta"]["offset"] == 1
