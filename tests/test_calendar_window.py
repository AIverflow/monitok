"""Calendar window helper (v4 time navigation): Paris-local day/week/month in naive UTC."""

from __future__ import annotations

from datetime import datetime, timedelta

from monitok.aggregator import _compute_period, _compute_previous_period, _prev_cache, calendar_window


def test_day_offset0_ends_at_now_and_starts_paris_midnight():
    now = datetime(2026, 10, 9, 15, 30)  # CEST (UTC+2): Paris 17:30
    start, end, prev = calendar_window("day", 0, now)
    assert start == datetime(2026, 10, 8, 22, 0)
    assert end == now
    assert prev == datetime(2026, 10, 7, 22, 0)


def test_day_offset1_is_full_previous_day():
    start, end, prev = calendar_window("day", 1, datetime(2026, 10, 9, 15, 30))
    assert (start, end) == (datetime(2026, 10, 7, 22, 0), datetime(2026, 10, 8, 22, 0))
    assert prev == datetime(2026, 10, 6, 22, 0)


def test_day_across_dst_change_is_25_hours():
    # 2026-10-25: CEST -> CET at 03:00 local, so that Paris day lasts 25h.
    start, end, _ = calendar_window("day", 1, datetime(2026, 10, 26, 12, 0))
    assert start == datetime(2026, 10, 24, 22, 0)   # 00:00 CEST
    assert end == datetime(2026, 10, 25, 23, 0)     # 00:00 CET
    assert (end - start).total_seconds() == 25 * 3600


def test_week_starts_monday_and_spans_dst():
    now = datetime(2026, 10, 28, 9, 0)  # Wednesday
    start, end, prev = calendar_window("week", 0, now)
    assert start == datetime(2026, 10, 25, 23, 0)   # Mon 2026-10-26 00:00 CET
    assert end == now
    assert prev == datetime(2026, 10, 18, 22, 0)    # Mon 2026-10-19 00:00 CEST
    start, end, _ = calendar_window("week", 1, now)
    assert start == datetime(2026, 10, 18, 22, 0)
    assert end == datetime(2026, 10, 25, 23, 0)     # 7 days + 1h (DST)


def test_month_rollover_across_year():
    now = datetime(2026, 1, 15, 12, 0)
    assert calendar_window("month", 0, now)[0] == datetime(2025, 12, 31, 23, 0)
    start, end, prev = calendar_window("month", 1, now)
    assert start == datetime(2025, 11, 30, 23, 0)   # Dec 1st Paris
    assert end == datetime(2025, 12, 31, 23, 0)     # Jan 1st Paris
    assert prev == datetime(2025, 10, 31, 23, 0)    # Nov 1st Paris


def test_rolling_periods_have_no_window():
    assert calendar_window("h1", 0, datetime(2026, 10, 9)) is None
    assert calendar_window("h3", 1, datetime(2026, 10, 9)) is None


def _record(at: datetime, app: str = "test") -> dict:
    return {
        "ts": at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "tokens_in": 1,
        "tokens_out": 0,
        "app": app,
    }


def test_current_day_compares_only_equal_elapsed_time_half_open():
    now = datetime(2026, 10, 9, 8, 0)  # Paris 10:00, ten elapsed UTC hours
    window = calendar_window("day", 0, now)
    prev_start = window[2]
    prev_end = prev_start + (window[1] - window[0])
    records = [_record(prev_start), _record(prev_end - timedelta(seconds=1)),
               _record(prev_end), _record(window[0])]

    previous = _compute_previous_period(records, "day", now, window)

    assert previous["api_calls"] == 2
    assert previous["comparison"] == {
        "mode": "elapsed",
        "current_start": "2026-10-08T22:00:00Z",
        "current_end": "2026-10-09T08:00:00Z",
        "reference_start": "2026-10-07T22:00:00Z",
        "reference_end": "2026-10-08T08:00:00Z",
    }


def test_previous_daily_matches_elapsed_window_and_excludes_later_records():
    now = datetime(2026, 10, 9, 8, 0)
    window = calendar_window("day", 0, now)
    reference_start = window[2]
    reference_end = reference_start + (window[1] - window[0])
    records = [
        dict(_record(reference_start), cost=1.25),
        dict(_record(reference_end - timedelta(seconds=1)), cost=2.5),
        dict(_record(reference_end), cost=90.0),
        dict(_record(window[0]), cost=7.0),
    ]

    period = _compute_period(records, "day", now, window=window)

    assert sum(bucket["cost"] for bucket in period["previous_daily"]) == 3.75
    assert sum(bucket["cost"] for bucket in period["daily"]) == 7.0
    assert len(period["previous_daily"]) == len(period["daily"])


def test_previous_daily_is_empty_when_reference_window_has_no_spend():
    now = datetime(2026, 10, 9, 8, 0)
    window = calendar_window("day", 0, now)
    period = _compute_period([dict(_record(window[0]), cost=1.0)], "day", now, window=window)

    assert period["previous_daily"] == []


def test_previous_daily_keeps_zero_cost_activity_as_a_reference():
    now = datetime(2026, 10, 9, 8, 0)
    window = calendar_window("day", 0, now)
    records = [
        dict(_record(window[2]), cost=0.0),
        dict(_record(window[0]), cost=1.0),
    ]

    period = _compute_period(records, "day", now, window=window)

    assert period["previous_daily"]
    assert sum(bucket["cost"] for bucket in period["previous_daily"]) == 0.0


def test_short_previous_calendar_day_marks_comparison_unavailable():
    # Paris spring-forward day is 23 hours; the following day at 24 elapsed
    # hours cannot use a full equal-duration reference without crossing today.
    now = datetime(2026, 3, 30, 21, 30)  # Paris Mar 30 23:30, 23.5h elapsed
    window = calendar_window("day", 0, now)

    previous = _compute_previous_period([_record(window[2])], "day", now, window)

    assert previous["api_calls"] == 0
    assert previous["comparison"] == {
        "mode": "unavailable",
        "reason": "previous_calendar_period_too_short",
        "current_start": "2026-03-29T22:00:00Z",
        "current_end": "2026-03-30T21:30:00Z",
        "reference_start": "2026-03-28T23:00:00Z",
        "reference_end": None,
    }


def test_fall_back_25_hour_day_contains_equal_elapsed_reference():
    now = datetime(2026, 10, 26, 22, 0)  # Paris Oct 26 23:00, 23h elapsed
    window = calendar_window("day", 0, now)
    prev_end = window[2] + (window[1] - window[0])

    previous = _compute_previous_period([_record(window[2]), _record(prev_end)], "day", now, window)

    assert previous["api_calls"] == 1
    assert previous["comparison"]["mode"] == "elapsed"
    assert previous["comparison"]["reference_end"] == "2026-10-25T21:00:00Z"


def test_current_25_hour_day_disables_reference_longer_than_prior_day():
    # At 23:30 on the fall-back day, 24.5 hours have elapsed since local
    # midnight, but the prior local day contained only 24 hours.
    now = datetime(2026, 10, 25, 22, 30)
    window = calendar_window("day", 0, now)

    previous = _compute_previous_period([_record(window[2])], "day", now, window)

    assert previous["api_calls"] == 0
    assert previous["comparison"]["mode"] == "unavailable"
    assert previous["comparison"]["current_start"] == "2026-10-24T22:00:00Z"
    assert previous["comparison"]["reference_start"] == "2026-10-23T22:00:00Z"
    assert previous["comparison"]["reference_end"] is None


def test_short_previous_dst_week_marks_comparison_unavailable():
    # The prior Paris week was 167 hours; at 167.5 hours into this week, an
    # equal-duration reference would spill over its calendar boundary.
    now = datetime(2026, 4, 5, 21, 30)
    window = calendar_window("week", 0, now)

    previous = _compute_previous_period([_record(window[2])], "week", now, window)

    assert previous["comparison"]["mode"] == "unavailable"
    assert previous["comparison"]["reference_end"] is None
    assert previous["api_calls"] == 0


def test_current_month_shorter_february_reference_is_unavailable():
    now = datetime(2026, 3, 29, 12, 0)
    window = calendar_window("month", 0, now)

    previous = _compute_previous_period([_record(window[2])], "month", now, window)

    assert previous["comparison"]["mode"] == "unavailable"
    assert previous["comparison"]["reference_end"] is None
    assert previous["api_calls"] == 0


def test_elapsed_day_comparison_crosses_local_year_boundary():
    now = datetime(2026, 1, 1, 9, 0)  # Paris Jan 1, 2026 at 10:00
    window = calendar_window("day", 0, now)
    ref_end = window[2] + (window[1] - window[0])

    previous = _compute_previous_period(
        [_record(window[2]), _record(ref_end - timedelta(seconds=1)), _record(ref_end)],
        "day", now, window,
    )

    assert previous["api_calls"] == 2
    assert previous["comparison"] == {
        "mode": "elapsed",
        "current_start": "2025-12-31T23:00:00Z",
        "current_end": "2026-01-01T09:00:00Z",
        "reference_start": "2025-12-30T23:00:00Z",
        "reference_end": "2025-12-31T09:00:00Z",
    }


def test_historical_calendar_offset_compares_complete_adjacent_periods():
    now = datetime(2026, 3, 29, 12, 0)
    window = calendar_window("month", 1, now)

    previous = _compute_previous_period([_record(window[2])], "month", now, window)

    assert previous["api_calls"] == 1
    assert previous["comparison"] == {
        "mode": "calendar",
        "current_start": "2026-01-31T23:00:00Z",
        "current_end": "2026-02-28T23:00:00Z",
        "reference_start": "2025-12-31T23:00:00Z",
        "reference_end": "2026-01-31T23:00:00Z",
    }


def test_elapsed_reference_cache_key_tracks_moving_end_boundary():
    _prev_cache.clear()
    record = _record(datetime(2026, 10, 8, 8, 30))
    now_10 = datetime(2026, 10, 9, 8, 0)  # Paris 10:00
    window_10 = calendar_window("day", 0, now_10)
    now_11 = datetime(2026, 10, 9, 9, 0)  # Paris 11:00
    window_11 = calendar_window("day", 0, now_11)

    first = _compute_previous_period([record], "day", now_10, window_10, "same-record-set")
    second = _compute_previous_period([record], "day", now_11, window_11, "same-record-set")

    assert first["api_calls"] == 0
    assert second["api_calls"] == 1
    assert len(_prev_cache) == 2
    _prev_cache.clear()


def test_rolling_h1_h3_keep_equal_length_reference_and_old_shape():
    now = datetime(2026, 10, 9, 8, 0)
    for period, length in (("h1", timedelta(hours=1)), ("h3", timedelta(hours=3))):
        ref_start = now - 2 * length
        ref_end = now - length
        records = [_record(ref_start), _record(ref_end - timedelta(seconds=1)), _record(ref_end)]

        previous = _compute_previous_period(records, period, now)

        assert previous["api_calls"] == 2
        assert set(previous) == {
            "total_cost", "total_tokens", "tokens_in", "tokens_out", "api_calls", "errors",
            "cache_hit_rate", "rate_limited", "outages", "free_calls", "avg_latency",
            "avg_prompt_tokens", "throughput_tok_s", "estimated_cost",
        }


def test_calendar_reference_respects_prefiltered_and_empty_filter_sets():
    now = datetime(2026, 10, 9, 8, 0)
    window = calendar_window("day", 0, now)
    ref_end = window[2] + (window[1] - window[0])
    records = [
        _record(window[2], "alpha"),
        _record(window[2] + timedelta(hours=1), "beta"),
        _record(ref_end, "alpha"),
    ]
    alpha_records = [record for record in records if record["app"] == "alpha"]
    none_records = [record for record in records if record["app"] == "missing"]

    alpha = _compute_previous_period(alpha_records, "day", now, window)
    none = _compute_previous_period(none_records, "day", now, window)

    assert alpha["api_calls"] == 1
    assert none["api_calls"] == 0
    assert alpha["comparison"] == none["comparison"]
    assert alpha["comparison"]["mode"] == "elapsed"
