"""Incremental ingest across UTC midnight

A dashboard left running must not lose the end of a day nor a whole day without
a request. The clock is moved by patching ``logfiles._utc_today``; nothing sleeps.
"""
import json
from datetime import date, datetime, timedelta

import pytest

from monitok import logfiles, store

DAY = date(2026, 3, 2)


def _line(ts: datetime) -> str:
    """One capture-shaped JSONL line with a usage row (a model is present)."""
    return json.dumps({
        "ts": ts.strftime("%Y-%m-%dT%H:%M:%S"), "host": "api.example.test",
        "provider": "deepseek", "app": "test", "method": "POST", "path": "/chat/completions",
        "status": 200, "latency_s": 0.5, "model": "deepseek-chat", "request_msgs": 1,
        "prompt_preview": "x", "prompt_tokens": 1000, "completion_tokens": 20,
    })


def _at(day: date, hour: int, minute: int = 0) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute)


def _write(log_dir, day: date, lines: list[str]) -> None:
    (log_dir / f"{day.isoformat()}.jsonl").write_text("".join(line + "\n" for line in lines))


def _append(path, line: str) -> None:
    with open(path, "a") as f:
        f.write(line + "\n")


@pytest.fixture
def logs(tmp_path, monkeypatch):
    """Empty LOG_DIR, empty index, and a movable UTC day; returns a helper to move it."""
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    monkeypatch.setattr(store, "LOG_DIR", str(log_dir))

    def move_to(day: date) -> None:
        monkeypatch.setattr(logfiles, "_utc_today", lambda: day)

    yield log_dir, move_to


def test_tail_of_the_last_day_and_the_next_two_days_are_counted(logs):
    log_dir, move_to = logs
    move_to(DAY)
    _write(log_dir, DAY, [_line(_at(DAY, 8)), _line(_at(DAY, 9))])
    assert store.ingest() == 2

    # Two days later, without a restart: the end of DAY, all of DAY+1 and DAY+2.
    _append(log_dir / f"{DAY.isoformat()}.jsonl", _line(_at(DAY, 23, 59)))
    _write(log_dir, DAY + timedelta(days=1), [_line(_at(DAY + timedelta(days=1), 10)),
                                             _line(_at(DAY + timedelta(days=1), 11))])
    _write(log_dir, DAY + timedelta(days=2), [_line(_at(DAY + timedelta(days=2), 0, 30))])
    move_to(DAY + timedelta(days=2))

    assert store.ingest() == 4

    # The index holds all six, in ts order.
    index_ts = [r["ts"] for r in store.records_since(0)]
    assert [t[:13] for t in index_ts[2:]] == ["2026-03-02T23", "2026-03-03T10", "2026-03-03T11", "2026-03-04T00"]
    assert index_ts == sorted(index_ts) and len(index_ts) == 6

    # A second poll with nothing new on disk adds nothing.
    assert store.ingest() == 0


def test_missing_day_in_the_middle_is_skipped(logs):
    log_dir, move_to = logs
    move_to(DAY)
    _write(log_dir, DAY, [_line(_at(DAY, 12))])
    store.ingest()

    # DAY+1 has no file at all (no request that day): that is normal, not an error.
    _write(log_dir, DAY + timedelta(days=2), [_line(_at(DAY + timedelta(days=2), 7))])
    move_to(DAY + timedelta(days=2))

    assert store.ingest() == 1
    assert [r["ts"] for r in store.records_since(0)][-1] == "2026-03-04T07:00:00"
    assert store.ingest() == 0


def test_a_day_already_compressed_is_not_read_again(logs):
    log_dir, move_to = logs
    move_to(DAY)
    _write(log_dir, DAY, [_line(_at(DAY, 12))])
    store.ingest()

    (log_dir / f"{(DAY + timedelta(days=1)).isoformat()}.jsonl.gz").write_bytes(b"")
    move_to(DAY + timedelta(days=1))
    assert store.ingest() == 0
    assert store.count() == 1
