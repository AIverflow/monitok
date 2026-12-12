"""aggregator.cache_breaks: classes, threshold, cap, session gap, reasoning_changed, rows without session."""
from datetime import datetime, timedelta

from monitok import aggregator
from monitok.aggregator import cache_breaks

T0 = datetime(2026, 12, 1, 10, 0, 0)


def _rec(minutes, **kw):
    r = {"ts": (T0 + timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%S"), "app": "cc", "provider": "Anthropic",
         "model": "claude-haiku-4-5", "status": 200, "tokens_in": 10, "tokens_cache_read": 0, "tokens_cache_hit": 0,
         "tokens_cache_write": 1000, "request_msgs": 5}
    r.update(kw)
    return r


def _rows(res):
    return [dict(zip(res["cols"], r)) for r in res["rows"]]


def test_classes_and_threshold():
    recs = [
        _rec(0, tokens_cache_read=9000),                       # share 0.9 -> fresh, not listed
        _rec(1, tokens_cache_read=7000, tokens_in=1000, tokens_cache_write=2000),   # 0.7 partial
        _rec(2, request_msgs=2),                               # new
        _rec(3, request_msgs=3),                               # miss
        _rec(4, tokens_cache_read=8000, tokens_in=1000, tokens_cache_write=1000),   # exactly 0.8 -> not listed
        _rec(5, status=500),                                   # error, not listed
        _rec(6, tokens_in=0, tokens_cache_write=0),            # prompt 0
    ]
    res = cache_breaks(recs, T0 - timedelta(days=1))
    assert [r["class"] for r in _rows(res)] == ["partial", "new", "miss"] and res["total"] == 3
    assert _rows(res)[0]["share"] == 0.7 and _rows(res)[2]["written"] == 1000
    assert _rows(res)[2]["extra_cost"] > 0   # haiku has a rate


def test_hit_counts_as_cache():
    res = cache_breaks([_rec(0, tokens_cache_hit=9000)], T0 - timedelta(days=1))
    assert res["rows"] == []


def test_unpriced_model_extra_cost_null():
    res = cache_breaks([_rec(0, model="no-such-model-xyz", provider="Nowhere")], T0 - timedelta(days=1))
    assert _rows(res)[0]["extra_cost"] is None


def test_cap_keeps_newest_total_exact(monkeypatch):
    monkeypatch.setattr(aggregator, "CACHE_BREAK_MAX_ROWS", 3)
    res = cache_breaks([_rec(i) for i in range(10)], T0 - timedelta(days=1))
    assert res["total"] == 10 and len(res["rows"]) == 3
    assert [r[0] for r in res["rows"]] == [_rec(i)["ts"] for i in (7, 8, 9)]


def test_session_gap_over_all_records_and_kind():
    recs = [
        _rec(0, session_id="s", tokens_cache_read=9000),       # fresh, still the previous call
        _rec(3, session_id="s"),                               # gap 180 s -> changed
        _rec(20, session_id="s"),                              # gap 17 min -> expired (5 min ttl)
        _rec(40, session_id="s", cache_write_1h=1000),         # gap 20 min, 1 h write -> changed
        _rec(200, session_id="s", cache_write_1h=1000),        # gap 160 min -> expired
    ]
    rows = _rows(cache_breaks(recs, T0 - timedelta(days=1)))
    assert [(r["gap_s"], r["gap_kind"]) for r in rows] == [(180.0, "changed"), (1020.0, "expired"), (1200.0, "changed"), (9600.0, "expired")]
    assert rows[2]["write_1h"] == 1000


def test_first_call_of_session_in_window_has_no_gap_and_window_bounds():
    recs = [_rec(-10, session_id="s"), _rec(5, session_id="s")]
    rows = _rows(cache_breaks(recs, T0))   # the earlier call is out of the window
    assert len(rows) == 1 and rows[0]["gap_s"] is None and rows[0]["gap_kind"] is None


def test_reasoning_changed():
    recs = [_rec(0, session_id="s", reasoning_level="high"), _rec(1, session_id="s", reasoning_level="high"),
            _rec(2, session_id="s", reasoning_level="low"), _rec(3, session_id="s")]
    assert [r["reasoning_changed"] for r in _rows(cache_breaks(recs, T0 - timedelta(days=1)))] == [None, False, True, None]


def test_rows_without_session_no_error():
    res = cache_breaks([_rec(0), _rec(1)], T0 - timedelta(days=1))
    for r in _rows(res):
        assert r["session_id"] is None and r["gap_s"] is None and r["gap_kind"] is None and r["reasoning_changed"] is None and r["write_1h"] is None


def test_keep_scopes_rows_not_gaps():
    recs = [_rec(0, session_id="s", app="a"), _rec(2, session_id="s", app="b")]
    rows = _rows(cache_breaks(recs, T0 - timedelta(days=1), keep=lambda r: r["app"] == "b"))
    assert len(rows) == 1 and rows[0]["gap_s"] == 120.0
