"""Tests for monitok.main — the serve/parse/cli entrypoints.

TDD: written BEFORE main.py existed (RED: ModuleNotFoundError at collection),
then implemented to GREEN.

Synthetic log timestamps are generated relative to ``datetime.now(utc)``
(30/90 minutes ago) so they land inside the "day" window no matter when the
suite runs — same pitfall-avoidance as tests/test_cli.py.
"""

import json
from datetime import datetime, timedelta, timezone

import pytest

import monitok.main as main
import monitok.server as server
from monitok.pricing import COST_PARTS


def _sample_lines() -> list[str]:
    """Two valid capture lines, 30 min and 90 min ago (both inside "day")."""
    now = datetime.now(timezone.utc)
    lines = []
    for minutes_ago, provider, cost in (
        (30, "deepseek", 0.001),
        (90, "openrouter", 0.002),
    ):
        ts = (now - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%dT%H:%M:%S.%f+00:00")
        lines.append(json.dumps({
            "ts": ts,
            "host": f"api.{provider}.com",
            "provider": provider,
            "app": "hermes",
            "method": "POST",
            "path": "/chat/completions",
            "status": 200,
            "model": "deepseek-v4-flash",
            "prompt_tokens": 1000 if provider == "deepseek" else 2000,
            "completion_tokens": 500 if provider == "deepseek" else 100,
            "total_cost_usd": cost,
        }))
    return lines


def _write_log(dir_path, lines: list[str]) -> str:
    """Write capture lines into dir_path/<today>.jsonl; return the file path."""
    name = datetime.now(timezone.utc).strftime("%Y-%m-%d") + ".jsonl"
    path = dir_path / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return str(path)


# ---------------------------------------------------------------- serve

def test_serve_delegates_to_server_start_server(monkeypatch):
    """AC: `serve` starts the server — main.py delegates to server.start_server."""
    called: dict = {}

    def fake_start_server(*args, **kwargs):
        called["args"] = args
        called["kwargs"] = kwargs

    monkeypatch.setattr(server, "start_server", fake_start_server)
    rc = main.main(["serve"])
    assert rc == 0
    assert called == {"args": (), "kwargs": {}}  # server defaults (127.0.0.1:8487)


# ---------------------------------------------------------------- parse

def test_parse_prints_unified_records(capsys, tmp_path):
    """AC: `parse --file <path> --limit <n>` prints n unified JSON records."""
    path = _write_log(tmp_path, _sample_lines())
    rc = main.main(["parse", "--file", path, "--limit", "2"])
    assert rc == 0
    out = capsys.readouterr().out
    records = [json.loads(line) for line in out.strip().splitlines()]
    assert len(records) == 2
    assert records[0]["source"] == "mitm"
    assert records[0]["model"] == "deepseek-v4-flash"
    assert set(records[0]) == {
        "ts", "model", "provider", "source",
        "tokens_in", "tokens_out", "tokens_cache_hit", "cost", "price_label", "session_id",
        "status", "app", "latency_s", "request_msgs",
        "tokens_reasoning", "reasoning_reported", "tokens_cache_read", "tokens_cache_write", "key_fp",
    } | set(COST_PARTS)


def test_parse_without_limit_prints_all(capsys, tmp_path):
    path = _write_log(tmp_path, _sample_lines())
    rc = main.main(["parse", "--file", path])
    assert rc == 0
    records = [json.loads(line) for line in capsys.readouterr().out.strip().splitlines()]
    assert len(records) == 2


# ---------------------------------------------------------------- cli

def test_cli_subcommand_delegates_to_cli_module(tmp_path, monkeypatch, capsys):
    """AC: `cli ...` delegates to cli.main with the raw remainder."""
    log_dir = tmp_path / "logs"
    _write_log(log_dir, _sample_lines())

    import monitok.cli as cli
    monkeypatch.setattr(cli, "LOG_DIR", str(log_dir))

    rc = main.main(["cli", "--period", "day", "--json"])
    assert rc == 0
    resp = json.loads(capsys.readouterr().out)
    assert resp["meta"]["period"] == "day"
    assert resp["meta"]["sources"] == ["mitm"]
    assert resp["periods"]["day"]["totals"]["api_calls"] == 2


# ---------------------------------------------------------------- errors

def test_unknown_command_exits_2():
    """argparse errors exit with code 2 (clean, non-zero)."""
    with pytest.raises(SystemExit) as exc:
        main.main(["bogus"])
    assert exc.value.code == 2


# ---------------------------------------------------------------- __main__

def test_main_module_delegates_to_main(tmp_path, capsys):
    """`python -m monitok` works — __main__ delegates to main.main."""
    import monitok.__main__ as entry

    path = _write_log(tmp_path, _sample_lines())
    rc = entry.main(["parse", "--file", path, "--limit", "1"])
    assert rc == 0
    records = [json.loads(line) for line in capsys.readouterr().out.strip().splitlines()]
    assert len(records) == 1
    assert records[0]["source"] == "mitm"


def test_version_flag_prints_package_version(capsys):
    """--version prints the one version number from monitok/__init__.py and exits 0."""
    import monitok

    with pytest.raises(SystemExit) as exc:
        main.main(["--version"])
    assert exc.value.code == 0
    assert capsys.readouterr().out.strip() == f"monitok {monitok.__version__}"
