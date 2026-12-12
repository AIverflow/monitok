"""Plain and gzip capture logs: same records, housekeeping rules."""
import gzip
import json
import os
import shutil
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from monitok import logfiles, parser_mitm, server, store

_TMP = Path(__file__).parent.parent / "tmp"


@pytest.fixture
def logdir():
    _TMP.mkdir(exist_ok=True)
    d = tempfile.mkdtemp(dir=_TMP, prefix="logs-")
    yield Path(d)
    shutil.rmtree(d, ignore_errors=True)


def _day(n: int) -> str:
    return (datetime.now(timezone.utc).date() - timedelta(days=n)).isoformat()


def _write(d: Path, day: str, n: int = 5, gz: bool = False) -> Path:
    lines = []
    for j in range(n):
        lines.append(json.dumps({"ts": f"{day}T10:{j:02d}:00+00:00", "provider": "deepseek", "app": "t",
                                 "status": 200, "latency_s": 0.5, "model": "deepseek-chat",
                                 "prompt_preview": f"p{j}", "prompt_tokens": 100, "completion_tokens": 20}))
        lines.append(json.dumps({"ts": f"{day}T11:{j:02d}:00+00:00", "model": None, "provider": "x"}))
    data = ("\n".join(lines) + "\n").encode()
    p = d / (f"{day}.jsonl.gz" if gz else f"{day}.jsonl")
    if gz:
        with gzip.open(p, "wb") as f:
            f.write(data)
    else:
        p.write_bytes(data)
    return p


def test_gz_and_plain_give_same_records(logdir):
    a, b = logdir / "a", logdir / "b"
    a.mkdir(), b.mkdir()
    _write(a, "2026-10-01")
    _write(b, "2026-10-01", gz=True)
    plain = parser_mitm.parse(str(a / "2026-10-01.jsonl"), 0)[0]
    packed = parser_mitm.parse(str(b / "2026-10-01.jsonl.gz"), 0)[0]
    assert len(plain) == 5 and plain == packed


def test_parse_many_reads_gz_in_pool(logdir, monkeypatch):
    monkeypatch.setattr(parser_mitm.threading, "active_count", lambda: 1)
    monkeypatch.setattr(parser_mitm, "PARALLEL_MIN_BYTES", 0)
    monkeypatch.setattr(parser_mitm, "PARSE_WORKERS", 2)
    paths = [str(_write(logdir, f"2026-10-0{i}", gz=(i % 2 == 0))) for i in (1, 2, 3, 4)]
    pooled = parser_mitm.parse_many(paths)
    assert [r for r, _ in pooled] == [parser_mitm.parse(p, 0)[0] for p in paths]
    assert all(len(r) == 5 for r, _ in pooled)


def test_housekeeping_compresses_old_never_recent(logdir):
    for n in (0, 1, 2, 10):
        _write(logdir, _day(n))
    (logdir / f"skipped-{_day(10)}.json").write_text("{}")
    done = logfiles.housekeeping(str(logdir), 1)  # 1 is raised to 2 days
    assert sorted(done["compressed"]) == sorted([f"{_day(2)}.jsonl", f"{_day(10)}.jsonl"])
    assert (logdir / f"{_day(0)}.jsonl").exists() and (logdir / f"{_day(1)}.jsonl").exists()
    assert not (logdir / f"{_day(10)}.jsonl").exists() and (logdir / f"{_day(10)}.jsonl.gz").exists()
    assert (logdir / f"skipped-{_day(10)}.json").exists()
    assert not list(logdir.glob("*.gz.tmp"))


def test_gzip_zero_means_never(logdir):
    _write(logdir, _day(30))
    assert logfiles.housekeeping(str(logdir), 0) == {"purged": [], "compressed": []}
    assert (logdir / f"{_day(30)}.jsonl").exists()


def test_duplicate_plain_and_gz_read_once(logdir, caplog):
    _write(logdir, "2026-10-01")
    _write(logdir, "2026-10-01", gz=True)
    with caplog.at_level("WARNING"):
        paths = logfiles.list_logs(str(logdir))
    assert paths == [str(logdir / "2026-10-01.jsonl.gz")]
    assert "both present" in caplog.text
    assert logfiles.housekeeping(str(logdir), 7)["compressed"] == []  # leaves the pair alone


def test_purge_off_by_default(logdir, monkeypatch):
    monkeypatch.delenv("MONITOK_PURGE_AFTER_DAYS", raising=False)
    monkeypatch.delenv("MONITOK_GZIP_AFTER_DAYS", raising=False)
    assert logfiles.settings_from_env() == (7, None)
    _write(logdir, _day(400))
    done = logfiles.housekeeping(str(logdir), *logfiles.settings_from_env())
    assert done["purged"] == [] and done["compressed"] == [f"{_day(400)}.jsonl"]
    assert (logdir / f"{_day(400)}.jsonl.gz").exists()


def test_purge_when_set_keeps_skipped_and_recent(logdir):
    _write(logdir, _day(40), gz=True)
    _write(logdir, _day(1))
    (logdir / f"skipped-{_day(40)}.json").write_text("{}")
    done = logfiles.housekeeping(str(logdir), 0, 30)
    assert done["purged"] == [f"{_day(40)}.jsonl.gz"]
    assert (logdir / f"skipped-{_day(40)}.json").exists() and (logdir / f"{_day(1)}.jsonl").exists()


def test_unwritable_dir_compresses_nothing(logdir, monkeypatch, caplog):
    _write(logdir, _day(30))
    monkeypatch.setattr(os, "access", lambda *a, **k: False)
    with caplog.at_level("WARNING"):
        assert logfiles.housekeeping(str(logdir), 7)["compressed"] == []
    assert "not readable and writable" in caplog.text


def test_ingest_all_same_totals_plain_or_gz(logdir, monkeypatch):
    _write(logdir, "2026-10-01")
    _write(logdir, "2026-10-02", gz=True)
    monkeypatch.setattr(server, "LOG_DIR", str(logdir))
    assert server.DashboardHandler.ingest() == 10
    recs = store.records_since(0)
    assert len(recs) == 10
    assert [r["ts"][:10] for r in recs] == ["2026-10-01"] * 5 + ["2026-10-02"] * 5
