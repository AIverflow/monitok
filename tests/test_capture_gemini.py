"""Tests for native Gemini capture in the mitmproxy addon.

The native API (generativelanguage.googleapis.com) puts the model in the path
(``/v1beta/models/{model}:generateContent``, ``:streamGenerateContent``) and
the usage in ``usageMetadata``. The OpenAI-compatible mirror
(``/v1beta/openai/...``) must keep its body model and ``usage`` path.
The addon file is loaded via importlib because ``capture/`` is not importable.
"""
import importlib.util
import json
from pathlib import Path

import pytest

ADDON_PATH = Path(__file__).parent.parent / "capture" / "monitok_capture.py"
HOST = "generativelanguage.googleapis.com"


def load_addon():
    spec = importlib.util.spec_from_file_location("monitok_capture", ADDON_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


addon = load_addon()


# ── model from the path ───────────────────────────────────────────

@pytest.mark.parametrize("path,model", [
    ("/v1beta/models/gemini-2.5-flash:generateContent", "gemini-2.5-flash"),
    ("/v1beta/models/gemini-2.5-pro:streamGenerateContent", "gemini-2.5-pro"),
    ("/v1beta/models/gemini-2.5-flash:generateContent?key=AIza-redacted",
     "gemini-2.5-flash"),
    ("/v1/projects/p/locations/eu/publishers/google/models/gemini-3-pro"
     ":streamGenerateContent?alt=sse", "gemini-3-pro"),
])
def test_model_from_path(path, model):
    assert addon._gemini_model_from_path(path) == model


@pytest.mark.parametrize("path", [
    "/v1beta/models",                                     # models.list
    "/v1beta/models?key=k",
    "/v1beta/models/gemini-2.5-flash:countTokens",        # countTokens
    "/v1beta/models/text-embedding-004:embedContent",     # embedContent
    "/v1beta/models/gemini-2.5-flash:batchEmbedContents",
    "/v1beta/openai/chat/completions",                    # OpenAI mirror
    "/v1/chat/completions",
    "",
])
def test_non_generation_paths_are_not_detected(path):
    assert addon._gemini_model_from_path(path) is None


def test_openai_mirror_still_uses_body_model():
    """The compatible path keeps its body model detection untouched."""
    body = json.dumps({"model": "gemini-2.5-flash", "messages": []})
    assert addon._extract_model(body) == ("gemini-2.5-flash", 0)
    assert addon._gemini_model_from_path("/v1beta/openai/chat/completions") is None


# ── usageMetadata ────────────────────────────────────────────────

def test_usage_from_json_usage_metadata():
    body = json.dumps({
        "candidates": [{"content": {"parts": [{"text": "hi"}]}}],
        "usageMetadata": {"promptTokenCount": 100, "candidatesTokenCount": 20,
                          "totalTokenCount": 120},
        "modelVersion": "gemini-2.5-flash-001",
    })
    assert addon._gemini_usage(body) == (100, 20, 120, None, None)
    assert addon._gemini_resp_model(body) == "gemini-2.5-flash-001"


def test_usage_last_stream_chunk_wins():
    body = (
        'data: {"candidates":[{"content":{"parts":[{"text":"he"}]}}],'
        '"usageMetadata":{"promptTokenCount":100,"candidatesTokenCount":1},'
        '"modelVersion":"gemini-2.5-flash-001"}\n\n'
        'data: {"candidates":[{"content":{"parts":[{"text":"llo"}]}}],'
        '"usageMetadata":{"promptTokenCount":100,"candidatesTokenCount":20,'
        '"totalTokenCount":120}}\n\n'
    )
    assert addon._gemini_usage(body) == (100, 20, 120, None, None)
    assert addon._gemini_resp_model(body) == "gemini-2.5-flash-001"


def test_usage_absent_is_none():
    assert addon._gemini_usage('{"candidates": []}') is None
    assert addon._gemini_usage("") is None
    assert addon._gemini_usage("not json") is None
    assert addon._gemini_usage(None) is None
    assert addon._gemini_resp_model('{"candidates": []}') is None


def test_usage_rejects_non_numeric_counts():
    body = json.dumps({"usageMetadata": {"promptTokenCount": "100",
                                         "candidatesTokenCount": 20}})
    assert addon._gemini_usage(body) == (None, 20, None, None, None)


def test_usage_cache_and_thoughts_mapping():
    """prompt INCLUDES the cached part; thoughts are billed output."""
    body = json.dumps({"usageMetadata": {
        "promptTokenCount": 1000, "cachedContentTokenCount": 800,
        "candidatesTokenCount": 10, "thoughtsTokenCount": 40,
        "totalTokenCount": 1050,
    }})
    # completion = candidates + thoughts (total - prompt = 50)
    assert addon._gemini_usage(body) == (1000, 50, 1050, 800, 40)


def test_usage_completion_without_thoughts_is_unchanged():
    body = json.dumps({"usageMetadata": {"promptTokenCount": 7,
                                         "candidatesTokenCount": 3}})
    assert addon._gemini_usage(body) == (7, 3, None, None, None)


def test_usage_thoughts_without_candidates_are_still_output():
    body = json.dumps({"usageMetadata": {"promptTokenCount": 7,
                                         "thoughtsTokenCount": 40}})
    assert addon._gemini_usage(body) == (7, 40, None, None, 40)


# ── fake flows (same shape as tests/test_monitok_capture.py) ──────

class _SseHeaders(dict):
    def get(self, key, default=None):
        for k, v in self.items():
            if k.lower() == key.lower():
                return v
        return default


def _flow(path, req_body, resp_body, status=200, method="POST",
          content_type="application/json", fid="g1"):
    class _Req:
        timestamp_start = 1000.0
        headers = {}

        def get_text(self):
            return req_body

    _Req.method, _Req.path, _Req.host = method, path, HOST

    class _Resp:
        status_code = status
        timestamp_end = 1001.0
        stream = False

        def get_text(self):
            return resp_body

    _Resp.headers = _SseHeaders({"Content-Type": content_type})
    return type("Flow", (), {
        "id": fid, "metadata": {}, "request": _Req(), "response": _Resp(),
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


def _forward(flow, body, size=7):
    """Feed the body through the flow's stream function, like mitmproxy."""
    raw = body.encode() if isinstance(body, str) else body
    out = []
    fn = flow.response.stream
    for i in range(0, len(raw), size):
        out.append(fn(raw[i:i + size]))
    out.append(fn(b""))
    return b"".join(out)


GEMINI_REQUEST = json.dumps({"contents": [{"role": "user", "parts": [{"text": "hi"}]}]})

GEMINI_JSON = json.dumps({
    "candidates": [{"content": {"role": "model", "parts": [{"text": "hello"}]},
                    "finishReason": "STOP"}],
    "usageMetadata": {"promptTokenCount": 100, "candidatesTokenCount": 20,
                      "totalTokenCount": 120},
    "modelVersion": "gemini-2.5-flash-001",
})

GEMINI_SSE = (
    'data: {"candidates":[{"content":{"role":"model","parts":[{"text":"hel"}]}}],'
    '"modelVersion":"gemini-2.5-flash-001"}\n\n'
    'data: {"candidates":[{"content":{"role":"model","parts":[{"text":"lo"}]},'
    '"finishReason":"STOP"}],"usageMetadata":{"promptTokenCount":100,'
    '"candidatesTokenCount":20,"totalTokenCount":120},'
    '"modelVersion":"gemini-2.5-flash-001"}\n\n'
)


# ── end to end through response() ────────────────────────────────

def test_json_call_writes_one_line(cap_in_tmp):
    cap, logged, tmp_path = cap_in_tmp
    cap.response(_flow("/v1beta/models/gemini-2.5-flash:generateContent?key=AIza-secret",
                       GEMINI_REQUEST, GEMINI_JSON))
    (rec,) = logged
    assert rec["model"] == "gemini-2.5-flash"
    assert rec["provider"] == "google"
    assert rec["resp_model"] == "gemini-2.5-flash-001"
    assert (rec["prompt_tokens"], rec["completion_tokens"]) == (100, 20)
    assert rec["total_tokens"] == 120
    assert rec["cached_tokens"] is None and rec["cache_read_input_tokens"] is None
    assert rec["reasoning_tokens"] is None
    assert rec["status"] == 200
    assert rec["request_msgs"] == 0
    # the API key in the query string is never stored
    assert "AIza-secret" not in json.dumps(rec)
    assert rec["path"] == "/v1beta/models/gemini-2.5-flash:generateContent"
    assert cap._skipped == {}
    assert not list(tmp_path.glob("skipped-*.json"))


def test_streaming_call_writes_one_line(cap_in_tmp):
    cap, logged, tmp_path = cap_in_tmp
    flow = _flow("/v1beta/models/gemini-2.5-flash:streamGenerateContent?alt=sse",
                 GEMINI_REQUEST, None,
                 content_type="text/event-stream; charset=utf-8")
    cap.responseheaders(flow)
    assert callable(flow.response.stream)
    assert _forward(flow, GEMINI_SSE) == GEMINI_SSE.encode()  # bytes untouched
    cap.response(flow)
    (rec,) = logged
    assert rec["model"] == "gemini-2.5-flash"
    assert rec["resp_model"] == "gemini-2.5-flash-001"
    assert (rec["prompt_tokens"], rec["completion_tokens"]) == (100, 20)
    assert rec["total_tokens"] == 120
    assert rec["reasoning_tokens"] is None
    assert cap._skipped == {}
    assert cap._sse == {}
    assert not list(tmp_path.glob("skipped-*.json"))


def test_cache_is_not_counted_twice(cap_in_tmp):
    """cachedContentTokenCount is part of promptTokenCount: prompt stays whole."""
    cap, logged, _ = cap_in_tmp
    body = json.dumps({
        "candidates": [{"content": {"parts": [{"text": "ok"}]}}],
        "usageMetadata": {"promptTokenCount": 1000, "cachedContentTokenCount": 800,
                          "candidatesTokenCount": 20, "totalTokenCount": 1020},
        "modelVersion": "gemini-2.5-flash",
    })
    cap.response(_flow("/v1beta/models/gemini-2.5-flash:generateContent",
                       GEMINI_REQUEST, body))
    (rec,) = logged
    assert rec["prompt_tokens"] == 1000          # not 1000 + 800
    assert rec["cached_tokens"] == 800            # the one fact the parser reads
    # OpenAI shape on purpose: promptTokenCount already includes the cache, so an
    # Anthropic-style cache_read field would make the OTel span add it twice.
    assert rec["cache_read_input_tokens"] is None
    assert rec["cache_creation_input_tokens"] is None
    assert rec["completion_tokens"] == 20


def test_thoughts_land_in_reasoning(cap_in_tmp):
    cap, logged, _ = cap_in_tmp
    body = json.dumps({
        "candidates": [{"content": {"parts": [{"text": "ok"}]}}],
        "usageMetadata": {"promptTokenCount": 100, "candidatesTokenCount": 10,
                          "thoughtsTokenCount": 40, "totalTokenCount": 150},
        "modelVersion": "gemini-2.5-pro",
    })
    cap.response(_flow("/v1beta/models/gemini-2.5-pro:generateContent",
                       GEMINI_REQUEST, body))
    (rec,) = logged
    assert rec["reasoning_tokens"] == 40
    # thoughts are billed output: completion + prompt = totalTokenCount
    assert rec["completion_tokens"] == 50
    assert rec["total_tokens"] == 150


def test_otel_span_keeps_gemini_prompt_and_cache_apart(cap_in_tmp):
    """The span must not add the cache to a prompt that already includes it."""
    cap, logged, _ = cap_in_tmp
    body = json.dumps({
        "candidates": [{"content": {"parts": [{"text": "ok"}]}}],
        "usageMetadata": {"promptTokenCount": 10000, "cachedContentTokenCount": 8000,
                          "candidatesTokenCount": 500, "thoughtsTokenCount": 1500,
                          "totalTokenCount": 12000},
        "modelVersion": "gemini-2.5-pro-001",
    })
    cap.response(_flow("/v1beta/models/gemini-2.5-pro:generateContent",
                       GEMINI_REQUEST, body))
    (rec,) = logged
    span = addon._to_otlp_span(rec, 1, 2)
    attrs = {}
    for a in span["attributes"]:
        (kind, v), = a["value"].items()
        attrs[a["key"]] = int(v) if kind == "intValue" else v
    assert attrs["gen_ai.provider.name"] == "gcp.gemini"
    assert attrs["gen_ai.usage.input_tokens"] == 10000      # not 10000 + 8000
    assert attrs["gen_ai.usage.cache_read.input_tokens"] == 8000
    assert "gen_ai.usage.cache_creation.input_tokens" not in attrs
    assert attrs["gen_ai.usage.output_tokens"] == 2000       # 500 + 1500 thoughts
    assert attrs["gen_ai.usage.reasoning.output_tokens"] == 1500


@pytest.mark.parametrize("path,method", [
    ("/v1beta/models", "GET"),
    ("/v1beta/models?key=k", "GET"),
    ("/v1beta/models/gemini-2.5-flash:countTokens", "POST"),
    ("/v1beta/models/text-embedding-004:embedContent", "POST"),
])
def test_non_generation_calls_write_no_line(cap_in_tmp, path, method):
    cap, logged, tmp_path = cap_in_tmp
    cap.response(_flow(path, '{"contents": []}',
                       '{"totalTokens": 7, "embedding": {"values": [0.1]}}',
                       method=method))
    assert logged == []
    assert cap._skipped == {HOST: 1}
    cap.done()
    (f,) = tmp_path.glob("skipped-*.json")
    assert json.loads(f.read_text())["skipped"] == {HOST: 1}


def test_error_response_still_names_the_path_model(cap_in_tmp):
    cap, logged, _ = cap_in_tmp
    cap.response(_flow("/v1beta/models/gemini-2.5-flash:generateContent",
                       GEMINI_REQUEST,
                       '{"error":{"code":429,"message":"quota"}}', status=429))
    (rec,) = logged
    assert rec["status"] == 429
    assert rec["model"] == "gemini-2.5-flash"
    assert rec["prompt_tokens"] is None and rec["completion_tokens"] is None


def test_openai_compatible_mirror_is_unchanged(cap_in_tmp):
    cap, logged, tmp_path = cap_in_tmp
    body = json.dumps({
        "id": "c1", "model": "gemini-2.5-flash",
        "choices": [{"message": {"role": "assistant", "content": "hello"}}],
        "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
    })
    cap.response(_flow("/v1beta/openai/chat/completions",
                       json.dumps({"model": "gemini-2.5-flash", "messages": []}),
                       body))
    (rec,) = logged
    assert rec["model"] == "gemini-2.5-flash"
    assert (rec["prompt_tokens"], rec["completion_tokens"]) == (100, 20)
    assert "resp_model" not in rec  # body model, no modelVersion
    assert cap._skipped == {}


# ── what the dashboard gets from such a line ─────────────────────

def test_parsed_line_shows_google_and_unpriced(cap_in_tmp):
    """End to end: capture line -> parser record. No Gemini rate is in the
    tables, so the call must survive as Google + unpriced, not vanish."""
    from monitok import parser_mitm

    cap, logged, tmp_path = cap_in_tmp
    body = json.dumps({
        "candidates": [{"content": {"parts": [{"text": "ok"}]}}],
        "usageMetadata": {"promptTokenCount": 1000, "cachedContentTokenCount": 800,
                          "candidatesTokenCount": 20, "totalTokenCount": 1020},
        "modelVersion": "gemini-2.5-flash-001",
    })
    cap.response(_flow("/v1beta/models/gemini-2.5-flash:generateContent",
                       GEMINI_REQUEST, body))
    (rec,) = logged
    log = tmp_path / "capture.jsonl"
    log.write_text(json.dumps(rec) + "\n")
    records, _ = parser_mitm.parse(str(log))
    (row,) = records
    assert row["provider"] == "Google"          # PROVIDER_CANON miss -> .title()
    assert row["model"] == "gemini-2.5-flash"
    assert row["tokens_in"] == 200              # 1000 prompt - 800 cached
    assert row["tokens_cache_read"] == 800
    assert row["tokens_out"] == 20
    assert row["price_label"] == "unpriced"
    assert row["cost"] == 0.0
