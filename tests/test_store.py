"""SQLite request index: JSONL -> records table, per-day cursors, reindex, exact read-back."""
import gzip
import json
import os

import pytest

from monitok import db, logfiles, parser_mitm, store


def _line(ts: str, model: str = "deepseek-chat", **extra) -> str:
    d = {"ts": ts, "host": "api.deepseek.com", "provider": "deepseek", "app": "t", "peer": "127.0.0.1:1",
         "method": "POST", "path": "/chat/completions", "status": 200, "latency_s": 0.5, "model": model,
         "request_msgs": 1, "prompt_tokens": 100, "completion_tokens": 20, "cached_tokens": 0}
    d.update(extra)
    return json.dumps(d)


def _write(path, lines, end="\n"):
    path.write_text("\n".join(lines) + end)


def _parsed(log_dir) -> list[dict]:
    out = []
    for p in logfiles.list_logs(str(log_dir)):
        out += parser_mitm.parse(p, 0)[0]
    return out


def _all() -> list[dict]:
    return store.records_since(0)


@pytest.fixture
def logs(tmp_path):
    d = tmp_path / "logs"
    d.mkdir()
    return d


def test_roundtrip_equals_parser_and_extra(logs):
    lim = [{"window": "5h", "used_pct": 19.0, "resets_at": 1796525400, "status": "allowed"}]
    _write(logs / "2026-10-01.jsonl", [
        _line("2026-10-01T10:00:00.5+00:00"),
        _line("2026-10-01T10:00:01+00:00", provider="anthropic", model="claude-x", limits=lim, key_fp="ab",
              reasoning_tokens=0, cache_read_input_tokens=5),
        _line("2026-10-01T10:00:02+00:00", provider="openrouter", model="a/b",
              reported_cost_usd=0, reported_cost_source="openrouter.usage.cost"),
        _line("2026-10-01T10:00:03+00:00", model=None),  # probe, skipped
    ])
    assert store.ingest(str(logs)) == 3
    got = _all()
    want = _parsed(logs)
    assert got == want
    for g, w in zip(got, want):
        assert list(g) == list(w)
        assert [type(v) for v in g.values()] == [type(v) for v in w.values()]
    assert "limits" not in got[0] and got[1]["limits"] == lim
    assert type(got[2]["cost"]) is int  # an int charge stays an int
    extra = json.loads(db.connect().execute("SELECT extra FROM records WHERE seq = 0").fetchone()[0])
    assert extra == {"host": "api.deepseek.com", "peer": "127.0.0.1:1", "method": "POST", "path": "/chat/completions"}


def test_incremental_append_and_partial_line(logs):
    p = logs / "2026-10-01.jsonl"
    full = _line("2026-10-01T10:00:01+00:00")
    p.write_text(_line("2026-10-01T10:00:00+00:00") + "\n" + full[:40])  # last line half written
    assert store.ingest(str(logs)) == 1
    off = db.connect().execute("SELECT byte_offset FROM days").fetchone()[0]
    assert off == len(_line("2026-10-01T10:00:00+00:00")) + 1
    assert store.ingest(str(logs)) == 0
    with open(p, "a") as f:
        f.write(full[40:] + "\n" + _line("2026-10-01T10:00:02+00:00") + "\n")
    assert store.ingest(str(logs)) == 2
    assert _all() == _parsed(logs)
    lines = [r[0] for r in db.connect().execute("SELECT seq FROM records ORDER BY seq")]
    assert lines == [0, 1, 2]


def test_gzip_keeps_state_no_reimport(logs, monkeypatch):
    p = logs / "2026-10-01.jsonl"
    _write(p, [_line(f"2026-10-01T10:00:0{i}+00:00") for i in range(3)])
    assert store.ingest(str(logs)) == 3
    before = _all()
    monkeypatch.setattr(logfiles, "_utc_today", lambda: __import__("datetime").date(2026, 10, 20))
    assert logfiles.housekeeping(str(logs), 7)["compressed"] == ["2026-10-01.jsonl"]
    assert not p.exists()
    assert store.ingest(str(logs)) == 0
    assert _all() == before
    assert db.connect().execute("SELECT gz FROM days").fetchone()[0] == 1
    assert store.ingest(str(logs)) == 0


def test_gzip_after_partial_line_reads_the_rest(logs, monkeypatch):
    p = logs / "2026-10-01.jsonl"
    last = _line("2026-10-01T10:00:01+00:00")
    p.write_text(_line("2026-10-01T10:00:00+00:00") + "\n" + last[:30])
    assert store.ingest(str(logs)) == 1
    with open(p, "a") as f:
        f.write(last[30:] + "\n")
    with open(p, "rb") as src, gzip.open(str(p) + ".gz", "wb") as dst:
        dst.write(src.read())
    p.unlink()
    assert store.ingest(str(logs)) == 1
    assert _all() == _parsed(logs)


def test_truncated_file_reindexes_the_day(logs):
    p = logs / "2026-10-01.jsonl"
    other = logs / "2026-10-02.jsonl"
    _write(p, [_line(f"2026-10-01T10:00:0{i}+00:00") for i in range(3)])
    _write(other, [_line("2026-10-02T10:00:00+00:00")])
    assert store.ingest(str(logs)) == 4
    _write(p, [_line("2026-10-01T11:00:00+00:00")])  # shorter: truncated / replaced
    assert store.ingest(str(logs)) == 1
    assert _all() == _parsed(logs)
    assert [r["ts"] for r in _all()] == ["2026-10-01T11:00:00", "2026-10-02T10:00:00"]


def test_day_gone_keeps_rows(logs):
    p = logs / "2026-10-01.jsonl"
    _write(p, [_line("2026-10-01T10:00:00+00:00")])
    store.ingest(str(logs))
    p.unlink()
    assert store.ingest(str(logs)) == 0
    assert len(_all()) == 1


def test_equal_ts_order_across_days_indexed_late(logs):
    # Same second in two files; the earlier day is indexed after the later one.
    ts = "2026-10-02T00:00:00+00:00"
    _write(logs / "2026-10-02.jsonl", [_line(ts, app="b1"), _line(ts, app="b2")])
    store.ingest(str(logs))
    _write(logs / "2026-10-01.jsonl", [_line(ts, app="a1"), _line(ts, app="a2")])
    store.ingest(str(logs))
    assert [r["app"] for r in _all()] == ["a1", "a2", "b1", "b2"]
    want = sorted(_parsed(logs), key=lambda r: r["ts"])  # stable: file order kept
    assert _all() == want


def test_parser_version_change_rebuilds(logs, monkeypatch):
    _write(logs / "2026-10-01.jsonl", [_line("2026-10-01T10:00:00+00:00")])
    store.ingest(str(logs))
    db.connect().execute("UPDATE records SET app = 'stale'")
    db.connect().commit()
    assert store.ingest(str(logs)) == 0
    monkeypatch.setattr(parser_mitm, "PARSER_VERSION", parser_mitm.PARSER_VERSION + 1)
    assert store.ingest(str(logs)) == 1
    assert _all()[0]["app"] == "t"
    assert db.get_meta(db.connect(), "parser_version") == str(parser_mitm.PARSER_VERSION)


def test_reindex_and_window(logs):
    _write(logs / "2026-10-01.jsonl", [_line(f"2026-10-01T10:00:0{i}+00:00") for i in range(4)])
    store.ingest(str(logs))
    assert store.reindex(str(logs)) == 4
    assert store.count() == 4
    from datetime import datetime
    got = store.records_since(datetime(2026, 10, 1, 10, 0, 1), datetime(2026, 10, 1, 10, 0, 3))
    assert [r["ts"] for r in got] == ["2026-10-01T10:00:01", "2026-10-01T10:00:02"]


def test_insert_records_appends_in_order(logs):
    _write(logs / "2026-10-01.jsonl", [_line("2026-10-01T10:00:00+00:00"), _line("2026-10-01T10:00:00+00:00", app="z")])
    recs = _parsed(logs)
    store.insert_records(recs)
    store.insert_records(recs[:1])
    assert [r["app"] for r in _all()] == ["t", "z", "t"]


def test_columns_match_parser_record():
    rec = parser_mitm.parse.__globals__["_to_record"](json.loads(_line("2026-10-01T10:00:00+00:00")))
    assert set(rec) == set(store.FIELDS)


def test_no_connection_across_fork(logs, monkeypatch):
    for i in range(3):
        _write(logs / f"2026-10-0{i + 1}.jsonl", [_line(f"2026-10-0{i + 1}T10:00:00+00:00")])
    seen = []
    real = parser_mitm.parse_many

    def spy(paths, with_extras=False):
        seen.append(db._conn)
        return real(paths, with_extras)

    monkeypatch.setattr(parser_mitm, "parse_many", spy)
    db.connect()
    store.ingest(str(logs))
    assert seen == [None]
    assert os.path.exists(db.DB_FILE)


def test_rewrite_with_longer_content_reindexes_the_day(logs):
    p = logs / "2026-10-01.jsonl"
    _write(p, [_line(f"2026-10-01T10:00:0{i}+00:00", app="old") for i in range(2)])
    assert store.ingest(str(logs)) == 2
    _write(p, [_line(f"2026-10-01T12:00:0{i}+00:00", app="new") for i in range(3)])  # longer, other content
    assert store.ingest(str(logs)) == 3
    assert [r["app"] for r in _all()] == ["new"] * 3
    assert _all() == _parsed(logs)


def test_same_size_same_mtime_rewrite_reindexes_the_day(logs):
    p = logs / "2026-10-01.jsonl"
    _write(p, [_line("2026-10-01T10:00:00+00:00", app="aaa")])
    st = os.stat(p)
    store.ingest(str(logs))
    _write(p, [_line("2026-10-01T10:00:00+00:00", app="bbb")])
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns))
    assert os.path.getsize(p) == st.st_size
    assert store.ingest(str(logs)) == 1
    assert [r["app"] for r in _all()] == ["bbb"]


def test_corrupt_gz_new_day_is_skipped(logs, caplog):
    _write(logs / "2026-10-02.jsonl", [_line("2026-10-02T10:00:00+00:00")])
    good = gzip.compress((_line("2026-10-03T10:00:00+00:00") + "\n").encode())
    (logs / "2026-10-01.jsonl.gz").write_bytes(good[:len(good) // 2])  # cut gzip stream
    (logs / "2026-10-03.jsonl.gz").write_bytes(good)
    assert store.ingest(str(logs)) == 2
    assert [r["ts"][:10] for r in _all()] == ["2026-10-02", "2026-10-03"]
    assert "2026-10-01.jsonl.gz" in caplog.text
    days = [d for (d,) in db.connect().execute("SELECT day FROM days ORDER BY day")]
    assert days == ["2026-10-02", "2026-10-03"]  # the bad day is tried again next time


def test_edge_types_roundtrip(logs):
    _write(logs / "2026-10-01.jsonl", [
        # OpenRouter charge 0 (int) on an unknown model: cost int, label actual
        _line("2026-10-01T10:00:00+00:00", provider="openrouter", model="nobody/none",
              reported_cost_usd=0, reported_cost_source="openrouter.usage.cost", latency_s=2),
        # int charge > 0 on an unknown model: all of it in cost_unsplit, an int
        _line("2026-10-01T10:00:01+00:00", provider="openrouter", model="nobody/none",
              reported_cost_usd=3, reported_cost_source="openrouter.usage.cost"),
        # float charge, junk/None fields coerced by the parser
        _line("2026-10-01T10:00:02+00:00", provider="openrouter", model="nobody/none",
              reported_cost_usd=0.125, reported_cost_source="openrouter.usage.cost",
              latency_s=None, status=None, key_fp=None, request_msgs="x", reasoning_tokens=None),
        # estimated (priced) row with a float latency and a key fingerprint
        _line("2026-10-01T10:00:03+00:00", latency_s=1.25, key_fp="abc", reasoning_tokens=7),
    ])
    store.ingest(str(logs))
    got, want = _all(), _parsed(logs)
    assert got == want
    for g, w in zip(got, want):
        assert {k: type(v) for k, v in g.items()} == {k: type(v) for k, v in w.items()}
    a, b, c, d = got
    assert type(a["cost"]) is int and a["cost"] == 0 and a["price_label"] == "actual"
    assert type(a["latency_s"]) is float and a["latency_s"] == 2.0
    assert type(b["cost"]) is int and type(b["cost_unsplit"]) is int and b["cost_unsplit"] == 3
    assert type(c["cost"]) is float and c["key_fp"] is None and c["status"] == 0 and c["request_msgs"] == 0
    assert c["reasoning_reported"] is False and d["reasoning_reported"] is True
    assert type(d["cost"]) is float and d["key_fp"] == "abc" and d["latency_s"] == 1.25
    assert all(type(r[k]) is int for r in got for k in ("tokens_in", "tokens_out", "tokens_reasoning"))


def test_records_where_is_a_filtered_records_since(logs):
    _write(logs / "2026-10-01.jsonl", [_line(f"2026-10-01T10:00:0{i}+00:00", app="z" if i % 2 else "t")
                                       for i in range(6)])
    store.ingest(str(logs))
    from datetime import datetime
    start = datetime(2026, 10, 1, 10, 0, 1)
    want = [r for r in store.records_since(start) if r["app"] == "z"]
    assert store.records_where(start, "app = ?", ("z",)) == want and len(want) == 3


def _race_worker(log_dir: str, barrier, full_every: int, out) -> None:
    try:
        barrier.wait(10)
        for i in range(4):
            if full_every and i % full_every == 0:
                store.reindex(log_dir)
            else:
                store.ingest(log_dir)
        out.put(None)
    except BaseException:  # noqa: BLE001 - reported to the parent
        import traceback
        out.put(traceback.format_exc())


@pytest.mark.parametrize("full_every", [0, 2])
def test_concurrent_ingest_two_processes(logs, full_every):
    import multiprocessing as mp
    total = 0
    for d in range(1, 7):
        n = 300 + d
        _write(logs / f"2026-10-0{d}.jsonl", [_line(f"2026-10-0{d}T10:{i // 60:02d}:{i % 60:02d}+00:00")
                                               for i in range(n)])
        total += n
    db.close()  # fork with no SQLite handle open
    ctx = mp.get_context("fork")
    barrier, out = ctx.Barrier(2), ctx.Queue()
    procs = [ctx.Process(target=_race_worker, args=(str(logs), barrier, full_every if k else 0, out))
             for k in range(2)]
    for p in procs:
        p.start()
    errors = [out.get(timeout=60) for _ in procs]
    for p in procs:
        p.join(30)
    assert errors == [None, None]
    store.ingest(str(logs))
    conn = db.connect()
    assert conn.execute("SELECT COUNT(*) FROM records").fetchone()[0] == total
    assert conn.execute("SELECT COUNT(*) FROM (SELECT day, seq FROM records GROUP BY day, seq "
                        "HAVING COUNT(*) > 1)").fetchone()[0] == 0


def test_v5_migration_and_reindex(logs):
    """v5: call_hash renamed, optional fact columns exist; facts survive ingest and reindex; absent = no key."""
    conn = db.connect()
    cols = {r[1] for r in conn.execute("PRAGMA table_info(records)")}
    assert {"call_hash", "session_id", "session_src", "cache_write_5m", "cache_write_1h", "reasoning",
            "reasoning_level", "stop_reason", "stop_class", "error_type"} <= cols
    assert db.schema_version(conn) >= 5
    _write(logs / "2026-08-01.jsonl", [
        _line("2026-08-01T10:00:00+00:00", session_id="s1", session_src="opencode", cache_write_5m=0,
              cache_write_1h=9, reasoning="budget:2000", stop_reason="end_turn", error_type="e"),
        _line("2026-08-01T10:01:00+00:00")])
    store.ingest(str(logs))
    want = _parsed(logs)
    got = _all()
    assert got == want
    assert got[0]["stop_class"] == "end" and got[0]["reasoning_level"] == "budget:2000"
    assert "session_id" not in got[1] and "call_hash" in got[1]
    store.reindex(str(logs))
    assert _all() == want


def test_v5_migration_from_v4(tmp_path):
    """A v4 index (old session_id = call hash) migrates in place: the column is renamed, new ones are NULL."""
    import sqlite3
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    for fn in db._MIGRATIONS[:4]:
        fn(conn)
    db.set_meta(conn, "schema_version", "4")
    conn.commit()
    assert db.migrate(conn) == 1
    cols = {r[1] for r in conn.execute("PRAGMA table_info(records)")}
    assert "call_hash" in cols and "session_src" in cols
    assert db.schema_version(conn) == 5
    assert db.migrate(conn) == 0
