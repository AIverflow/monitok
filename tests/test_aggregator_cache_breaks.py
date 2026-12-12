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


def test_cap_counts_new_apart_from_partial_and_miss(monkeypatch):
    # a burst of recent "new" calls must not push older partial/miss breaks out of the rows
    monkeypatch.setattr(aggregator, "CACHE_BREAK_MAX_ROWS", 3)
    recs = [_rec(i) for i in range(4)] + [_rec(10 + i, request_msgs=1) for i in range(5)]
    res = cache_breaks(recs, T0 - timedelta(days=1))
    rows = _rows(res)
    assert res["total"] == 9
    assert [r["ts"] for r in rows if r["class"] == "miss"] == [_rec(i)["ts"] for i in (1, 2, 3)]
    assert [r["ts"] for r in rows if r["class"] == "new"] == [_rec(10 + i)["ts"] for i in (2, 3, 4)]
    assert [r["ts"] for r in rows] == sorted(r["ts"] for r in rows)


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
    rows = _rows(res)
    assert rows[0]["gap_s"] is None and rows[0]["gap_src"] is None
    for r in rows:
        assert r["session_id"] is None and r["reasoning_changed"] is None and r["write_1h"] is None


def test_no_session_falls_back_to_same_app_provider_model():
    recs = [_rec(0), _rec(2), _rec(12), _rec(13, app="other")]
    rows = _rows(cache_breaks(recs, T0 - timedelta(days=1)))
    assert [(r["gap_s"], r["gap_kind"], r["gap_src"]) for r in rows] == [
        (None, None, None), (120.0, "changed", "proxy"), (600.0, "expired", "proxy"), (None, None, None)]
    assert rows[1]["resent"] == 10 + 1000


def test_session_gap_src():
    rows = _rows(cache_breaks([_rec(0, session_id="s"), _rec(1, session_id="s")], T0 - timedelta(days=1)))
    assert rows[1]["gap_src"] == "session"


def test_keep_scopes_rows_not_gaps():
    recs = [_rec(0, session_id="s", app="a"), _rec(2, session_id="s", app="b")]
    rows = _rows(cache_breaks(recs, T0 - timedelta(days=1), keep=lambda r: r["app"] == "b"))
    assert len(rows) == 1 and rows[0]["gap_s"] == 120.0


def test_series_break_columns_match_cache_breaks():
    recs = [
        _rec(0, tokens_cache_read=9000),
        _rec(1, tokens_cache_read=7000, tokens_in=1000, tokens_cache_write=2000),   # partial
        _rec(2, request_msgs=2),                                                     # new, excluded
        _rec(3, request_msgs=3),                                                     # miss
        _rec(4, status=500),
        _rec(5, request_msgs=4, model="unpriced-model-x"),                           # miss, no rate
    ]
    res = cache_breaks(recs, T0 - timedelta(days=1))
    kept = [r for r in _rows(res) if r["class"] != "new"]
    series = aggregator._compute_series(recs, "day")
    rows = [dict(zip(series["cols"], r)) for r in series["rows"]]
    assert series["cols"][-3:] == ["break_calls", "break_resent", "break_extra"]
    assert sum(r["break_calls"] for r in rows) == len(kept) == 3
    assert sum(r["break_resent"] for r in rows) == sum(r["resent"] for r in kept)
    assert abs(sum(r["break_extra"] for r in rows) - sum(r["extra_cost"] or 0 for r in kept)) < 1e-9
    assert all(r["class"] != "new" for r in kept) and len(_rows(res)) == 4


def test_cache_break_models_per_cause():
    recs = [
        _rec(0, session_id="a"),                       # first, miss
        _rec(1, session_id="a"),                       # changed, miss
        _rec(2, session_id="a", request_msgs=1),       # changed, new -> excluded
        _rec(300, session_id="a"),                     # expired, miss
        _rec(301, session_id="a", tokens_cache_read=7000, tokens_in=1000, tokens_cache_write=2000),  # changed, partial
        _rec(5, session_id="b", model="unpriced-model-x"),   # first, no rate
        _rec(6, session_id="a", status=500),
    ]
    res = aggregator.cache_break_models(recs, T0 - timedelta(days=1))
    assert res["cols"] == ["provider", "model", "cause", "breaks", "resent", "extra"]
    rows = {(r["model"], r["cause"]): r for r in _rows(res)}
    assert set(rows) == {("claude-haiku-4-5", "first"), ("claude-haiku-4-5", "changed"),
                         ("claude-haiku-4-5", "expired"), ("unpriced-model-x", "first")}
    assert len(res["rows"]) == 4
    ch = rows[("claude-haiku-4-5", "changed")]
    assert ch["breaks"] == 2 and ch["resent"] == 1010 + 3000
    assert rows[("unpriced-model-x", "first")]["extra"] == 0
    full = _rows(cache_breaks(recs, T0 - timedelta(days=1)))
    want = sum(r["extra_cost"] or 0 for r in full if r["class"] != "new")
    assert abs(sum(r["extra"] for r in _rows(res)) - want) < 1e-9
    assert sum(r["breaks"] for r in _rows(res)) == len([r for r in full if r["class"] != "new"])


def test_cache_break_models_keep_and_no_cap(monkeypatch):
    monkeypatch.setattr(aggregator, "CACHE_BREAK_MAX_ROWS", 2)
    recs = [_rec(i, session_id="a") for i in range(5)] + [_rec(9, provider="Other", model="m")]
    since = T0 - timedelta(days=1)
    assert len(cache_breaks(recs, since)["rows"]) == 2
    res = _rows(aggregator.cache_break_models(recs, since, keep=lambda r: r["provider"] == "Anthropic"))
    assert sum(r["breaks"] for r in res) == 5 and {r["provider"] for r in res} == {"Anthropic"}
