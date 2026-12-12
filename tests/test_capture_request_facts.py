"""Request and response facts in the capture addon: present / absent / unreadable per field.

Synthetic bodies shaped like the providers'; values are made up.
"""
import importlib.util
import json
from pathlib import Path

import pytest

ADDON_PATH = Path(__file__).parent.parent / "capture" / "monitok_capture.py"


@pytest.fixture
def addon(monkeypatch, tmp_path):
    monkeypatch.setenv("MONITOK_LOG_DIR", str(tmp_path))
    monkeypatch.setenv("MONITOK_OTLP_ENDPOINT", "")
    spec = importlib.util.spec_from_file_location("facts_capture", ADDON_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    yield module
    for cap in module.addons:
        if cap._fh:
            cap._fh.close()


def facts(addon, req=None, resp=None, status=200, provider="anthropic", req_headers=None, resp_headers=None,
          first_ts=None, start=None):
    req_text = req if isinstance(req, str) else (json.dumps(req) if req is not None else "")
    resp_text = resp if isinstance(resp, str) else (json.dumps(resp) if resp is not None else "")
    return addon._request_facts(req_headers or {}, resp_headers or {}, req_text, resp_text, status, provider,
                                first_ts, start)


def sse(*events):
    return "".join(f"event: x\ndata: {json.dumps(e)}\n\n" for e in events) + "data: [DONE]\n\n"


# --- session ---------------------------------------------------------------

@pytest.mark.parametrize("headers,body,want", [
    ({"X-Claude-Code-Session-Id": "abc"}, {}, ("abc", "claude-code")),
    ({"x-opencode-session": "oc1"}, {}, ("oc1", "opencode")),
    ({"x-grok-conv-id": "g1"}, {}, ("g1", "grok")),
    ({}, {"session_id": "or1"}, ("or1", "body")),
    ({}, {"prompt_cache_key": "pck"}, ("pck", "prompt_cache_key")),
    ({"x-opencode-session": "oc1"}, {"session_id": "or1"}, ("oc1", "opencode")),
])
def test_session_present(addon, headers, body, want):
    f = facts(addon, req=body, req_headers=headers)
    assert (f["session_id"], f["session_src"]) == want


def test_session_absent_and_unreadable(addon):
    assert "session_id" not in facts(addon, req={"model": "m"})
    assert "session_id" not in facts(addon, req="not json", req_headers=None)
    assert "session_id" not in facts(addon, req={"session_id": {"x": 1}})
    assert "session_id" not in facts(addon, req={"session_id": ""})


def test_session_capped(addon):
    f = facts(addon, req_headers={"x-opencode-session": "x" * 500})
    assert len(f["session_id"]) == 128


# --- cache_write -----------------------------------------------------------

def test_cache_write_json_and_zero_kept(addon):
    resp = {"usage": {"cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 1449}}}
    f = facts(addon, resp=resp)
    assert (f["cache_write_5m"], f["cache_write_1h"]) == (0, 1449)


def test_cache_write_sse(addon):
    resp = sse({"type": "message_start", "message": {"usage": {
        "cache_creation": {"ephemeral_5m_input_tokens": 10, "ephemeral_1h_input_tokens": 0}}}},
        {"type": "message_delta", "usage": {"output_tokens": 5}})
    f = facts(addon, resp=resp)
    assert (f["cache_write_5m"], f["cache_write_1h"]) == (10, 0)


def test_cache_write_absent_and_unreadable(addon):
    assert "cache_write_5m" not in facts(addon, resp={"usage": {"input_tokens": 1}})
    f = facts(addon, resp={"usage": {"cache_creation": {"ephemeral_5m_input_tokens": "x"}}})
    assert "cache_write_5m" not in f and "cache_write_1h" not in f
    assert "cache_write_5m" not in facts(addon, resp="garbage <<<")


# --- reasoning -------------------------------------------------------------

@pytest.mark.parametrize("req,want", [
    ({"reasoning_effort": "high"}, "high"),
    ({"reasoning": {"effort": "low"}}, "low"),
    ({"output_config": {"effort": "max"}}, "max"),
    ({"thinking": {"type": "enabled", "budget_tokens": 8000}}, "budget:8000"),
    ({"thinking": {"type": "adaptive"}}, "adaptive"),
    ({"reasoning": {"enabled": False}}, "none"),
    ({"reasoning": {"max_tokens": 2000}}, "budget:2000"),
])
def test_reasoning_present(addon, req, want):
    assert facts(addon, req=req)["reasoning"] == want


def test_reasoning_absent_and_unreadable(addon):
    assert "reasoning" not in facts(addon, req={"model": "m"})
    assert "reasoning" not in facts(addon, req="{broken")
    assert "reasoning" not in facts(addon, req={"thinking": [1], "reasoning_effort": {"a": 1}})


# --- stop_reason -----------------------------------------------------------

def test_stop_reason_variants(addon):
    assert facts(addon, resp={"stop_reason": "end_turn"})["stop_reason"] == "end_turn"
    assert facts(addon, resp={"choices": [{"finish_reason": "length"}]})["stop_reason"] == "length"
    resp = sse({"type": "message_start", "message": {"stop_reason": None}},
               {"type": "message_delta", "delta": {"stop_reason": "tool_use"}})
    assert facts(addon, resp=resp)["stop_reason"] == "tool_use"


def test_stop_reason_absent_and_unreadable(addon):
    assert "stop_reason" not in facts(addon, resp={"choices": [{"finish_reason": None}]})
    assert "stop_reason" not in facts(addon, resp="nope")
    assert "stop_reason" not in facts(addon, resp={"choices": "x", "stop_reason": {"a": 1}})


# --- error_type ------------------------------------------------------------

def test_error_type_present(addon):
    body = {"type": "error", "error": {"type": "overloaded_error", "message": "secret text"}}
    f = facts(addon, resp=body, status=529)
    assert f["error_type"] == "overloaded_error"
    assert "secret" not in json.dumps(f)
    assert facts(addon, resp={"error": {"code": "rate_limit_exceeded"}}, status=429)["error_type"] == \
        "rate_limit_exceeded"


def test_error_type_absent_and_unreadable(addon):
    assert "error_type" not in facts(addon, resp={"error": {"type": "x"}}, status=200)
    assert "error_type" not in facts(addon, resp="<html>", status=502)
    assert "error_type" not in facts(addon, resp={"error": {"type": ["a"]}}, status=400)
    assert "error_type" not in facts(addon, resp={}, status=None)


# --- capture-only fields ---------------------------------------------------

def test_ttft(addon):
    assert facts(addon, first_ts=12.5, start=10.0)["ttft_s"] == 2.5
    assert "ttft_s" not in facts(addon, first_ts=None, start=10.0)
    assert "ttft_s" not in facts(addon, first_ts="x", start=10.0)
    assert "ttft_s" not in facts(addon, first_ts=1.0, start=10.0)


def test_n_tools(addon):
    assert facts(addon, req={"tools": [{}, {}, {}]})["n_tools"] == 3
    assert facts(addon, req={"tools": []})["n_tools"] == 0
    assert "n_tools" not in facts(addon, req={"tools": "x"})
    assert "n_tools" not in facts(addon, req="{bad")


def test_other_capture_only_fields(addon):
    resp = {"id": "msg_1", "provider": "Fireworks",
            "usage": {"server_tool_use": {"web_search_requests": 2}, "service_tier": "standard"}}
    f = facts(addon, req={"service_tier": "auto"}, resp=resp, provider="openrouter",
              resp_headers={"Request-Id": "req_9"})
    assert f["resp_id"] == "msg_1" and f["request_id"] == "req_9" and f["or_upstream"] == "Fireworks"
    assert f["server_tools"] == {"web_search_requests": 2}
    assert f["service_tier"] == {"req": "auto", "resp": "standard"}
    g = facts(addon, resp=resp, provider="anthropic")
    assert "or_upstream" not in g and "request_id" not in g
    e = facts(addon, status=429, resp_headers={"Retry-After": "12"})
    assert e["retry_after"] == "12"
    assert "retry_after" not in facts(addon, status=200, resp_headers={"Retry-After": "12"})
