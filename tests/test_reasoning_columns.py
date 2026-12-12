"""Verbosity columns: reasoning present, absent (null) and a real 0 stay distinguishable.

Anthropic never reports reasoning tokens (folded into output tokens): its share must be
unknown, never 0 %. The parser marks presence, the aggregator counts reporting calls and
their output tokens, the `series` table carries both as additive columns, the presenter merges them.
"""

from __future__ import annotations

from datetime import datetime

from monitok import aggregator, parser_mitm
from monitok.aggregator import SERIES_COLS, _compute_period, _compute_series
from monitok.presenter import _resample_table

NOW = datetime(2026, 11, 17, 12, 0, 0)
IX = {c: i for i, c in enumerate(SERIES_COLS)}


def _raw(**kw) -> dict:
    base = {"ts": "2026-11-17T10:00:00", "provider": "openrouter", "model": "m", "status": 200,
            "prompt_tokens": 10, "completion_tokens": 100, "latency_s": 1.0, "app": "a"}
    base.update(kw)
    return base


def _rec(raw: dict) -> dict:
    return parser_mitm._to_record(raw)


def test_parser_tells_absent_null_and_zero_apart():
    absent, null, zero, pos = (_rec(_raw()), _rec(_raw(reasoning_tokens=None)),
                               _rec(_raw(reasoning_tokens=0)), _rec(_raw(reasoning_tokens=40)))
    assert [r["reasoning_reported"] for r in (absent, null, zero, pos)] == [False, False, True, True]
    assert [r["tokens_reasoning"] for r in (absent, null, zero, pos)] == [0, 0, 0, 40]


def _mixed() -> list[dict]:
    return [
        _rec(_raw(model="think", reasoning_tokens=40)),            # present
        _rec(_raw(model="think", reasoning_tokens=0)),             # real 0
        _rec(_raw(model="think", completion_tokens=300)),          # absent on part of the calls
        _rec(_raw(provider="anthropic", model="claude", completion_tokens=500)),  # never reported
    ]


def test_models_count_only_reporting_calls():
    models = {m["name"]: m for m in aggregator._compute_models(_mixed())}
    think = next(m for n, m in models.items() if n.endswith("think"))
    claude = next(m for n, m in models.items() if n.endswith("claude"))
    assert (think["api_calls"], think["reasoning_calls"], think["tokens_out_reporting"]) == (3, 2, 200)
    assert think["tokens_reasoning"] == 40
    assert think["tokens_out"] == 500  # all calls, so Out/call is not biased
    assert (claude["reasoning_calls"], claude["tokens_out_reporting"], claude["tokens_reasoning"]) == (0, 0, 0)


def test_real_zero_is_a_report_and_totals_agree():
    recs = [_rec(_raw(reasoning_tokens=0))]
    t = aggregator._totals_from_facts(aggregator._facts(recs))
    assert (t["reasoning_calls"], t["tokens_out_reporting"], t["tokens_reasoning"]) == (1, 100, 0)
    t = aggregator._totals_from_facts(aggregator._facts(_mixed()))
    assert (t["reasoning_calls"], t["tokens_out_reporting"]) == (2, 200)


def test_record_without_flag_reports_only_with_reasoning_tokens():
    plain = {"ts": "2026-11-17T10:00:00", "provider": "X", "model": "m", "tokens_out": 5, "tokens_reasoning": 0}
    with_r = dict(plain, tokens_reasoning=3)
    t = aggregator._totals_from_facts(aggregator._facts([plain, with_r]))
    assert (t["reasoning_calls"], t["tokens_out_reporting"]) == (1, 5)


def test_series_carries_additive_columns_and_resample_sums_them():
    table = _compute_series(_mixed(), "1h")
    cols = table["cols"]
    assert cols.index("tokens_out_reporting") == cols.index("reasoning_calls") + 1
    assert sum(r[IX["reasoning_calls"]] for r in table["rows"]) == 2
    assert sum(r[IX["tokens_out_reporting"]] for r in table["rows"]) == 200
    # two buckets merged into one group keep exact sums
    recs = [_rec(_raw(ts="2026-11-17T09:00:00", reasoning_tokens=5)), _rec(_raw(ts="2026-11-17T10:00:00", reasoning_tokens=0))]
    table = _compute_series(recs, "1h")
    out = _resample_table(table, ["2026-11-17 09:00", "2026-11-17 10:00"], 1)
    assert len(out["rows"]) == 1
    assert out["rows"][0][IX["reasoning_calls"]] == 2 and out["rows"][0][IX["tokens_out_reporting"]] == 200


def test_period_totals_and_app_models_expose_the_counters():
    p = _compute_period(_mixed(), "day", NOW)
    assert p["totals"]["reasoning_calls"] == 2
    models = p["apps"]["a"]["models"]
    assert sorted(m["reasoning_calls"] for m in models) == [0, 2]
    empty = _compute_period([], "day", NOW)
    assert empty["totals"]["reasoning_calls"] == 0 and empty["totals"]["tokens_out_reporting"] == 0
