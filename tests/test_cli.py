"""Tests for monitok.cli — the Rich CLI.

TDD: written BEFORE cli.py existed (RED: ModuleNotFoundError at
collection), then implemented to GREEN.

Synthetic log timestamps are generated relative to ``datetime.now(utc)``
(30/90 minutes ago) so they land inside the "day" window no matter when the
suite runs — same pitfall-avoidance as tests/test_aggregator.py.
"""

import argparse
import json
from datetime import datetime, timedelta, timezone

import pytest

import monitok.cli as cli
from monitok.config import REFRESH_SECONDS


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


@pytest.fixture
def log_dir(tmp_path, monkeypatch):
    """Temp LOG_DIR with two synthetic records; CLI reads it via module global."""
    _write_log(tmp_path, _sample_lines())
    monkeypatch.setattr(cli, "LOG_DIR", str(tmp_path))
    return tmp_path


# ---------------------------------------------------------------- --json

def test_json_mode_outputs_api_json(log_dir, capsys):
    rc = cli.main(["--period", "day", "--json"])
    assert rc == 0
    out = capsys.readouterr().out
    resp = json.loads(out)
    assert resp["meta"]["period"] == "day"
    assert resp["meta"]["sources"] == ["mitm"]
    assert resp["meta"]["total_records"] == 2
    assert resp["periods"]["day"]["totals"]["api_calls"] == 2
    assert resp["periods"]["day"]["totals"]["cost"] == 0.003
    assert {m["name"] for m in resp["periods"]["day"]["models"]} == {
        "DE-deepseek-v4-flash",
        "OR-deepseek-v4-flash",
    }


# ------------------------------------------------------------ one-shot

def test_oneshot_prints_dashboard(log_dir, capsys):
    rc = cli.main(["--period", "day"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "Monitok" in out
    assert "DE-deepseek-v4-flash" in out
    assert "Cost over time" in out
    assert "spent" in out
    assert "$0.0030" in out  # spent = 0.001 + 0.002, 4-decimal KPI format


# ------------------------------------------------------- incremental IO

def test_collect_records_incremental(tmp_path):
    path = _write_log(tmp_path, _sample_lines())
    cursors: dict = {}
    recs1, cursors = cli.collect_records(str(tmp_path), cursors)
    assert len(recs1) == 2
    assert cursors[path] > 0  # byte cursor advanced

    # append a third line -> only the new line comes back
    with open(path, "a", encoding="utf-8") as f:
        ts = (datetime.now(timezone.utc) - timedelta(minutes=10)).strftime(
            "%Y-%m-%dT%H:%M:%S.%f+00:00"
        )
        f.write(json.dumps({
            "ts": ts,
            "provider": "nous",
            "model": "deepseek-v4-flash-0731",
            "prompt_tokens": 100,
            "completion_tokens": 10,
            "total_cost_usd": 0.0,
        }) + "\n")

    recs2, cursors = cli.collect_records(str(tmp_path), cursors)
    assert len(recs2) == 1
    assert recs2[0]["provider"] == "Nous"

    recs3, _ = cli.collect_records(str(tmp_path), cursors)
    assert recs3 == []


def test_collect_records_missing_dir_is_safe():
    recs, cursors = cli.collect_records("/nonexistent/nowhere", {})
    assert recs == []
    assert cursors == {}


# ------------------------------------------------------------- parsing

def test_parse_window():
    assert cli.parse_window("1h") == 3600
    assert cli.parse_window("30m") == 1800
    assert cli.parse_window("2d") == 172800
    assert cli.parse_window("90s") == 90
    with pytest.raises(argparse.ArgumentTypeError):
        cli.parse_window("bogus")
    with pytest.raises(argparse.ArgumentTypeError):
        cli.parse_window("0h")


def test_main_rejects_unknown_period():
    with pytest.raises(SystemExit) as exc:
        cli.main(["--period", "bogus"])
    assert exc.value.code == 2


# ----------------------------------------------------------- rendering

def test_render_sparkline():
    assert cli.render_sparkline([1, 2, 4, 8]) == "\u2582\u2583\u2585\u2588"  # ▂▃▅█
    assert cli.render_sparkline([]) == "(no data)"
    assert cli.render_sparkline([0, 0]) == "\u2581\u2581"  # ▁▁


def test_render_line_chart():
    assert cli.render_line_chart([]) == "(not enough data)"
    assert cli.render_line_chart([("t0", 0.0)]) == "(not enough data)"
    chart = cli.render_line_chart([("t0", 0.0), ("t1", 1.0), ("t2", 0.0)])
    assert "/" in chart   # rising segment
    assert "\\" in chart  # falling segment


def test_render_dashboard_with_empty_data():
    # empty aggregation must render a safe zeroed dashboard
    from io import StringIO

    from rich.console import Console

    buf = StringIO()
    Console(file=buf).print(cli.render_dashboard({}, "day"))
    text = buf.getvalue()
    assert "Monitok" in text


# ---------------------------------------------------------------- live

def test_live_loop_renders_and_ends(log_dir, capsys, monkeypatch):
    monkeypatch.setattr(cli.time, "sleep", lambda _s: None)  # no real waiting
    rc = cli.run_live("day", duration_s=0.02, refresh_s=0.01, screen=False)
    assert rc == 0
    out = capsys.readouterr().out
    assert "Monitok" in out
    assert "refresh" in out  # status line


def test_live_refresh_defaults_to_config():
    # run_live's default refresh must come from config.REFRESH_SECONDS
    import inspect

    sig = inspect.signature(cli.run_live)
    assert sig.parameters["refresh_s"].default == REFRESH_SECONDS


# ------------------------------------------- token extras + top API keys


def _render_text(renderable) -> str:
    from io import StringIO

    from rich.console import Console

    buf = StringIO()
    Console(file=buf, width=120).print(renderable)
    return buf.getvalue()


def _aggregated_with_extras():
    from monitok.aggregator import Aggregator

    now = datetime.now(timezone.utc)
    recs = [
        {
            "ts": (now - timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%S+00:00"),
            "model": "deepseek-v4-flash",
            "provider": "DeepSeek",
            "app": "hermes",
            "source": "mitm",
            "tokens_in": 1000,
            "tokens_out": 500,
            "tokens_cache_hit": 0,
            "tokens_reasoning": 200,
            "tokens_cache_read": 300,
            "tokens_cache_write": 50,
            "cost": 0.001,
            "session_id": "s1",
            "latency_s": 0.5,
            "key_fp": "abc123",
        },
        {
            "ts": (now - timedelta(minutes=20)).strftime("%Y-%m-%dT%H:%M:%S+00:00"),
            "model": "deepseek-v4-flash",
            "provider": "DeepSeek",
            "app": "hermes",
            "source": "mitm",
            "tokens_in": 500,
            "tokens_out": 100,
            "tokens_cache_hit": 0,
            "tokens_reasoning": 0,
            "tokens_cache_read": 0,
            "tokens_cache_write": 0,
            "cost": 0.002,
            "session_id": "s2",
            "latency_s": 0.4,
            "key_fp": None,
        },
    ]
    return Aggregator([]).bucket(recs)


def test_top_keys_table_renders_with_unattributed():
    from monitok.presenter import to_cli

    cli_data = to_cli(_aggregated_with_extras(), "day")
    assert any(e["api_key"] == "--" for e in cli_data["key_costs"])
    text = _render_text(cli.build_top_keys_table(cli_data))
    assert "Top API keys" in text
    assert "--" in text  # unattributed stays visible
    assert "abc123" in text


def test_token_extras_panel_renders_totals():
    from monitok.presenter import to_cli

    cli_data = to_cli(_aggregated_with_extras(), "day")
    assert cli_data["token_extras"] == {"reasoning": 200, "cache_read": 300, "cache_write": 50}
    text = _render_text(cli.render_token_extras_panel(cli_data["token_extras"]))
    assert "Token extras" in text
    assert "reasoning" in text
    assert "cache read" in text
    assert "cache write" in text


def test_token_extras_panel_zero_safe():
    text = _render_text(cli.render_token_extras_panel({}))
    assert "Token extras" in text


def test_render_dashboard_includes_new_panels(log_dir, capsys):
    rc = cli.main(["--period", "day"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "Top API keys" in out
    assert "Token extras" in out


def test_app_audit_table_styled_apps(monkeypatch):
    import monitok.aggregator as agg

    now = datetime.now(timezone.utc)
    recs = []
    for app, prov in (("hermes", "DeepSeek"), ("unknown", "OpenAI")):
        recs.append({
            "ts": (now - timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%S.%f+00:00"),
            "app": app, "provider": prov, "model": "m", "status": 200,
            "tokens_in": 10, "tokens_out": 5, "tokens_cache_hit": 0,
            "tokens_reasoning": 0, "tokens_cache_read": 0, "tokens_cache_write": 0,
            "cost": 0.001, "latency_s": 1.0, "session_id": "s",
        })
    monkeypatch.setattr(agg, "_records", recs)
    table = cli.build_app_audit_table({}, "day")
    text = _render_text(table)
    assert "hermes" in text
    assert "unknown" in text
    # deterministic palette color, unknown falls back to DEFAULT_COLOR
    assert cli._app_color("hermes") != cli._app_color("unknown")
    assert cli._app_color("hermes") == cli._app_color("hermes")
    assert cli._provider_color("DeepSeek") == "#58a6ff"
