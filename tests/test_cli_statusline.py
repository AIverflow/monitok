"""Tests for `cli --statusline` (one-line day summary for Claude Code's statusLine).

The line comes from the local dashboard API (`/api/mitm-dashboard?period=day`).
Server absent or any error -> `monitok: offline`, exit 0, no traceback.
"""

import http.server
import io
import json
import socket
import threading

import pytest

import monitok.config as config
import monitok.cli as cli

DAY_TOTALS = {
    "cost": 26.0013,
    "api_calls": 2488,
    "cache_hit_rate": 0.9612,
    "errors": 36,
}
EXPECTED = "today $26.00 · 2.5K calls · cache 96% · 36 errors"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def fake_api(monkeypatch):
    """Local HTTP server on a free port; returns setters for the served body."""
    state = {"body": b""}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - stdlib name
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(state["body"])

        def log_message(self, *args):
            pass

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    monkeypatch.setattr(config, "PORT", httpd.server_address[1])

    def set_totals(totals: dict) -> None:
        state["body"] = json.dumps({"periods": {"day": {"totals": totals}}}).encode()

    def set_raw(raw: bytes) -> None:
        state["body"] = raw

    set_totals(DAY_TOTALS)
    yield {"totals": set_totals, "raw": set_raw}
    httpd.shutdown()
    httpd.server_close()


def test_server_absent_prints_offline_line(monkeypatch, capsys):
    monkeypatch.setattr(config, "PORT", _free_port())
    monkeypatch.setattr("sys.stdin", io.StringIO(""))

    assert cli.main(["--statusline"]) == 0
    assert capsys.readouterr().out == "monitok: offline\n"


def test_fake_api_json_gives_expected_line(fake_api, monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO(""))

    assert cli.main(["--statusline"]) == 0
    assert capsys.readouterr().out == EXPECTED + "\n"


def test_output_is_one_line_under_80_chars(fake_api, monkeypatch, capsys):
    fake_api["totals"]({"cost": 123456.789, "api_calls": 12_345_678,
                        "cache_hit_rate": 1.0, "errors": 99999})
    monkeypatch.setattr("sys.stdin", io.StringIO(""))

    cli.main(["--statusline"])
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 1
    assert len(lines[0]) < 80


def test_expected_line_under_80_chars():
    assert len(EXPECTED) < 80
    assert len(cli.STATUSLINE_OFFLINE) < 80


@pytest.mark.parametrize("raw", [b"not json", b"{}", b'{"periods": {}}'])
def test_bad_api_reply_is_offline_not_traceback(fake_api, raw):
    fake_api["raw"](raw)

    assert cli.statusline_line() == "monitok: offline"


@pytest.mark.parametrize("stdin_text", ["", "not json", '{"session_id": "abc"}'])
def test_stdin_is_tolerated(fake_api, monkeypatch, capsys, stdin_text):
    monkeypatch.setattr("sys.stdin", io.StringIO(stdin_text))

    assert cli.main(["--statusline"]) == 0
    assert capsys.readouterr().out == EXPECTED + "\n"


def test_compact_call_counts():
    base = {"cost": 0.0, "api_calls": 0, "cache_hit_rate": 0.0, "errors": 0}
    assert cli.statusline_text({**base, "api_calls": 999}).split(" · ")[1] == "999 calls"
    assert cli.statusline_text({**base, "api_calls": 1500}).split(" · ")[1] == "1.5K calls"
    assert cli.statusline_text({**base, "api_calls": 2_000_000}).split(" · ")[1] == "2.0M calls"


def test_missing_totals_fields_default_to_zero():
    assert cli.statusline_text({}) == "today $0.00 · 0 calls · cache 0% · 0 errors"
