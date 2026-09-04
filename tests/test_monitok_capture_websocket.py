"""Synthetic public Responses events, not recorded private Codex traffic."""
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture
def capture(monkeypatch, tmp_path):
    monkeypatch.setenv("MONITOK_LOG_DIR", str(tmp_path))
    monkeypatch.setenv("MONITOK_OTLP_ENDPOINT", "")
    spec = importlib.util.spec_from_file_location(
        "ws_capture", Path(__file__).parents[1] / "capture/monitok_capture.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    cap = module.addons[0]
    yield module, cap, tmp_path
    if cap._fh:
        cap._fh.close()


def flow(host="chatgpt.com", path="/backend-api/codex/responses"):
    return SimpleNamespace(
        metadata={"app": "codex", "peer": "127.0.0.1:1234"},
        request=SimpleNamespace(
            host=host, path=path, method="GET", timestamp_start=1,
            headers={"Host": host, "Authorization": "Bearer private-credential"},
            get_text=lambda: "",
        ),
        response=SimpleNamespace(status_code=101, timestamp_end=2, get_text=lambda: ""),
        server_conn=None, websocket=SimpleNamespace(messages=[]),
    )


def send(cap, f, event, timestamp, client=False, binary=False):
    content = json.dumps(event).encode() if not isinstance(event, bytes) else event
    f.websocket.messages.append(SimpleNamespace(
        content=content, from_client=client, timestamp=timestamp, is_text=not binary,
    ))
    cap.websocket_message(f)


def created(rid, model="gpt-test"):
    return {"type": "response.created", "response": {"id": rid, "model": model}}


def completed(rid, usage=None, model="gpt-test"):
    return {"type": "response.completed", "response": {
        "id": rid, "model": model, "usage": usage,
        "output": [{"text": "private-output"}],
    }}


def rows(cap, root):
    if cap._fh:
        cap._fh.flush()
    return [json.loads(line) for p in root.glob("*.jsonl") for line in p.read_text().splitlines()]


def test_repeated_overlapping_calls_are_separate_and_private(capture):
    _, cap, root = capture
    f = flow()
    cap.response(f)  # upgrade handshake must not emit a generation
    cap.websocket_start(f)
    send(cap, f, {"type": "response.create", "model": "request-model", "input": "private-prompt"}, 9, client=True)
    send(cap, f, created("r1", "first"), 10)
    send(cap, f, created("r2", "second"), 11)
    send(cap, f, completed("r2", {"input_tokens": 20, "output_tokens": 4}, "second"), 13)
    send(cap, f, completed("r1", {"input_tokens": 10, "output_tokens": 2}, "first"), 15)
    send(cap, f, created("r3", "third"), 16)
    send(cap, f, completed("r3", {}, "third"), 18)
    result = rows(cap, root)
    assert [r["response_id"] for r in result] == ["r2", "r1", "r3"]
    assert [r["model"] for r in result] == ["second", "first", "third"]
    assert [r["latency_s"] for r in result] == [2, 5, 2]
    assert all(r["latency_basis"] == "response.created_to_completed" for r in result)
    assert all(r["status"] is None and r["response_status"] == "completed" for r in result)
    assert all(r["request_msgs"] is None for r in result)
    assert result[2]["prompt_tokens"] is None
    serialized = json.dumps(result) + repr(f.metadata)
    for private in ("private-prompt", "private-output", "private-credential"):
        assert private not in serialized


def test_duplicates_cache_reasoning_and_unverified_money(capture):
    _, cap, root = capture
    f = flow("api.openai.com", "/v1/responses?secret=private-query")
    cap.websocket_start(f)
    send(cap, f, created("r"), 10)
    event = completed("r", {"input_tokens": 100, "output_tokens": 30, "total_tokens": 130,
        "input_tokens_details": {"cached_tokens": 80},
        "output_tokens_details": {"reasoning_tokens": 15}, "cost": 0.123})
    send(cap, f, event, 12)
    send(cap, f, created("r"), 13)
    send(cap, f, event, 14)
    (r,) = rows(cap, root)
    assert (r["prompt_tokens"], r["completion_tokens"], r["total_tokens"]) == (100, 30, 130)
    assert r["cached_tokens"] == 80 and r["reasoning_tokens"] == 15
    assert "reported_cost_usd" not in r  # no verified OpenAI USD usage.cost contract
    assert r["path"] == "/v1/responses"


@pytest.mark.parametrize("host,path", [
    ("evilchatgpt.com", "/backend-api/codex/responses"),
    ("chatgpt.com.evil", "/backend-api/codex/responses"),
    ("chatgpt.com", "/backend-api/other"),
    ("api.openai.com", "/v1/realtime"),
    ("openrouter.ai", "/api/v1/responses"),
])
def test_unrelated_websockets_are_ignored(capture, host, path):
    _, cap, root = capture
    f = flow(host, path)
    cap.websocket_start(f)
    send(cap, f, completed("r", {"input_tokens": 1}), 10)
    assert rows(cap, root) == []


def test_malformed_binary_client_and_unrelated_events(capture):
    _, cap, root = capture
    f = flow()
    cap.websocket_start(f)
    for event in (b"not json", [], None, {"type": "response.completed", "response": []},
                  completed([], {}), {"type": "response.output_text.delta", "delta": "private-output"}):
        send(cap, f, event, 10)
    send(cap, f, completed("client", {}), 10, client=True)
    send(cap, f, completed("binary", {}), 10, binary=True)
    assert rows(cap, root) == []


def test_disconnect_and_missing_created_do_not_invent_timing(capture):
    _, cap, root = capture
    f = flow()
    cap.websocket_start(f)
    send(cap, f, created("unfinished"), 10)
    send(cap, f, completed("unobserved"), 12)
    (r,) = rows(cap, root)
    assert r["latency_s"] is None and r["latency_basis"] is None
    assert r["prompt_tokens"] is None
    cap.websocket_end(f)
    assert "llm_ws" not in f.metadata
    assert len(rows(cap, root)) == 1


def test_active_state_expiry_capacity_and_dedup_fail_closed(capture, monkeypatch):
    module, cap, root = capture
    monkeypatch.setattr(module, "_WS_MAX_ACTIVE", 2)
    monkeypatch.setattr(module, "_WS_MAX_COMPLETED", 2)
    monkeypatch.setattr(module, "_WS_ACTIVE_TTL", 5)
    f = flow()
    cap.websocket_start(f)
    send(cap, f, created("expired"), 1)
    send(cap, f, created("a"), 10)
    assert "expired" not in f.metadata["llm_ws"]["active"]
    send(cap, f, created("b"), 11)
    send(cap, f, completed("a"), 12)
    send(cap, f, completed("b"), 13)
    send(cap, f, completed("c"), 14)
    send(cap, f, completed("a"), 15)
    assert len(rows(cap, root)) == 2
    assert f.metadata["llm_ws"]["disabled"]
    cap.websocket_end(f)
    cap.websocket_start(f)
    for rid in ("x", "y", "z"):
        send(cap, f, created(rid), 20)
    assert f.metadata["llm_ws"]["disabled"]
    assert not f.metadata["llm_ws"]["active"]


@pytest.mark.parametrize("kind", ["response.failed", "response.incomplete"])
def test_noncompleted_terminals_cleanup_without_emitting(capture, kind):
    _, cap, root = capture
    f = flow()
    cap.websocket_start(f)
    send(cap, f, created("r"), 10)
    send(cap, f, {"type": kind, "response": {"id": "r"}}, 11)
    assert not f.metadata["llm_ws"]["active"]
    assert rows(cap, root) == []


def test_duplicate_created_and_connection_isolation(capture):
    _, cap, root = capture
    first, second = flow(), flow()
    cap.websocket_start(first)
    cap.websocket_start(second)
    send(cap, first, created("same-id", "first"), 10)
    send(cap, first, created("same-id", "wrong"), 11)
    send(cap, second, created("same-id", "second"), 12)
    send(cap, first, completed("same-id", model=None), 15)
    send(cap, second, completed("same-id", model=None), 16)
    result = rows(cap, root)
    assert [r["model"] for r in result] == ["first", "second"]
    assert [r["latency_s"] for r in result] == [5, 4]
    json.dumps(first.metadata)  # mitmproxy flow metadata remains serializable


@pytest.mark.parametrize("usage", [None, [], "private-usage", {
    "input_tokens": "private-usage", "output_tokens": True,
    "input_tokens_details": "private-usage", "total_tokens": -1,
    "output_tokens_details": {"reasoning_tokens": "private-usage"},
}])
def test_malformed_usage_is_not_persisted(capture, usage):
    _, cap, root = capture
    f = flow()
    cap.websocket_start(f)
    send(cap, f, completed("r", usage), 10)
    (r,) = rows(cap, root)
    assert r["prompt_tokens"] is None and r["completion_tokens"] is None
    assert r["reasoning_tokens"] is None and r["cached_tokens"] is None
    assert "private-usage" not in json.dumps(r)


def test_zero_usage_is_preserved_and_large_messages_ignored(capture, monkeypatch):
    module, cap, root = capture
    f = flow()
    cap.websocket_start(f)
    monkeypatch.setattr(module, "_WS_MAX_MESSAGE_BYTES", 10)
    send(cap, f, completed("large", {"input_tokens": 1}), 10)
    assert rows(cap, root) == []
    monkeypatch.setattr(module, "_WS_MAX_MESSAGE_BYTES", 4096)
    send(cap, f, completed("zero", {"input_tokens": 0, "output_tokens": 0,
        "input_tokens_details": {"cached_tokens": 0},
        "output_tokens_details": {"reasoning_tokens": 0}}), 11)
    (r,) = rows(cap, root)
    assert (r["prompt_tokens"], r["completion_tokens"], r["cached_tokens"], r["reasoning_tokens"]) == (0, 0, 0, 0)


@pytest.mark.parametrize("timestamp", [10 ** 400, 1e100, float("nan"), float("inf"), True])
def test_oversized_timestamp_does_not_crash_or_poison_dedup(capture, timestamp):
    _, cap, root = capture
    f = flow()
    cap.websocket_start(f)
    send(cap, f, completed("r"), timestamp)
    send(cap, f, completed("r"), 10)
    assert len(rows(cap, root)) == 1
