"""Stop classes and error types: additive counters in ``periods[p].stops`` and the ``stop_*`` series columns."""

from datetime import datetime, timedelta

from monitok.aggregator import SERIES_COLS, _compute_period, _compute_series, _empty_stops
from monitok.presenter import to_api_response

NOW = datetime(2026, 12, 8, 12, 0, 0)


def _rec(minutes_ago: int, status: int = 200, model: str = "m1", provider: str = "Anthropic", **extra) -> dict:
    ts = (NOW - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"ts": ts, "app": "a", "provider": provider, "model": model, "status": status,
            "latency_s": 1.0, "tokens_in": 10, "tokens_out": 5, "cost": 0.0, **extra}


def _stops(records, period="day"):
    return _compute_period(records, period, NOW)["stops"]


def test_stop_class_counts_and_percent_basis():
    recs = [_rec(5, stop_class="end"), _rec(6, stop_class="end"), _rec(7, stop_class="cut"),
            _rec(8, stop_class="refusal"), _rec(9, stop_class="tool"), _rec(10, stop_class="other"),
            _rec(11), _rec(12)]  # two rows from before the capture kept the field
    s = _stops(recs)
    assert s["by_class"] == {"end": 2, "cut": 1, "tool": 1, "refusal": 1, "other": 1}
    assert (s["ok_calls"], s["known"], s["unknown"]) == (8, 6, 2)
    (m,) = s["models"]
    assert (m["cut"], m["refusal"], m["known"]) == (1, 1, 6)


def test_stop_class_rows_without_field_are_unknown_not_counted():
    s = _stops([_rec(5), _rec(6)])
    assert (s["known"], s["unknown"], s["ok_calls"]) == (0, 2, 2)
    assert s["models"] == [] and sum(s["by_class"].values()) == 0


def test_stop_class_ignores_failed_calls():
    s = _stops([_rec(5, status=500, stop_class="cut"), _rec(6, stop_class="cut")])
    assert (s["by_class"]["cut"], s["known"], s["errors"]) == (1, 1, 1)


def test_stop_class_per_model_sorted_by_cut_and_refused():
    recs = [_rec(5, model="a", stop_class="end"), _rec(6, model="b", stop_class="cut"),
            _rec(7, model="b", stop_class="refusal"), _rec(8, model="a", stop_class="cut")]
    names = [m["model"] if "model" in m else m["name"] for m in _stops(recs)["models"]]
    assert names[0].endswith("b") and len(names) == 2


def test_stop_class_series_columns_are_additive_and_survive_the_presenter():
    recs = [_rec(5, stop_class="cut"), _rec(5, stop_class="refusal"), _rec(5, stop_class="end"), _rec(5)]
    table = _compute_series(recs, "1min")
    ix = {c: i for i, c in enumerate(table["cols"])}
    assert table["cols"] == list(SERIES_COLS)
    assert [sum(r[ix[c]] for r in table["rows"]) for c in ("stop_known", "stop_cut", "stop_refusal")] == [3, 1, 1]
    agg = {"day": _compute_period(recs, "day", NOW)}
    series = to_api_response({"periods": agg, "meta": {}}, "day")["periods"]["day"]["series"]
    ix = {c: i for i, c in enumerate(series["cols"])}
    assert sum(r[ix["stop_cut"]] for r in series["rows"]) == 1
    assert sum(r[ix["stop_known"]] for r in series["rows"]) == 3


def test_error_type_counts_by_type_and_status():
    recs = [_rec(5, status=529, error_type="overloaded_error"), _rec(6, status=529, error_type="overloaded_error"),
            _rec(7, status=429, error_type="rate_limit_error"), _rec(8, status=500), _rec(9)]
    s = _stops(recs)
    assert s["errors"] == 4 and s["error_types"] == {"overloaded_error": 2, "rate_limit_error": 1}
    assert s["error_types_unknown"] == 1
    assert s["by_status_type"] == {429: {"rate_limit_error": 1}, 500: {"unknown": 1}, 529: {"overloaded_error": 2}}


def test_error_type_empty_period_shape():
    assert _compute_period([], "day", NOW)["stops"] == _empty_stops()
