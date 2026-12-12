"""Tests for the mitmproxy capture addon (capture/monitok_capture.py).

Covers hardening: cached-token extraction (all non-Gemini shapes)
and Anthropic SSE merge. The addon file is loaded via importlib because
the `capture/` directory name is not importable.
"""
import importlib.util
import json
from pathlib import Path
import pytest

ADDON_PATH = Path(__file__).parent.parent / "capture" / "monitok_capture.py"


def load_addon():
    spec = importlib.util.spec_from_file_location("monitok_capture", ADDON_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


addon = load_addon()


# ── cached-token extraction ──────────────────────────────────────

def test_cached_openai_details():
    u = {"prompt_tokens": 100, "prompt_tokens_details": {"cached_tokens": 30}}
    assert addon._extract_cached(u) == 30


def test_cached_responses_details():
    u = {"input_tokens": 100, "input_tokens_details": {"cached_tokens": 12}}
    assert addon._extract_cached(u) == 12


def test_cached_direct():
    assert addon._extract_cached({"cached_tokens": 7}) == 7


def test_cached_anthropic_read_preferred():
    u = {"cache_read_input_tokens": 800, "cache_creation_input_tokens": 50}
    assert addon._extract_cached(u) == 800


def test_cached_anthropic_creation_fallback():
    u = {"cache_creation_input_tokens": 50}
    assert addon._extract_cached(u) == 50


def test_cached_absent_is_none():
    assert addon._extract_cached({"prompt_tokens": 10}) is None
    assert addon._extract_cached(None) is None
    assert addon._extract_cached({}) is None


def test_reported_cost_openrouter_json_and_sse():
    assert addon._extract_reported_cost('{"usage":{"cost":0.0123}}') == 0.0123
    assert addon._extract_reported_cost('{"usage":{"cost":0}}') == 0
    assert addon._extract_reported_cost(
        '{"response":{"usage":{"cost":0.0123}}}'
    ) == 0.0123
    sse = 'data: {"usage":{"cost":0.004}}\n\ndata: [DONE]\n'
    assert addon._extract_reported_cost(sse) == 0.004


@pytest.mark.parametrize("body", [
    '{"usage":{}}', '{"usage":{"cost":-1}}',
    '{"usage":{"cost":"0.1"}}', '{"usage":{"cost":1e999}}',
    'data: {"usage":{"cost":-1}}\n',
    '{"usage":{"cost":true}}', '{"usage":{"cost":null}}',
])
def test_reported_cost_invalid_or_missing_is_none(body):
    assert addon._extract_reported_cost(body) is None


def test_reported_cost_oversized_integer_does_not_crash():
    assert addon._extract_reported_cost(json.dumps({"usage": {"cost": 10 ** 400}})) is None


def test_usage_tuple_carries_anthropic_cache():
    u = {"input_tokens": 1200, "output_tokens": 40,
         "cache_read_input_tokens": 800}
    assert addon._usage_tuple(u) == (1200, 40, None, 800)


# ── Anthropic SSE merge ──────────────────────────────────────────

ANTHROPIC_SSE = """event: message_start
data: {"type": "message_start", "message": {"id": "msg_1", "usage": {"input_tokens": 1200, "cache_read_input_tokens": 800, "cache_creation_input_tokens": 100, "output_tokens": 0}}}

event: content_block_delta
data: {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "hello"}}

event: message_delta
data: {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"input_tokens": 0, "output_tokens": 42}}

event: message_stop
data: {"type": "message_stop"}
"""


def test_anthropic_sse_end_to_end_merge():
    p, c, t, cached = addon._extract_usage(ANTHROPIC_SSE)
    assert p == 1200  # start's input wins over delta's 0
    assert c == 42
    assert cached == 800  # read preferred over creation at start


def test_anthropic_delta_none_input_merges():
    body = (
        'event: message_start\ndata: {"type": "message_start", '
        '"message": {"usage": {"input_tokens": 500, "output_tokens": 0}}}\n\n'
        'event: message_delta\ndata: {"type": "message_delta", '
        '"usage": {"output_tokens": 9}}\n'
    )
    p, c, t, cached = addon._extract_usage(body)
    assert (p, c) == (500, 9)


def test_anthropic_start_only_fallback():
    body = (
        'event: message_start\ndata: {"type": "message_start", '
        '"message": {"usage": {"input_tokens": 500, "output_tokens": 0}}}\n'
    )
    p, c, t, cached = addon._extract_usage(body)
    assert (p, c) == (500, 0)


def test_merge_cached_takes_max_not_sum():
    # delta usage is cumulative: repeating the start's count must not double it
    assert addon._merge_cached(800, 800) == 800
    assert addon._merge_cached(800, 0) == 800
    assert addon._merge_cached(800, 10) == 800
    assert addon._merge_cached(800, None) == 800
    assert addon._merge_cached(None, 10) == 10
    assert addon._merge_cached(None, None) is None
    assert addon._merge_cached(0, 0) == 0


# ── model / message extraction (OpenAI + Responses, no Gemini) ────

def test_extract_model_openai_chat():
    body = json.dumps({"model": "gpt-4o", "messages": [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "hello world"},
    ]})
    assert addon._extract_model(body) == ("gpt-4o", 2)


def test_extract_model_responses_string_input():
    body = json.dumps({"model": "gpt-4o", "input": "just a plain string prompt"})
    assert addon._extract_model(body) == ("gpt-4o", 1)


def test_extract_model_query_param_fallback():
    body = json.dumps({"messages": [{"role": "user", "content": "hi"}]})
    model, _ = addon._extract_model(body, "model=fallback-model&foo=1")
    assert model == "fallback-model"
    # body model wins over query param
    body2 = json.dumps({"model": "body-model", "messages": []})
    model2, _ = addon._extract_model(body2, "model=fallback-model")
    assert model2 == "body-model"


def test_extract_model_query_param_variants():
    body = json.dumps({"messages": []})
    assert addon._extract_model(body, "deployment=dep-1")[0] == "dep-1"
    assert addon._extract_model(body, "modelId=mid-1")[0] == "mid-1"
    assert addon._extract_model(body, "foo=bar")[0] is None


# ── app attribution ───────────────────────────────────────────────

def test_ss_skips_own_pid_caller_wins(monkeypatch):
    import os
    own = os.getpid()
    out = (
        f'0 0 10.0.0.5:45678 1.2.3.4:443 users:(("myapp",pid=99999,fd=7))\n'
        f'0 0 10.0.0.5:45678 1.2.3.4:443 users:(("mitmdump",pid={own},fd=9))\n'
    )
    ports = addon._parse_ss_ports(out, own)
    assert ports.get(45678) == "myapp"
    # reversed order: proxy socket first, caller still wins
    out2 = (
        f'0 0 10.0.0.5:45678 1.2.3.4:443 users:(("mitmdump",pid={own},fd=9))\n'
        f'0 0 10.0.0.5:45678 1.2.3.4:443 users:(("myapp",pid=99999,fd=7))\n'
    )
    assert addon._parse_ss_ports(out2, own).get(45678) == "myapp"


def _fake_proc(root, pid, target):
    d = root / str(pid)
    d.mkdir(parents=True)
    (d / "exe").symlink_to(target)


def test_ss_version_comm_resolves_to_app_folder(monkeypatch, tmp_path):
    monkeypatch.setattr(addon, "_PROC_ROOT", str(tmp_path))
    _fake_proc(tmp_path, 4001, "/home/u/.local/share/claude/versions/2.1.322")
    _fake_proc(tmp_path, 4002, "/home/u/.local/share/claude/versions/2.1.323 (deleted)")
    _fake_proc(tmp_path, 4003, "/usr/bin/whatever")
    out = (
        '0 0 10.0.0.5:40001 1.2.3.4:443 users:(("2.1.322",pid=4001,fd=7))\n'
        '0 0 10.0.0.5:40002 1.2.3.4:443 users:(("2.1.323",pid=4002,fd=7))\n'
        '0 0 10.0.0.5:40003 1.2.3.4:443 users:(("2.1.324",pid=4003,fd=7))\n'
        '0 0 10.0.0.5:40004 1.2.3.4:443 users:(("python3",pid=4001,fd=7))\n'
    )
    ports = addon._parse_ss_ports(out, 1)
    assert ports[40001] == "claude"
    assert ports[40002] == "claude"  # exe link ends in " (deleted)" after an update
    assert ports[40003] == "2.1.324"  # path of another shape: original name
    assert ports[40004] == "python3"  # not version-shaped: never resolved


def test_ss_version_comm_unreadable_keeps_name(monkeypatch, tmp_path):
    monkeypatch.setattr(addon, "_PROC_ROOT", str(tmp_path))  # no pid dirs
    out = '0 0 10.0.0.5:40001 1.2.3.4:443 users:(("2.1.322",pid=4001,fd=7))\n'
    assert addon._parse_ss_ports(out, 1)[40001] == "2.1.322"
    assert addon._resolve_versioned_comm("2.1.322", "not-a-pid") == "2.1.322"
    assert addon._resolve_versioned_comm("2.1.322", None) == "2.1.322"


def test_ss_refresh_drops_closed_ports(monkeypatch):
    import time as _time
    addon._SS_CACHE["ports"] = {}
    addon._SS_CACHE["ts"] = 0.0
    now = _time.time()
    addon._SS_CACHE["ports"][11111] = {"app": "oldapp", "ts": now}
    out = '0 0 10.0.0.5:22222 1.2.3.4:443 users:(("newapp",pid=4242,fd=7))\n'

    class R:
        stdout = out

    monkeypatch.setattr(addon.subprocess, "run", lambda *a, **k: R())
    addon._refresh_ss_cache(force=True)
    # closed connection's port must not survive (reused port -> wrong app)
    assert 11111 not in addon._SS_CACHE["ports"]
    assert addon._SS_CACHE["ports"][22222]["app"] == "newapp"
    assert addon._app_for_port(11111) is None


def test_app_for_port_caches_without_ss(monkeypatch):
    import time as _time
    now = _time.time()
    addon._SS_CACHE["ports"] = {33333: {"app": "cachedapp", "ts": now}}
    addon._SS_CACHE["ts"] = now

    def _boom(*a, **k):
        raise AssertionError("ss must not run for a fresh cached port")

    monkeypatch.setattr(addon.subprocess, "run", _boom)
    assert addon._app_for_port(33333) == "cachedapp"


# ── upstream + log hardening ──────────────────────────────────────

def test_resp_model_json_differs():
    assert addon._extract_resp_model(json.dumps({"model": "upstream-x"})) == "upstream-x"
    assert addon._extract_resp_model(json.dumps({"foo": 1})) is None
    assert addon._extract_resp_model("") is None


def test_resp_model_sse_completed():
    sse = (
        'event: response.created\n'
        'data: {"type": "response.created"}\n\n'
        'event: response.completed\n'
        'data: {"type": "response.completed", "response": {"model": "upstream-y"}}\n'
    )
    assert addon._extract_resp_model(sse) == "upstream-y"


def test_clean_path_preserves_model_params():
    assert addon._clean_path("/v1/chat?model=foo&other=1") == "/v1/chat?model=foo"
    assert addon._clean_path("/v1/x?foo=1&bar=2") == "/v1/x"
    assert addon._clean_path("/v1/x?deployment=d1&modelId=m1") in (
        "/v1/x?deployment=d1&modelId=m1", "/v1/x?modelId=m1&deployment=d1",
        "/v1/x?deployment=d1", "/v1/x?modelId=m1",
    )
    assert addon._clean_path("/v1/plain") == "/v1/plain"


def test_log_oserror_resets_state(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(addon, "LOG_DIR", str(tmp_path))
    cap = addon.LLMCapture()
    from datetime import datetime as _real_dt, timezone as _real_tz
    today = _real_dt.now(_real_tz.utc).strftime("%Y-%m-%d")

    class BadFH:
        def write(self, *a, **k):
            raise OSError("disk full")

        def flush(self):
            raise OSError("disk full")

        def close(self):
            pass

    cap._fh = BadFH()
    cap._log_date = today  # same-day so it hits the write branch
    cap._log({"a": 1})
    assert cap._fh is None
    assert cap._log_date is None
    assert "log write failed" in capsys.readouterr().err


# ── reasoning-token extraction (metrics chain) ───────────────────

def test_log_survives_chmod_permission_error(monkeypatch, tmp_path):
    """Proxy mode runs as the user: chmod on a root-owned daily file raises
    EPERM. The record must still be written (it used to be lost every call)."""
    monkeypatch.setattr(addon, "LOG_DIR", str(tmp_path))

    def _eperm(*a, **k):
        raise PermissionError("not owner")

    monkeypatch.setattr(addon.os, "chmod", _eperm)
    monkeypatch.setattr(addon.os, "geteuid", lambda: 0)
    cap = addon.LLMCapture()
    cap._log({"a": 1})
    cap._log({"a": 2})
    (f,) = tmp_path.glob("*.jsonl")
    assert [json.loads(l)["a"] for l in f.read_text().splitlines()] == [1, 2]


def test_log_new_file_is_mode_600_as_non_root(monkeypatch, tmp_path):
    monkeypatch.setattr(addon, "LOG_DIR", str(tmp_path))
    monkeypatch.setattr(addon.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(addon.os, "chmod", lambda *a, **k: pytest.fail("chmod called"))
    old_umask = addon.os.umask(0o022)
    try:
        cap = addon.LLMCapture()
        cap._log({"a": 1})
    finally:
        addon.os.umask(old_umask)
    (f,) = tmp_path.glob("*.jsonl")
    assert f.stat().st_mode & 0o777 == 0o600
    assert json.loads(f.read_text()) == {"a": 1}


def test_log_existing_666_file_kept_and_appended_as_non_root(monkeypatch, tmp_path):
    from datetime import datetime as _dt, timezone as _tz
    monkeypatch.setattr(addon, "LOG_DIR", str(tmp_path))
    monkeypatch.setattr(addon.os, "geteuid", lambda: 1000)
    f = tmp_path / f"{_dt.now(_tz.utc).strftime('%Y-%m-%d')}.jsonl"
    f.write_text('{"a": 0}\n')
    f.chmod(0o666)
    cap = addon.LLMCapture()
    cap._log({"a": 1})
    assert f.stat().st_mode & 0o777 == 0o666
    assert [json.loads(l)["a"] for l in f.read_text().splitlines()] == [0, 1]


def test_log_new_file_keeps_chmod_666_as_root(monkeypatch, tmp_path):
    monkeypatch.setattr(addon, "LOG_DIR", str(tmp_path))
    monkeypatch.setattr(addon.os, "geteuid", lambda: 0)
    cap = addon.LLMCapture()
    cap._log({"a": 1})
    (f,) = tmp_path.glob("*.jsonl")
    assert f.stat().st_mode & 0o777 == 0o666


def test_reasoning_responses_output_details():
    u = {"output_tokens": 50, "output_tokens_details": {"reasoning_tokens": 1200}}
    assert addon._extract_reasoning(u) == 1200


def test_reasoning_openai_completion_details():
    u = {"completion_tokens": 50, "completion_tokens_details": {"reasoning_tokens": 300}}
    assert addon._extract_reasoning(u) == 300


def test_reasoning_top_level():
    assert addon._extract_reasoning({"reasoning_tokens": 42}) == 42


def test_reasoning_absent_is_none():
    assert addon._extract_reasoning({"prompt_tokens": 10}) is None
    assert addon._extract_reasoning({}) is None
    assert addon._extract_reasoning(None) is None


def test_reasoning_tokens_plain_json_body():
    body = json.dumps({"usage": {"output_tokens": 10,
                                 "output_tokens_details": {"reasoning_tokens": 777}}})
    assert addon._extract_reasoning_tokens(body) == 777
    assert addon._extract_reasoning_tokens(json.dumps({"usage": {"output_tokens": 10}})) is None
    assert addon._extract_reasoning_tokens("") is None


def test_reasoning_tokens_sse_last_wins():
    sse = (
        'data: {"usage": {"output_tokens_details": {"reasoning_tokens": 100}}}\n\n'
        'data: {"response": {"usage": {"output_tokens_details": {"reasoning_tokens": 250}}}}\n'
    )
    assert addon._extract_reasoning_tokens(sse) == 250


# ── Anthropic cache split (metrics chain) ─────────────────────────

def test_cache_split_read_and_write():
    u = {"input_tokens": 1200, "cache_read_input_tokens": 800,
         "cache_creation_input_tokens": 100}
    assert addon._extract_cache_split(u) == (800, 100)


def test_cache_split_absent_is_none_pair():
    assert addon._extract_cache_split({"input_tokens": 5}) == (None, None)
    assert addon._extract_cache_split({}) == (None, None)
    assert addon._extract_cache_split(None) == (None, None)


def test_cache_split_body_plain_json():
    body = json.dumps({"usage": {"input_tokens": 1200, "cache_read_input_tokens": 800,
                                 "cache_creation_input_tokens": 100}})
    assert addon._extract_cache_split_body(body) == (800, 100)
    assert addon._extract_cache_split_body(json.dumps({"usage": {"input_tokens": 1}})) == (None, None)


def test_cache_split_body_sse_cumulative_delta_not_doubled():
    body = (
        'event: message_start\ndata: {"type": "message_start", '
        '"message": {"usage": {"input_tokens": 1200, "cache_read_input_tokens": 800, '
        '"cache_creation_input_tokens": 100}}}\n\n'
        'event: message_delta\ndata: {"type": "message_delta", '
        '"usage": {"output_tokens": 42, "cache_read_input_tokens": 800, '
        '"cache_creation_input_tokens": 100}}\n'
    )
    assert addon._extract_cache_split_body(body) == (800, 100)


# ── API-key fingerprint (metrics chain) ───────────────────────────

def test_fingerprint_bearer_token():
    fp = addon._fingerprint_key({"Authorization": "Bearer sk-secret-123"})
    import hashlib as _hl
    assert fp == _hl.sha256(b"sk-secret-123").hexdigest()[:16]
    assert len(fp) == 16
    assert "sk-secret-123" not in fp  # non-reversible


def test_fingerprint_bearer_case_insensitive_header():
    assert (addon._fingerprint_key({"authorization": "Bearer abc"}) ==
            addon._fingerprint_key({"Authorization": "Bearer abc"}))


def test_fingerprint_api_key_headers():
    assert (addon._fingerprint_key({"x-api-key": "k1"}) ==
            addon._fingerprint_key({"X-Api-Key": "k1"}))
    assert addon._fingerprint_key({"api-key": "k2"}) is not None
    # different secrets -> different fingerprints
    assert addon._fingerprint_key({"x-api-key": "k1"}) != addon._fingerprint_key({"x-api-key": "k2"})


def test_fingerprint_missing_or_empty_is_none():
    assert addon._fingerprint_key({}) is None
    assert addon._fingerprint_key(None) is None
    assert addon._fingerprint_key({"Authorization": ""}) is None
    assert addon._fingerprint_key({"Authorization": "Bearer "}) is None
    assert addon._fingerprint_key({"Content-Type": "application/json"}) is None


def test_response_record_carries_new_fields():
    """Fake-flow integration: response() emits reasoning/cache-split/key_fp."""
    import hashlib as _hl

    class _Headers(dict):
        pass

    class _Req:
        method = "POST"
        path = "/v1/chat/completions"
        host = "api.openai.com"
        timestamp_start = 1000.0
        headers = _Headers({"Authorization": "Bearer fp-secret"})
        def get_text(self):
            return json.dumps({"model": "gpt-4o", "messages": [
                {"role": "user", "content": "private prompt text"}]})

    class _Resp:
        status_code = 200
        timestamp_end = 1001.0
        def get_text(self):
            return json.dumps({"usage": {
                "prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150,
                "completion_tokens_details": {"reasoning_tokens": 30},
                "cache_read_input_tokens": 80, "cache_creation_input_tokens": 5,
            }})

    class _Flow:
        metadata = {}
        request = _Req()
        response = _Resp()
        server_conn = None
        client_conn = type("C", (), {"peername": ("127.0.0.1", 9999)})()

    cap = addon.LLMCapture()
    seen = {}
    cap._log = seen.update
    spans = []
    cap._otlp = type("X", (), {"submit": staticmethod(spans.append)})()
    cap.response(_Flow())
    # the same record is also exported as one span, timed from the flow
    (span,) = spans
    assert span["startTimeUnixNano"] == str(1000 * 10**9)
    assert span["endTimeUnixNano"] == str(1001 * 10**9)
    assert seen["reasoning_tokens"] == 30
    assert seen["cache_read_input_tokens"] == 80
    assert seen["cache_creation_input_tokens"] == 5
    assert seen["key_fp"] == _hl.sha256(b"fp-secret").hexdigest()[:16]
    assert seen["cached_tokens"] == 80  # legacy read-preferred roll-up unchanged
    assert seen["request_msgs"] == 1
    # counts, never content: no prompt text anywhere in the record
    assert "prompt_preview" not in seen
    assert "private prompt text" not in json.dumps(seen)


def test_response_record_missing_auth_is_null_key():
    class _Req:
        method = "POST"
        path = "/v1/x"
        host = "api.openai.com"
        timestamp_start = 1000.0
        headers = {}
        def get_text(self):
            return json.dumps({"model": "m", "messages": []})

    class _Resp:
        status_code = 200
        timestamp_end = 1001.0
        def get_text(self):
            return json.dumps({"usage": {"prompt_tokens": 1, "completion_tokens": 1}})

    class _Flow:
        metadata = {}
        request = _Req()
        response = _Resp()
        server_conn = None
        client_conn = type("C", (), {"peername": ("127.0.0.1", 9999)})()

    cap = addon.LLMCapture()
    seen = {}
    cap._log = seen.update
    cap.response(_Flow())
    assert seen["key_fp"] is None
    assert seen["reasoning_tokens"] is None


def test_response_record_preserves_openrouter_reported_cost_only():
    class _Req:
        method = "POST"
        path = "/api/v1/chat/completions"
        host = "openrouter.ai"
        timestamp_start = 1000.0
        headers = {}

        def get_text(self):
            return '{"model":"m","messages":[]}'

    class _Resp:
        status_code = 200
        timestamp_end = 1001.0

        def get_text(self):
            return '{"usage":{"cost":0}}'

    flow = type("Flow", (), {
        "metadata": {}, "request": _Req(), "response": _Resp(),
        "server_conn": None,
        "client_conn": type("C", (), {"peername": ("127.0.0.1", 9999)})(),
    })()
    cap = addon.LLMCapture()
    seen = {}
    cap._log = seen.update
    cap._otlp = None
    cap.response(flow)
    assert seen["reported_cost_usd"] == 0
    assert seen["reported_cost_source"] == "openrouter.usage.cost"


def test_other_provider_reported_cost_is_not_assumed_usd():
    class _Req:
        method = "POST"
        path = "/v1/chat/completions"
        host = "api.openai.com"
        timestamp_start = 1000.0
        headers = {}

        def get_text(self):
            return '{"model":"m","messages":[]}'

    class _Resp:
        status_code = 200
        timestamp_end = 1001.0

        def get_text(self):
            return '{"usage":{"cost":0.5}}'

    flow = type("Flow", (), {
        "metadata": {}, "request": _Req(), "response": _Resp(),
        "server_conn": None,
        "client_conn": type("C", (), {"peername": ("127.0.0.1", 9999)})(),
    })()
    cap = addon.LLMCapture()
    seen = {}
    cap._log = seen.update
    cap._otlp = None
    cap.response(flow)
    assert "reported_cost_usd" not in seen


# ── provider-base-URL audit (metrics chain) ───────────────────────

# Every distinct non-empty host seen in the live capture store (all history
# to 2026-09-04: openrouter, nous, opencode, deepseek, google, openai,
# anthropic). No live calls are made — this asserts the static audit set is
# covered by the addon's LLM_HOSTS substring list.
AUDIT_HOSTS = [
    "openrouter.ai",
    "inference-api.nousresearch.com",
    "opencode.ai",
    "api.deepseek.com",
    "generativelanguage.googleapis.com",
    "daily-cloudcode-pa.googleapis.com",
    "api.openai.com",
    "api.anthropic.com",
]


def test_audit_hosts_covered_by_addon():
    for host in AUDIT_HOSTS:
        assert addon._is_llm_host(host), host


def test_audit_hosts_provider_attribution():
    assert addon._provider_for("inference-api.nousresearch.com") == "nous"
    assert addon._provider_for("opencode.ai") == "opencode"
    assert addon._provider_for("openrouter.ai") == "openrouter"


# ── OTLP export (GenAI semantic conventions) ─────────────────────────────

def _span_attrs(span):
    out = {}
    for a in span["attributes"]:
        (kind, v), = a["value"].items()
        out[a["key"]] = int(v) if kind == "intValue" else v
    return out


def test_otlp_span_anthropic_shape_adds_cache_to_input():
    rec = {"host": "api.anthropic.com", "provider": "anthropic", "app": "claude",
           "method": "POST", "path": "/v1/messages", "status": 200,
           "model": "claude-haiku-4-5", "request_msgs": 3, "key_fp": "abc",
           "prompt_tokens": 10, "completion_tokens": 42, "cached_tokens": 12420,
           "cache_read_input_tokens": 12420, "cache_creation_input_tokens": 14624,
           "reasoning_tokens": None}
    span = addon._to_otlp_span(rec, 1_000, 2_000)
    a = _span_attrs(span)
    assert span["name"] == "chat claude-haiku-4-5" and span["kind"] == 3
    assert span["startTimeUnixNano"] == "1000" and span["endTimeUnixNano"] == "2000"
    assert a["gen_ai.provider.name"] == "anthropic"
    assert a["gen_ai.operation.name"] == "chat"
    # semconv: input_tokens INCLUDES cached tokens
    assert a["gen_ai.usage.input_tokens"] == 10 + 12420 + 14624
    assert a["gen_ai.usage.cache_read.input_tokens"] == 12420
    assert a["gen_ai.usage.cache_creation.input_tokens"] == 14624
    assert a["gen_ai.usage.output_tokens"] == 42
    assert a["process.executable.name"] == "claude"
    assert a["mitm.request_msgs"] == 3 and a["mitm.key_fp"] == "abc"
    assert "gen_ai.usage.reasoning.output_tokens" not in a  # None → omitted
    assert "error.type" not in a and span["status"] == {}


def test_otlp_span_openai_shape_keeps_prompt_as_input():
    rec = {"host": "openrouter.ai", "provider": "openrouter", "app": "python3",
           "method": "POST", "path": "/api/v1/chat/completions", "status": 429,
           "model": "x/y:free", "prompt_tokens": 100, "completion_tokens": 0,
           "cached_tokens": 30, "reasoning_tokens": 5,
           "cache_read_input_tokens": None, "cache_creation_input_tokens": None}
    span = addon._to_otlp_span(rec, 1, 2)
    a = _span_attrs(span)
    assert a["gen_ai.provider.name"] == "openrouter"   # not well-known: kept
    assert a["gen_ai.usage.input_tokens"] == 100       # already includes cached
    assert a["gen_ai.usage.cache_read.input_tokens"] == 30
    assert a["gen_ai.usage.reasoning.output_tokens"] == 5
    assert a["error.type"] == "429" and span["status"] == {"code": 2}


def test_otlp_semconv_provider_and_operation_mapping():
    assert addon._semconv_provider("mistral", "api.mistral.ai") == "mistral_ai"
    assert addon._semconv_provider("google", "aiplatform.googleapis.com") == "gcp.vertex_ai"
    assert addon._semconv_provider("google", "generativelanguage.googleapis.com") == "gcp.gemini"
    assert addon._semconv_operation("/v1/embeddings") == "embeddings"
    assert addon._semconv_operation("/v1/models") is None
    assert addon._semconv_operation("/v1beta/models/g:generateContent?model=g") == "chat"


def test_otlp_exporter_posts_otlp_json():
    import http.server
    import threading
    got = []

    class H(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            got.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
            self.send_response(200)
            self.end_headers()

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        exp = addon._OtlpExporter(f"http://127.0.0.1:{srv.server_port}", interval=3600)
        exp.submit({"name": "s1"})
        exp.submit({"name": "s2"})
        exp.flush()
    finally:
        srv.shutdown()
    (path, body), = got
    assert path == "/v1/traces"
    rs = body["resourceSpans"][0]
    assert rs["resource"]["attributes"][0]["value"]["stringValue"] == "monitok-capture"
    assert [s["name"] for s in rs["scopeSpans"][0]["spans"]] == ["s1", "s2"]


def test_otlp_exporter_unreachable_never_raises(capsys):
    exp = addon._OtlpExporter("http://127.0.0.1:9", interval=3600)
    exp.submit({"name": "s"})
    exp.flush()
    exp.submit({"name": "s"})
    exp.flush()
    assert capsys.readouterr().err.count("OTLP export") == 1  # one warning per outage


# ── no-model calls: no line, counted per host ────────────────────

def _flow(host, path, body, resp_body, status=200, method="POST"):
    class _Req:
        timestamp_start = 1000.0
        headers = {}

        def get_text(self):
            return body

    _Req.method, _Req.path, _Req.host = method, path, host

    class _Resp:
        status_code = status
        timestamp_end = 1001.0

        def get_text(self):
            return resp_body

    return type("Flow", (), {
        "metadata": {}, "request": _Req(), "response": _Resp(),
        "server_conn": None,
        "client_conn": type("C", (), {"peername": ("127.0.0.1", 9999)})(),
    })()


@pytest.fixture
def cap_in_tmp(monkeypatch, tmp_path):
    monkeypatch.setattr(addon, "LOG_DIR", str(tmp_path))
    cap = addon.LLMCapture()
    cap._otlp = None
    logged = []
    cap._log = logged.append
    return cap, logged, tmp_path


def _skipped_file(tmp_path):
    (p,) = tmp_path.glob("skipped-*.json")
    return json.loads(p.read_text())


def test_telemetry_call_writes_no_line_and_is_counted(cap_in_tmp):
    cap, logged, tmp_path = cap_in_tmp
    for _ in range(3):
        cap.response(_flow("api.anthropic.com", "/api/event_logging/batch",
                           '{"events": [{"event_data": {"x": 1}}]}', '{"accepted": 1}'))
    cap.response(_flow("openrouter.ai", "/models", "", "<html>page</html>", method="GET"))
    assert logged == []
    assert cap._skipped == {"api.anthropic.com": 3, "openrouter.ai": 1}
    cap.done()
    data = _skipped_file(tmp_path)
    assert data["skipped"] == {"api.anthropic.com": 3, "openrouter.ai": 1}
    assert data["day"] == cap._skipped_day
    assert not list(tmp_path.glob("*.tmp"))


def test_chat_call_with_model_is_still_written(cap_in_tmp):
    cap, logged, tmp_path = cap_in_tmp
    cap.response(_flow("api.anthropic.com", "/v1/messages",
                       '{"model": "claude-x", "messages": []}', '{"usage": {}}'))
    (rec,) = logged
    assert rec["model"] == "claude-x"
    assert cap._skipped == {}
    assert not list(tmp_path.glob("skipped-*.json"))


def test_model_only_in_query_or_response_is_still_written(cap_in_tmp):
    cap, logged, _ = cap_in_tmp
    cap.response(_flow("generativelanguage.googleapis.com", "/v1/x?model=gem-1", "", "{}"))
    cap.response(_flow("api.openai.com", "/v1/relay", "not json", '{"model": "up-1"}'))
    assert [r["model"] for r in logged] == ["gem-1", None]
    assert logged[1]["resp_model"] == "up-1"
    assert cap._skipped == {}


def test_failed_chat_call_without_model_is_counted_not_written(cap_in_tmp):
    cap, logged, _ = cap_in_tmp
    cap.response(_flow("api.openai.com", "/v1/chat/completions", "not json", "oops", status=502))
    assert logged == []
    assert cap._skipped == {"api.openai.com": 1}


def test_skipped_counts_survive_a_restart_and_rollover(cap_in_tmp, monkeypatch):
    cap, _, tmp_path = cap_in_tmp
    cap.response(_flow("api.anthropic.com", "/api/event_logging/batch", "{}", "{}"))
    cap.done()
    cap2 = addon.LLMCapture()  # same day, new process
    cap2._otlp = None
    cap2.response(_flow("api.anthropic.com", "/api/event_logging/batch", "{}", "{}"))
    cap2.done()
    assert _skipped_file(tmp_path)["skipped"] == {"api.anthropic.com": 2}
    # day change: the old file is closed, the new day continues from its own file
    day1 = cap2._skipped_day
    cap2._skipped_day = "2000-01-01"
    cap2._skipped = {"api.anthropic.com": 7}
    cap2._skipped_dirty = True
    cap2.response(_flow("api.anthropic.com", "/api/event_logging/batch", "{}", "{}"))
    old = json.loads((tmp_path / "skipped-2000-01-01.json").read_text())
    assert old["skipped"] == {"api.anthropic.com": 7}
    assert cap2._skipped == {"api.anthropic.com": 3}  # 2 saved today + this call
    assert cap2._skipped_day == day1


def test_skipped_write_failure_never_raises(cap_in_tmp, monkeypatch, capsys):
    cap, _, tmp_path = cap_in_tmp
    monkeypatch.setattr(addon, "LOG_DIR", str(tmp_path / "missing" / "dir"))
    cap.response(_flow("api.anthropic.com", "/api/event_logging/batch", "{}", "{}"))
    cap.done()
    assert cap._skipped == {"api.anthropic.com": 1}
    assert "skipped-count write failed" in capsys.readouterr().err


# ── SSE passthrough: live forwarding + bounded usage copy ────────

OPENAI_CHAT_SSE = (
    'data: {"id":"c1","choices":[{"delta":{"content":"hi"}}],"usage":null}\n\n'
    'data: {"id":"c1","choices":[],"usage":{"prompt_tokens":321,'
    '"completion_tokens":17,"total_tokens":338,'
    '"prompt_tokens_details":{"cached_tokens":64},'
    '"completion_tokens_details":{"reasoning_tokens":5}}}\n\n'
    'data: [DONE]\n\n'
)

RESPONSES_SSE = (
    'event: response.created\n'
    'data: {"type":"response.created","response":{"id":"r1","model":"gpt-up","usage":null}}\n\n'
    'event: response.output_text.delta\n'
    'data: {"type":"response.output_text.delta","delta":"hello"}\n\n'
    'event: response.completed\n'
    'data: {"type":"response.completed","response":{"id":"r1","model":"gpt-up",'
    '"usage":{"input_tokens":210,"output_tokens":33,"total_tokens":243,'
    '"input_tokens_details":{"cached_tokens":100},'
    '"output_tokens_details":{"reasoning_tokens":12}}}}\n\n'
)

OPENROUTER_SSE = (
    'data: {"id":"g1","choices":[{"delta":{"content":"yo"}}]}\n\n'
    'data: {"id":"g1","choices":[],"usage":{"prompt_tokens":50,"completion_tokens":9,'
    '"total_tokens":59,"cost":0.00042}}\n\n'
    'data: [DONE]\n\n'
)

_STREAM_CASES = {
    "anthropic": ("api.anthropic.com", "/v1/messages", "claude-x", ANTHROPIC_SSE),
    "openai-chat": ("api.openai.com", "/v1/chat/completions", "gpt-x", OPENAI_CHAT_SSE),
    "responses": ("api.openai.com", "/v1/responses", "gpt-x", RESPONSES_SSE),
    "openrouter": ("openrouter.ai", "/api/v1/chat/completions", "or/model", OPENROUTER_SSE),
}


class _SseHeaders(dict):
    def get(self, key, default=None):
        for k, v in self.items():
            if k.lower() == key.lower():
                return v
        return default


def _sse_flow(host, path, model, headers=None, body_text=None, fid="f1"):
    """Fake flow. body_text=None mimics a streamed body (get_text() is None)."""
    class _Req:
        timestamp_start = 1000.0
        method = "POST"
        headers = {}

        def get_text(self):
            return json.dumps({"model": model, "messages": []}) if model else ""

    _Req.path, _Req.host = path, host

    class _Resp:
        status_code = 200
        timestamp_end = 1004.0
        stream = False

        def get_text(self):
            return body_text

    _Resp.headers = _SseHeaders(
        {"Content-Type": "text/event-stream; charset=utf-8"} if headers is None else headers)
    return type("Flow", (), {
        "id": fid, "metadata": {}, "request": _Req(), "response": _Resp(),
        "server_conn": None,
        "client_conn": type("C", (), {"peername": ("127.0.0.1", 9999)})(),
    })()


def _new_cap(monkeypatch, tmp_path):
    monkeypatch.setattr(addon, "LOG_DIR", str(tmp_path))
    cap = addon.LLMCapture()
    cap._otlp = None
    logged = []
    cap._log = logged.append
    return cap, logged


def _forward(flow, body, size=7):
    """Feed body through the flow's stream function like mitmproxy does."""
    raw = body.encode() if isinstance(body, str) else body
    out = []
    fn = flow.response.stream
    for i in range(0, len(raw), size):
        out.append(fn(raw[i:i + size]))
    out.append(fn(b""))
    return b"".join(out)


@pytest.mark.parametrize("name", sorted(_STREAM_CASES))
def test_streamed_row_equals_buffered_row(monkeypatch, tmp_path, name):
    host, path, model, body = _STREAM_CASES[name]
    cap, logged = _new_cap(monkeypatch, tmp_path)
    buffered = _sse_flow(host, path, model, body_text=body, fid="buf")
    cap.response(buffered)
    streamed = _sse_flow(host, path, model, fid="live")
    cap.responseheaders(streamed)
    assert callable(streamed.response.stream)
    assert _forward(streamed, body) == body.encode()  # bytes untouched
    cap.response(streamed)
    ref, live = logged
    assert live["prompt_tokens"] is not None
    live.pop("ttft_s", None)  # only a streamed call has one
    assert live == {**ref, "ts": live["ts"]}
    assert cap._sse == {}


def test_streamed_openrouter_reported_cost_kept(monkeypatch, tmp_path):
    host, path, model, body = _STREAM_CASES["openrouter"]
    cap, logged = _new_cap(monkeypatch, tmp_path)
    f = _sse_flow(host, path, model)
    cap.responseheaders(f)
    _forward(f, body)
    cap.response(f)
    (rec,) = logged
    assert rec["reported_cost_usd"] == 0.00042
    assert rec["reported_cost_source"] == "openrouter.usage.cost"
    assert (rec["prompt_tokens"], rec["completion_tokens"]) == (50, 9)


def test_streamed_anthropic_values(monkeypatch, tmp_path):
    cap, logged = _new_cap(monkeypatch, tmp_path)
    f = _sse_flow("api.anthropic.com", "/v1/messages", "claude-x")
    cap.responseheaders(f)
    _forward(f, ANTHROPIC_SSE)
    cap.response(f)
    (rec,) = logged
    assert (rec["prompt_tokens"], rec["completion_tokens"]) == (1200, 42)
    assert rec["cache_read_input_tokens"] == 800
    assert rec["cache_creation_input_tokens"] == 100
    assert rec["latency_s"] == 4.0  # full round trip, as before


def test_streamed_model_only_in_response_is_written(monkeypatch, tmp_path):
    """No model in the request: the copy still feeds resp_model, so the row is
    written, not counted as skipped."""
    cap, logged = _new_cap(monkeypatch, tmp_path)
    f = _sse_flow("api.openai.com", "/v1/relay", None)
    cap.responseheaders(f)
    _forward(f, RESPONSES_SSE)
    cap.response(f)
    (rec,) = logged
    assert rec["model"] is None and rec["resp_model"] == "gpt-up"
    assert rec["prompt_tokens"] == 210
    assert cap._skipped == {}


def test_streamed_call_without_any_model_is_counted(monkeypatch, tmp_path):
    cap, logged = _new_cap(monkeypatch, tmp_path)
    f = _sse_flow("api.anthropic.com", "/api/events", None)
    cap.responseheaders(f)
    _forward(f, "data: {\"ok\": 1}\n\n")
    cap.response(f)
    assert logged == []
    assert cap._skipped == {"api.anthropic.com": 1}
    assert cap._sse == {}


@pytest.mark.parametrize("host,headers", [
    ("example.org", None),                                              # not an LLM host
    ("api.openai.com", {"Content-Type": "application/json"}),           # not SSE
    ("api.openai.com", {}),                                             # no content type
    ("api.openai.com", {"Content-Type": "text/event-stream",
                        "Content-Encoding": "gzip"}),                   # compressed: stays buffered
])
def test_responseheaders_leaves_other_responses_buffered(monkeypatch, tmp_path, host, headers):
    cap, logged = _new_cap(monkeypatch, tmp_path)
    f = _sse_flow(host, "/v1/chat/completions", "m", headers=headers)
    cap.responseheaders(f)
    assert f.response.stream is False
    assert cap._sse == {}


def test_responseheaders_identity_encoding_still_streams(monkeypatch, tmp_path):
    cap, _ = _new_cap(monkeypatch, tmp_path)
    f = _sse_flow("api.openai.com", "/v1/chat/completions", "m",
                  headers={"content-type": "Text/Event-Stream", "content-encoding": "identity"})
    cap.responseheaders(f)
    assert callable(f.response.stream)


def test_buffered_response_path_unchanged(monkeypatch, tmp_path):
    """A non-SSE response with a body is read through get_text, as before."""
    cap, logged = _new_cap(monkeypatch, tmp_path)
    f = _sse_flow("api.openai.com", "/v1/chat/completions", "gpt-x",
                  headers={"Content-Type": "application/json"},
                  body_text='{"usage":{"prompt_tokens":3,"completion_tokens":4}}')
    cap.responseheaders(f)
    cap.response(f)
    assert (logged[0]["prompt_tokens"], logged[0]["completion_tokens"]) == (3, 4)


def test_bounded_copy_keeps_usage_of_a_huge_stream(monkeypatch, tmp_path):
    """A stream far larger than head + tail: memory stays bounded, tokens right."""
    cap, logged = _new_cap(monkeypatch, tmp_path)
    middle = "".join(
        'event: content_block_delta\ndata: {"type":"content_block_delta","delta":'
        '{"type":"text_delta","text":"%s"}}\n\n' % ("x" * 200) for _ in range(6000))
    body = ANTHROPIC_SSE.split("event: content_block_delta")[0] + middle + \
        "event: message_delta" + ANTHROPIC_SSE.split("event: message_delta")[1]
    assert len(body) > 4 * (addon._SSE_HEAD_BYTES + addon._SSE_TAIL_BYTES) // 2
    f = _sse_flow("api.anthropic.com", "/v1/messages", "claude-x")
    cap.responseheaders(f)
    copy = cap._sse["f1"]
    assert _forward(f, body, size=4093) == body.encode()
    held = len(copy.head) + sum(len(c) for c in copy.tail)
    assert copy.dropped
    assert held < addon._SSE_HEAD_BYTES + addon._SSE_TAIL_BYTES + 2 * 4093
    cap.response(f)
    (rec,) = logged
    assert (rec["prompt_tokens"], rec["completion_tokens"]) == (1200, 42)
    assert rec["cache_read_input_tokens"] == 800
    assert rec["cache_creation_input_tokens"] == 100


def test_bounded_copy_one_chunk_bigger_than_tail():
    copy = addon._SseCopy()
    tap = addon._sse_tap(copy)
    big = b"data: x\n" * (addon._SSE_TAIL_BYTES // 8 + 5000)
    assert tap(b"data: head\n") == b"data: head\n"
    assert tap(big) == big
    assert tap(b'data: {"usage": {"prompt_tokens": 1}}\n') .endswith(b"}\n")
    assert len(copy.head) + copy.tail_size <= addon._SSE_HEAD_BYTES + addon._SSE_TAIL_BYTES + 64
    assert 'prompt_tokens' in copy.text()


def test_cut_events_at_the_seams_never_parse():
    copy = addon._SseCopy()
    line = 'data: {"usage": {"prompt_tokens": 7, "completion_tokens": 8}}\n'
    for _ in range(3):  # fill the head with cut-off usage lines, then the tail
        copy.add(line.encode() * ((addon._SSE_HEAD_BYTES + addon._SSE_TAIL_BYTES) // len(line)))
    assert copy.dropped
    for row in copy.text().splitlines():
        assert row == "" or row == line.strip()


def test_copy_error_does_not_change_forwarded_chunks(monkeypatch, tmp_path, capsys):
    cap, logged = _new_cap(monkeypatch, tmp_path)
    f = _sse_flow("api.anthropic.com", "/v1/messages", "claude-x")
    cap.responseheaders(f)
    copy = cap._sse["f1"]

    def boom(chunk):
        raise RuntimeError("copy broke")

    copy.add = boom
    chunks = [b"data: a\n\n", b"data: b\n\n", b""]
    assert [f.response.stream(c) for c in chunks] == chunks
    assert copy.dead
    cap.response(f)
    (rec,) = logged  # the model is in the request: row written, usage absent
    assert rec["model"] == "claude-x"
    assert rec["prompt_tokens"] is None and rec["completion_tokens"] is None


def test_copy_error_with_model_only_in_response_is_counted(monkeypatch, tmp_path):
    cap, logged = _new_cap(monkeypatch, tmp_path)
    f = _sse_flow("api.openai.com", "/v1/relay", None)
    cap.responseheaders(f)
    cap._sse["f1"].kill()
    _forward(f, RESPONSES_SSE)
    cap.response(f)
    assert logged == [] and cap._skipped == {"api.openai.com": 1}


def test_error_hook_drops_the_copy(monkeypatch, tmp_path):
    cap, logged = _new_cap(monkeypatch, tmp_path)
    f = _sse_flow("api.anthropic.com", "/v1/messages", "claude-x")
    cap.responseheaders(f)
    assert "f1" in cap._sse
    cap.error(f)  # client or upstream cut the stream: no response hook
    assert cap._sse == {} and logged == []


def test_live_stream_cap_falls_back_to_buffered(monkeypatch, tmp_path):
    cap, _ = _new_cap(monkeypatch, tmp_path)
    for i in range(addon._SSE_MAX_LIVE):
        cap.responseheaders(_sse_flow("api.openai.com", "/v1/x", "m", fid=f"s{i}"))
    extra = _sse_flow("api.openai.com", "/v1/x", "m", fid="extra")
    cap.responseheaders(extra)
    assert extra.response.stream is False and "extra" not in cap._sse
    for c in cap._sse.values():  # stale copies are purged, freeing the slots
        c.created -= addon._SSE_STALE_S + 1
    again = _sse_flow("api.openai.com", "/v1/x", "m", fid="again")
    cap.responseheaders(again)
    assert callable(again.response.stream)


def test_responseheaders_never_raises(monkeypatch, tmp_path, capsys):
    cap, _ = _new_cap(monkeypatch, tmp_path)
    cap.responseheaders(type("Broken", (), {})())  # no response/request at all
    assert "sse passthrough skipped" in capsys.readouterr().err
