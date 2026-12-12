"""Index catch-up replaces on-demand day loading: every day is indexed at boot; a restart and a reindex give the same answers."""
import json
import urllib.request
from datetime import datetime, timedelta, timezone

from monitok import server, store

DAYS = 10


def _logs(capture_line) -> dict[str, str]:
    now = datetime.now(timezone.utc).replace(microsecond=0)
    files: dict[str, str] = {}
    for back in range(DAYS):
        day = now - timedelta(days=back)
        lines = [capture_line((day - timedelta(hours=h + 1)).strftime("%Y-%m-%dT%H:%M:%S"), app=("a" if h % 2 else "b"),
                              tokens_in=100 + back * 10 + h, tokens_out=20 + h) for h in range(3)]
        files[day.strftime("%Y-%m-%d") + ".jsonl"] = "\n".join(lines) + "\n"
    return files


def _get(port: int, query: str) -> dict:
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/mitm-dashboard?{query}", timeout=30) as r:
        body = json.loads(r.read())
    body.get("meta", {}).pop("total_records", None)
    return body


def _answers(port: int) -> dict:
    now = datetime.now(timezone.utc)
    frm = (now - timedelta(days=8)).strftime("%Y-%m-%d")
    to = (now - timedelta(days=6)).strftime("%Y-%m-%d")
    return {q: _get(port, q) for q in (f"from={frm}&to={to}", "period=week&offset=1", "period=month&offset=0", "period=day")}


def test_boot_indexes_all_days_and_restart_or_reindex_gives_same_answers(dashboard_server, capture_line):
    files = _logs(capture_line)
    first = _answers(dashboard_server(files))
    assert store.count() == 3 * DAYS  # every day indexed at boot, none loaded on demand

    # A second boot over the same logs catches up with nothing to add.
    again = _answers(dashboard_server(files))
    assert store.count() == 3 * DAYS
    # A full rebuild of the index gives the same rows and answers.
    assert store.reindex(server.LOG_DIR) == 3 * DAYS
    rebuilt = _answers(dashboard_server(files))
    for q in first:
        assert again[q] == first[q], q
        assert rebuilt[q] == first[q], q
