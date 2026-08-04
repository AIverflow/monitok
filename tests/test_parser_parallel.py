"""Seeding speed: parallel parse, null-model prefilter, one overrides stat per pass."""
import json
import os

import pytest

from monitok import parser_mitm, pricing


def _line(ts: str, model: str | None = "deepseek-chat", preview: str = "hi", **extra) -> str:
    d = {"ts": ts, "host": "h", "provider": "deepseek", "app": "t", "status": 200, "latency_s": 0.5,
         "model": model, "request_msgs": 1, "prompt_preview": preview, "prompt_tokens": 100,
         "completion_tokens": 20, "cached_tokens": 0}
    d.update(extra)
    return json.dumps(d)


def _files(tmp_path, n_files: int = 4, per_file: int = 30) -> list[str]:
    paths = []
    for i in range(n_files):
        p = tmp_path / f"2026-10-{i + 1:02d}.jsonl"
        lines = []
        for j in range(per_file):
            lines.append(_line(f"2026-10-{i + 1:02d}T10:{j:02d}:00+00:00", preview=f"p{i}-{j}"))
            lines.append(_line(f"2026-10-{i + 1:02d}T11:{j:02d}:00+00:00", model=None))  # probe, skipped
        p.write_text("\n".join(lines) + "\n")
        paths.append(str(p))
    return paths


@pytest.fixture
def pool_allowed(monkeypatch):
    """The pool is skipped while other threads run (pytest/xdist have some); pretend there are none."""
    monkeypatch.setattr(parser_mitm.threading, "active_count", lambda: 1)


@pytest.mark.filterwarnings("ignore::DeprecationWarning")  # fork() in a process that has xdist threads
def test_parse_many_pool_matches_serial_loop(tmp_path, monkeypatch, pool_allowed):
    paths = _files(tmp_path)
    serial = [parser_mitm.parse(p, 0) for p in paths]
    monkeypatch.setattr(parser_mitm, "PARALLEL_MIN_BYTES", 0)
    monkeypatch.setattr(parser_mitm, "PARSE_WORKERS", 3)
    pooled = parser_mitm.parse_many(paths)
    assert pooled == serial  # same records, same order, same byte cursors
    assert sum(len(r) for r, _ in pooled) == 4 * 30


def test_parse_many_small_input_stays_serial(tmp_path, monkeypatch, pool_allowed):
    paths = _files(tmp_path, n_files=2, per_file=2)

    def boom(*a, **k):
        raise AssertionError("pool started for a tiny seed")

    monkeypatch.setattr(parser_mitm, "ProcessPoolExecutor", boom)
    assert parser_mitm.parse_many(paths) == [parser_mitm.parse(p, 0) for p in paths]


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_parse_many_reports_models_from_the_parent(tmp_path, monkeypatch, pool_allowed):
    paths = _files(tmp_path, n_files=2, per_file=3)
    seen = []
    monkeypatch.setattr(parser_mitm, "_note_model", lambda m: seen.append(m) or False)
    monkeypatch.setattr(parser_mitm, "PARALLEL_MIN_BYTES", 0)
    monkeypatch.setattr(parser_mitm, "PARSE_WORKERS", 2)
    parser_mitm.parse_many(paths)
    assert seen == ["deepseek-chat"]  # once, from this process (workers only collect)


def test_null_model_lines_are_skipped_but_text_inside_a_value_is_not(tmp_path):
    p = tmp_path / "2026-10-01.jsonl"
    p.write_text("\n".join([
        _line("2026-10-01T10:00:00+00:00", model=None),
        _line("2026-10-01T10:01:00+00:00", preview='the text "model": null is only text'),
        _line("2026-10-01T10:02:00+00:00", model=""),
    ]) + "\n")
    records, cursor = parser_mitm.parse(str(p), 0)
    assert [r["ts"] for r in records] == ["2026-10-01T10:01:00"]
    assert cursor == p.stat().st_size


def test_normalized_ts_handles_offsets_and_naive_values():
    assert parser_mitm._normalize_ts("2026-10-02T00:00:04.982575+00:00") == "2026-10-02T00:00:04"
    assert parser_mitm._normalize_ts("2026-10-02T01:30:00+02:00") == "2026-10-01T23:30:00"
    assert parser_mitm._normalize_ts("2026-10-02T10:00:00") == "2026-10-02T10:00:00"
    assert parser_mitm._normalize_ts("nope") is None


@pytest.fixture
def stat_count(tmp_path, monkeypatch):
    f = tmp_path / "ov.json"
    f.write_text(json.dumps({"overrides": []}))
    monkeypatch.setenv("MONITOK_PRICE_OVERRIDES_FILE", str(f))
    pricing._ov_cache = None
    calls = {"n": 0}
    real = os.stat

    def counting(path, *a, **k):
        if str(path) == str(f):
            calls["n"] += 1
        return real(path, *a, **k)

    monkeypatch.setattr(pricing.os, "stat", counting)
    yield calls, f
    pricing._ov_cache = None


def test_overrides_snapshot_stats_the_file_once(stat_count):
    calls, _ = stat_count
    with pricing.overrides_snapshot():
        for _ in range(500):
            pricing.load_overrides()
    assert calls["n"] == 1
    pricing.load_overrides()  # outside the block every call checks again
    pricing.load_overrides()
    assert calls["n"] == 3


def test_parse_checks_overrides_once_per_file_and_sees_edits_on_next_pass(stat_count, tmp_path):
    calls, ov = stat_count
    paths = _files(tmp_path, n_files=1, per_file=40)
    records, _ = parser_mitm.parse(paths[0], 0)
    assert len(records) == 40 and calls["n"] <= 2  # not one stat per record
    base = records[0]["cost"]
    ov.write_text(json.dumps({"overrides": [{"provider": "DeepSeek", "model": "deepseek-chat",
                                             "in": 50.0, "out": 50.0, "cache_read": 0}]}))
    assert parser_mitm.parse(paths[0], 0)[0][0]["cost"] != base  # next pass re-reads the file


def test_parse_many_stays_serial_when_other_threads_run(tmp_path, monkeypatch):
    paths = _files(tmp_path)
    monkeypatch.setattr(parser_mitm, "PARALLEL_MIN_BYTES", 0)
    monkeypatch.setattr(parser_mitm, "PARSE_WORKERS", 3)
    monkeypatch.setattr(parser_mitm.threading, "active_count", lambda: 2)

    def boom(*a, **k):
        raise AssertionError("forked with other threads running")

    monkeypatch.setattr(parser_mitm, "ProcessPoolExecutor", boom)
    assert parser_mitm.parse_many(paths) == [parser_mitm.parse(p, 0) for p in paths]
