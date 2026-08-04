"""Parser: a line whose model is only in the response (``resp_model``) is kept.

The capture writes ``"model": null`` plus ``resp_model`` when the request named
no model (relayed calls); such a line is a real call and must become a record,
priced under the model the response reports.
"""

import json
import logging

from monitok import parser_mitm
from monitok.parser_mitm import parse, parse_many


def _line(model: str | None = "deepseek-chat", ts: str = "2026-08-04T16:26:03.758691+00:00", **overrides) -> str:
    """A capture-style line (schema of monitok_capture.py) with usage."""
    base = {
        "ts": ts,
        "host": "api.deepseek.com",
        "provider": "deepseek",
        "app": "hermes-gateway",
        "method": "POST",
        "path": "/v1/chat/completions",
        "status": 200,
        "latency_s": 1.0,
        "model": model,
        "request_msgs": 1,
        "prompt_preview": "hello world",
        "prompt_tokens": 1000,
        "completion_tokens": 500,
        "total_tokens": 1500,
    }
    for key, value in overrides.items():
        if value is _DROP:
            base.pop(key, None)
        else:
            base[key] = value
    return json.dumps(base)


class _Drop:
    """Sentinel: remove the key from the line (capture omits, never nulls)."""


_DROP = _Drop()


def _write(path, *lines) -> None:
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_model_null_with_resp_model_is_kept(tmp_path):
    """model null + resp_model + usage -> one record under that model, with its cost."""
    path = tmp_path / "2026-08-04.jsonl"
    _write(path, _line(model=None, resp_model="deepseek-chat"))

    records, _ = parse(str(path))

    assert len(records) == 1
    rec = records[0]
    assert rec["model"] == "deepseek-chat"
    assert rec["provider"] == "DeepSeek"
    assert rec["tokens_in"] == 1000
    assert rec["tokens_out"] == 500
    # Same tokens and ts, priced by the deepseek-chat table: outside the
    # DeepSeek peak windows and before the peak-doubling start date.
    assert rec["cost"] == 0.00028
    assert rec["price_label"] == "estimated"


def test_model_null_and_resp_model_null_is_skipped(tmp_path, caplog):
    """A line that names no model at all stays capture noise: zero records, no warning."""
    path = tmp_path / "2026-08-04.jsonl"
    _write(
        path,
        _line(model=None, resp_model=None),
        _line(model=None, resp_model=_DROP),  # what the capture writes: key absent
    )

    with caplog.at_level(logging.WARNING, logger="monitok.parser_mitm"):
        records, cursor = parse(str(path))

    assert records == []
    assert cursor == path.stat().st_size
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_requested_model_wins_over_resp_model(tmp_path):
    """Both present -> the model the request named is kept."""
    path = tmp_path / "2026-08-04.jsonl"
    _write(path, _line(model="deepseek-chat", resp_model="upstream-other"))

    records, _ = parse(str(path))

    assert len(records) == 1
    assert records[0]["model"] == "deepseek-chat"
    assert records[0]["cost"] == 0.00028


def test_response_model_is_reported_to_autopricing(tmp_path, monkeypatch):
    """The name handed to autopricing is the one that answers, not None."""
    seen: list[str] = []
    monkeypatch.setattr(parser_mitm, "_note_model", lambda model: seen.append(model) and False)
    path = tmp_path / "2026-08-04.jsonl"
    _write(path, _line(model=None, resp_model="vendor/new-model"))

    records, _ = parse(str(path))

    assert [r["model"] for r in records] == ["vendor/new-model"]
    assert "vendor/new-model" in seen


def test_parse_many_keeps_response_model_rows(tmp_path):
    """The seed path (parse_many) applies the same rule."""
    path = tmp_path / "2026-08-04.jsonl"
    _write(path, _line(model=None, resp_model="deepseek-chat"), _line(model=None))

    [(records, _cursor)] = parse_many([str(path)])

    assert [r["model"] for r in records] == ["deepseek-chat"]
