"""A last line without a newline is still being written: not read, not skipped."""

import json
import multiprocessing
import os

from monitok.parser_mitm import parse

LINE = json.dumps({"ts": "2026-11-20T10:00:00Z", "model": "m", "provider": "deepseek",
                   "prompt_tokens": 1, "completion_tokens": 2}) + "\n"


def test_half_line_waits_for_its_end(tmp_path):
    p = str(tmp_path / "2026-11-20.jsonl")
    half = len(LINE) // 2
    with open(p, "w") as f:
        f.write(LINE + LINE[:half])
    recs, cur = parse(p, 0)
    assert len(recs) == 1 and cur == len(LINE.encode())
    with open(p, "a") as f:
        f.write(LINE[half:])
    recs, cur = parse(p, cur)
    assert len(recs) == 1 and cur == 2 * len(LINE.encode())


def _writer(path, n, tag):
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    for i in range(n):
        os.write(fd, (json.dumps({"ts": "2026-11-20T10:00:00Z", "model": "m", "provider": "deepseek",
                                  "prompt_tokens": i, "completion_tokens": 1, "source": tag}) + "\n").encode())
    os.close(fd)


def test_two_writers(tmp_path):
    p = str(tmp_path / "2026-11-20.jsonl")
    procs = [multiprocessing.Process(target=_writer, args=(p, 2000, t)) for t in ("a", "b")]
    for pr in procs:
        pr.start()
    for pr in procs:
        pr.join()
    recs, _ = parse(p, 0)
    assert len(recs) == 4000


def test_nul_line_silent_and_broken_lines_warned_once(tmp_path, caplog):
    p = str(tmp_path / "2026-11-20.jsonl")
    with open(p, "wb") as f:
        f.write(LINE.encode())
        f.write(b"\x00" * 64 + b"\n")  # machine stopped mid-write: zeros
        f.write(b"{not json\n")
        f.write(LINE.encode())
        f.write(b"[1, 2]\n")  # valid JSON, not an object
        f.write(LINE.encode())
    with caplog.at_level("WARNING", logger="monitok.parser_mitm"):
        recs, cur = parse(p, 0)
    assert len(recs) == 3
    assert cur == os.path.getsize(p)
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1
    assert "skipped 2 malformed lines" in warnings[0] and "first: 3" in warnings[0]
    assert "\x00" not in warnings[0]


def test_nuls_then_full_line_is_kept_without_warning(tmp_path, caplog):
    p = str(tmp_path / "2026-11-20.jsonl")
    with open(p, "wb") as f:
        f.write(b"\x00" * 200 + LINE.encode())  # crash left zeros, next writer appended a full line
    with caplog.at_level("WARNING", logger="monitok.parser_mitm"):
        recs, _ = parse(p, 0)
    assert len(recs) == 1 and recs[0]["model"] == "m"
    assert not [r for r in caplog.records if r.levelname == "WARNING"]
