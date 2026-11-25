"""Subscription limits in the capture addon: what is written, and what is only counted.

Synthetic headers and events shaped like the provider's; the values are made up.
"""
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

ADDON_PATH = Path(__file__).parent.parent / "capture" / "monitok_capture.py"
RESET_5H = 1795645800
RESET_7D = 1795950000
CODEX_PATH = "/backend-api/codex/responses"

ANTHROPIC_HEADERS = {
    "anthropic-ratelimit-unified-5h-utilization": "0.22",
    "anthropic-ratelimit-unified-5h-reset": str(RESET_5H),
    "anthropic-ratelimit-unified-5h-status": "allowed",
    "anthropic-ratelimit-unified-7d-utilization": "0.57",
    "anthropic-ratelimit-unified-7d-reset": str(RESET_7D),
    "anthropic-ratelimit-unified-7d-status": "allowed",
}
ANTHROPIC_IGNORED = {
    "anthropic-ratelimit-unified-status": "allowed",
    "anthropic-ratelimit-unified-reset": str(RESET_5H),
    "anthropic-ratelimit-unified-representative-claim": "five_hour",
    "anthropic-ratelimit-unified-fallback-percentage": "0.5",
    "anthropic-ratelimit-unified-overage-status": "rejected",
    "anthropic-ratelimit-unified-overage-disabled-reason": "org_level_disabled",
}
ANTHROPIC_LIMITS = [
    {"window": "5h", "used_pct": 22.0, "resets_at": RESET_5H, "status": "allowed"},
    {"window": "7d", "used_pct": 57.0, "resets_at": RESET_7D, "status": "allowed"},
]
CODEX_HEADERS = {
    "x-codex-primary-used-percent": "27",
    "x-codex-primary-window-minutes": "300",
    "x-codex-primary-reset-at": str(RESET_5H),
    "x-codex-primary-reset-after-seconds": "12171",
    "x-codex-secondary-used-percent": "15",
    "x-codex-secondary-window-minutes": "10080",
    "x-codex-secondary-reset-at": str(RESET_7D),
    "x-codex-secondary-reset-after-seconds": "434683",
    "x-codex-primary-over-secondary-limit-percent": "0",
    "x-codex-active-limit": "premium",
}
CODEX_LIMITS = [
    {"window": "5h", "window_min": 300, "used_pct": 27.0, "resets_at": RESET_5H},
    {"window": "7d", "window_min": 10080, "used_pct": 15.0, "resets_at": RESET_7D},
]


@pytest.fixture
def addon(monkeypatch, tmp_path):
    """This tree's addon file, writing under the test's own folder."""
    monkeypatch.setenv("MONITOK_LOG_DIR", str(tmp_path))
    monkeypatch.setenv("MONITOK_OTLP_ENDPOINT", "")
    spec = importlib.util.spec_from_file_location("limits_capture", ADDON_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    yield module
    for cap in module.addons:
        if cap._fh:
            cap._fh.close()


@pytest.fixture
def cap(addon):
    capture = addon.addons[0]
    capture.logged = []
    capture._log = capture.logged.append
    return capture


def http_flow(host="api.anthropic.com", path="/v1/messages?beta=true", headers=None,
              status=200, body='{"model": "m", "messages": []}'):
    return SimpleNamespace(
        id="f", metadata={"app": "a"}, server_conn=None,
        request=SimpleNamespace(host=host, path=path, method="POST", headers={},
                                timestamp_start=1.0, get_text=lambda: body),
        response=SimpleNamespace(status_code=status, timestamp_end=2.0,
                                 headers=headers or {}, get_text=lambda: "{}"),
    )


def ws_flow(host="chatgpt.com"):
    return SimpleNamespace(
        metadata={"app": "codex"}, server_conn=None,
        request=SimpleNamespace(host=host, path=CODEX_PATH, method="GET",
                                headers={"Host": host}),
        websocket=SimpleNamespace(messages=[]),
    )


def send(cap, flow, event, at=10):
    flow.websocket.messages.append(SimpleNamespace(
        content=json.dumps(event).encode(), from_client=False, timestamp=at, is_text=True))
    cap.websocket_message(flow)


def created(rid):
    return {"type": "response.created", "response": {"id": rid, "model": "m"}}


def completed(rid):
    return {"type": "response.completed", "response": {"id": rid, "model": "m", "usage": {}}}


def limit_event(used=27, **extra):
    return {
        "type": "codex.rate_limits",
        "rate_limits": {
            "allowed": True, "limit_reached": False,
            "primary": {"used_percent": used, "window_minutes": 300,
                        "reset_after_seconds": 100, "reset_at": RESET_5H},
            "secondary": {"used_percent": 15, "window_minutes": 10080,
                          "reset_after_seconds": 200, "reset_at": RESET_7D},
        },
        "additional_rate_limits": None, **extra,
    }


def watch(cap, host):
    return cap._limits_watch[host]


# ── header parsing ───────────────────────────────────────────────

def test_anthropic_fraction_becomes_percent_with_reset(addon):
    assert addon._extract_limits("anthropic", ANTHROPIC_HEADERS) == ANTHROPIC_LIMITS


def test_codex_window_names_come_from_minutes(addon):
    assert addon._extract_limits("openai", CODEX_HEADERS) == CODEX_LIMITS
    other = {"x-codex-primary-used-percent": "3", "x-codex-primary-window-minutes": "60"}
    assert addon._extract_limits("openai", other) == [
        {"window": "60m", "window_min": 60, "used_pct": 3.0}]


def test_header_names_are_case_insensitive(addon):
    assert addon._extract_limits(
        "anthropic", {k.title(): v for k, v in ANTHROPIC_HEADERS.items()}) == ANTHROPIC_LIMITS
    assert addon._extract_limits(
        "openai", {k.upper(): v for k, v in CODEX_HEADERS.items()}) == CODEX_LIMITS


@pytest.mark.parametrize("value", ["", "abc", "nan", "inf", "-0.1", "42", "1e999", None, True])
def test_bad_utilization_writes_no_window(addon, value):
    headers = {"anthropic-ratelimit-unified-5h-utilization": value,
               "anthropic-ratelimit-unified-5h-reset": str(RESET_5H),
               "anthropic-ratelimit-unified-5h-status": "allowed"}
    assert addon._extract_limits("anthropic", headers) is None


def test_bad_reset_and_status_are_left_out(addon):
    headers = {"anthropic-ratelimit-unified-5h-utilization": "0.1",
               "anthropic-ratelimit-unified-5h-reset": "12",
               "anthropic-ratelimit-unified-5h-status": "not a status " * 20}
    assert addon._extract_limits("anthropic", headers) == [{"window": "5h", "used_pct": 10.0}]
    assert len(addon._unparsed_limit_headers("anthropic", headers)) == 2


@pytest.mark.parametrize("field,value", [
    ("used-percent", "1001"), ("used-percent", "x"), ("window-minutes", "0"),
    ("window-minutes", "-5"), ("window-minutes", "1.5"), ("window-minutes", None),
])
def test_bad_codex_window_is_dropped(addon, field, value):
    headers = dict(CODEX_HEADERS)
    if value is None:
        del headers[f"x-codex-primary-{field}"]
    else:
        headers[f"x-codex-primary-{field}"] = value
    assert addon._extract_limits("openai", headers) == CODEX_LIMITS[1:]
    assert "x-codex-primary-reset-at" in addon._unparsed_limit_headers("openai", headers)


@pytest.mark.parametrize("headers", [None, 3, "text", [], {}])
def test_extract_never_raises(addon, headers):
    assert addon._extract_limits("anthropic", headers) is None
    assert addon._unparsed_limit_headers("openai", headers) == []


def test_overage_headers_make_no_window(addon):
    headers = {**ANTHROPIC_IGNORED, "anthropic-ratelimit-unified-overage-utilization": "0.1"}
    assert addon._extract_limits("anthropic", headers) is None
    assert addon._unparsed_limit_headers("anthropic", headers) == [
        "anthropic-ratelimit-unified-overage-utilization"]


def test_known_ignored_headers_are_not_unparsed(addon):
    api_key = {f"anthropic-ratelimit-{n}-remaining": "5"
               for n in ("requests", "tokens", "input-tokens", "output-tokens")}
    api_key["anthropic-priority-input-tokens-reset"] = "x"
    assert addon._unparsed_limit_headers(
        "anthropic", {**ANTHROPIC_HEADERS, **ANTHROPIC_IGNORED, **api_key}) == []
    assert addon._unparsed_limit_headers("openai", CODEX_HEADERS) == []


def test_other_codex_family_is_unparsed_not_written(addon):
    headers = {"x-codex-other-primary-used-percent": "9"}
    assert addon._extract_limits("openai", headers) is None
    assert addon._unparsed_limit_headers("openai", headers) == list(headers)


# ── HTTP lines and limits_watch ──────────────────────────────────

def test_http_lines_carry_limits_and_count_as_seen(cap):
    cap.response(http_flow(headers={**ANTHROPIC_HEADERS, **ANTHROPIC_IGNORED}))
    cap.response(http_flow("chatgpt.com", CODEX_PATH, CODEX_HEADERS))
    assert [r["limits"] for r in cap.logged] == [ANTHROPIC_LIMITS, CODEX_LIMITS]
    for host in ("api.anthropic.com", "chatgpt.com"):
        assert watch(cap, host) == {"seen": 1, "missing": 0, "unparsed": {}}


def test_api_key_anthropic_line_has_no_limits_key(cap):
    cap.response(http_flow(headers={"anthropic-ratelimit-requests-limit": "50",
                                    "anthropic-ratelimit-requests-reset": "2026-11-25T00:00:00Z"}))
    (record,) = cap.logged
    assert "limits" not in record
    assert watch(cap, "api.anthropic.com") == {"seen": 0, "missing": 1, "unparsed": {}}


@pytest.mark.parametrize("host", ["api.deepseek.com", "openrouter.ai", "api.openai.com"])
def test_other_providers_get_no_key_and_no_watch(cap, host):
    cap.response(http_flow(host, "/v1/chat/completions"))
    cap.response(http_flow(host, "/v1/chat/completions", {"x-ratelimit-reset-requests": "1s"}))
    assert all("limits" not in r for r in cap.logged) and len(cap.logged) == 2
    assert cap._limits_watch == {}


@pytest.mark.parametrize("host,path,status", [
    ("api.anthropic.com", "/v1/messages/count_tokens", 200),
    ("api.anthropic.com", "/api/claude_cli/bootstrap?model=m", 200),
    ("api.anthropic.com", "/v1/messages", 429),
    ("chatgpt.com", "/backend-api/codex/alpha/search", 200),
])
def test_other_calls_are_not_counted_as_chat(cap, host, path, status):
    cap.response(http_flow(host, path, status=status))
    assert cap._limits_watch == {}


def test_unknown_and_out_of_range_headers_are_counted_by_name(cap):
    cap.response(http_flow(headers={
        "anthropic-ratelimit-unified-5h-usage": "secret-value",
        "Anthropic-Ratelimit-Unified-7d-Utilization": "42",
    }))
    assert "limits" not in cap.logged[0]
    assert watch(cap, "api.anthropic.com") == {"seen": 0, "missing": 1, "unparsed": {
        "anthropic-ratelimit-unified-5h-usage": 1,
        "anthropic-ratelimit-unified-7d-utilization": 1}}
    assert "secret-value" not in json.dumps(cap._limits_watch)


def test_unparsed_names_are_bounded(cap, addon, monkeypatch):
    monkeypatch.setattr(addon, "_LIMIT_WATCH_MAX_NAMES", 2)
    cap.response(http_flow(headers={f"x-ratelimit-{i}": "1" for i in range(5)}))
    assert watch(cap, "api.anthropic.com")["unparsed"] == {
        "x-ratelimit-0": 1, "x-ratelimit-1": 1, "other": 3}


# ── Codex WebSocket ──────────────────────────────────────────────

def test_ws_event_goes_to_the_next_response_only(cap):
    flow = ws_flow()
    cap.websocket_start(flow)
    send(cap, flow, limit_event())
    send(cap, flow, created("r1"))
    json.dumps(flow.metadata)
    send(cap, flow, completed("r1"))
    send(cap, flow, created("r2"))
    send(cap, flow, completed("r2"))
    first, second = cap.logged
    assert first["limits"] == CODEX_LIMITS
    assert "limits" not in second
    assert watch(cap, "chatgpt.com") == {"seen": 1, "missing": 1, "unparsed": {}}


def test_ws_normal_order_repeated_gives_each_response_its_own_event(cap):
    flow = ws_flow()
    cap.websocket_start(flow)
    for number in (1, 2, 3):
        send(cap, flow, limit_event(number))
        send(cap, flow, created(f"r{number}"))
        send(cap, flow, {"type": "response.output_text.delta", "delta": "x"})
        send(cap, flow, completed(f"r{number}"))
    assert [r["limits"][0]["used_pct"] for r in cap.logged] == [1.0, 2.0, 3.0]


@pytest.mark.parametrize("end", [
    "response.completed", "response.failed", "response.incomplete", "response.cancelled", "error",
])
def test_ws_late_event_is_dropped_when_the_response_ends(cap, end):
    flow = ws_flow()
    cap.websocket_start(flow)
    send(cap, flow, created("r1"))
    send(cap, flow, limit_event())  # after its own response.created
    send(cap, flow, {"type": end, "response": {"id": "r1", "model": "m"}})
    send(cap, flow, created("r2"))
    send(cap, flow, completed("r2"))
    assert all("limits" not in r for r in cap.logged)
    assert cap.logged[-1]["response_id"] == "r2"


@pytest.mark.parametrize("content,is_text", [
    (b"not json", True), (b"[]", True), (b"{}", False), (b" " * (4 * 1024 * 1024 + 1), True),
], ids=["not-json", "not-object", "binary", "too-big"])
def test_ws_unreadable_creation_and_end_do_not_pass_limits_on(cap, content, is_text):
    flow = ws_flow()
    cap.websocket_start(flow)
    send(cap, flow, limit_event())
    for _ in ("created", "completed"):
        flow.websocket.messages.append(SimpleNamespace(
            content=content, from_client=False, timestamp=10, is_text=is_text))
        cap.websocket_message(flow)
    send(cap, flow, created("r2"))
    send(cap, flow, completed("r2"))
    assert "limits" not in cap.logged[-1]


@pytest.mark.parametrize("between", [
    [completed("unseen")],
    [{"type": "response.failed", "response": {}}],
    [{"type": "error", "error": {}}],
    [{"type": "response.created", "response": {}}],
    [{"type": "codex.rate_limits", "rate_limits": "changed"}],
])
def test_ws_event_is_never_reused_after_a_lost_creation(cap, between):
    flow = ws_flow()
    cap.websocket_start(flow)
    send(cap, flow, limit_event())
    for event in between:
        send(cap, flow, event)
    send(cap, flow, created("r"))
    send(cap, flow, completed("r"))
    assert "limits" not in cap.logged[-1]


@pytest.mark.parametrize("key", ["metered_limit_name", "limit_name"])
def test_ws_event_for_another_limit_is_not_written(cap, key):
    flow = ws_flow()
    cap.websocket_start(flow)
    send(cap, flow, limit_event(**{key: "codex_other"}))
    send(cap, flow, created("r"))
    send(cap, flow, completed("r"))
    assert "limits" not in cap.logged[0]
    assert watch(cap, "chatgpt.com")["unparsed"] == {"codex.rate_limits": 1}


def test_ws_other_limit_keeps_the_waiting_codex_event(cap):
    flow = ws_flow()
    cap.websocket_start(flow)
    send(cap, flow, limit_event(limit_name="Codex"))
    send(cap, flow, limit_event(99, metered_limit_name="codex-other"))
    send(cap, flow, created("r"))
    send(cap, flow, completed("r"))
    assert cap.logged[0]["limits"] == CODEX_LIMITS


def test_ws_format_changes_are_counted_by_name_only(cap):
    flow = ws_flow()
    cap.websocket_start(flow)
    broken = limit_event("secret-value", additional_rate_limits=[{"x": "secret-value"}])
    send(cap, flow, broken)
    send(cap, flow, {"type": "codex.new_rate_limit_info", "v": "secret-value"})
    send(cap, flow, created("r"))
    send(cap, flow, completed("r"))
    assert cap.logged[0]["limits"] == CODEX_LIMITS[1:]
    assert watch(cap, "chatgpt.com")["unparsed"] == {
        "codex.rate_limits": 1, "additional_rate_limits": 1, "codex.new_rate_limit_info": 1}
    assert "secret-value" not in json.dumps(cap._limits_watch)


def test_an_unencodable_name_does_not_block_the_counter_file(cap, tmp_path):
    flow = ws_flow()
    cap.websocket_start(flow)
    send(cap, flow, {"type": "x.rate_limit.\ud800"})
    cap.done()
    (path,) = tmp_path.glob("skipped-*.json")
    unparsed = json.loads(path.read_text())["limits_watch"]["chatgpt.com"]["unparsed"]
    assert unparsed == {"x.rate_limit.\\ud800": 1}


def test_ws_reset_after_and_null_secondary(cap):
    event = limit_event()
    event["rate_limits"]["secondary"] = None
    del event["rate_limits"]["primary"]["reset_at"]
    flow = ws_flow()
    cap.websocket_start(flow)
    send(cap, flow, event)
    send(cap, flow, created("r"))
    send(cap, flow, completed("r"))
    assert cap.logged[0]["limits"] == [{"window": "5h", "window_min": 300, "used_pct": 27.0}]
    assert watch(cap, "chatgpt.com")["unparsed"] == {}


def test_ws_on_the_api_host_has_no_watch(cap):
    flow = ws_flow("api.openai.com")
    flow.request.path = "/v1/responses"
    cap.websocket_start(flow)
    send(cap, flow, created("r"))
    send(cap, flow, completed("r"))
    assert "limits" not in cap.logged[0]
    assert cap._limits_watch == {}


# ── skipped-<day>.json ───────────────────────────────────────────

def test_limits_watch_survives_a_reload(cap, addon, tmp_path):
    cap.response(http_flow(headers={"x-ratelimit-new": "1"}))
    cap.response(http_flow("api.anthropic.com", "/api/event_logging", body="{}"))
    cap.done()
    again = addon.LLMCapture()
    again._log = lambda record: None
    again.response(http_flow(headers=ANTHROPIC_HEADERS))
    again.done()
    (path,) = tmp_path.glob("skipped-*.json")
    data = json.loads(path.read_text())
    assert data["skipped"] == {"api.anthropic.com": 1}
    assert data["limits_watch"] == {"api.anthropic.com": {
        "seen": 1, "missing": 1, "unparsed": {"x-ratelimit-new": 1}}}


def test_a_watch_change_alone_is_saved(cap, tmp_path):
    cap.response(http_flow())
    cap.done()
    cap.response(http_flow())
    cap.done()
    (path,) = tmp_path.glob("skipped-*.json")
    assert json.loads(path.read_text())["limits_watch"]["api.anthropic.com"]["missing"] == 2


def test_new_day_starts_a_new_watch(cap, tmp_path):
    cap.response(http_flow())
    cap.done()
    cap._skipped_day = "2000-01-01"
    cap._skipped_dirty = True
    cap.response(http_flow())
    assert watch(cap, "api.anthropic.com")["missing"] == 2  # today's saved 1 + this one
    assert (tmp_path / "skipped-2000-01-01.json").exists()


def test_watch_failure_never_breaks_capture(cap, monkeypatch):
    monkeypatch.setattr(cap, "_roll_day", lambda: 1 / 0)
    cap.response(http_flow(headers={"x-ratelimit-new": "1"}))
    assert len(cap.logged) == 1
