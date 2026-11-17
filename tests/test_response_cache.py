"""API response cache: 10 s reuse keyed by the full query string, cleared on override changes."""
import http.client
import json
import threading
from datetime import datetime, timedelta, timezone

import pytest

from monitok import aggregator, pricing, server


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def _line(ts: str, app: str = "t") -> str:
    return json.dumps({"ts": ts, "host": "h", "provider": "deepseek", "app": app, "status": 200,
                       "latency_s": 0.5, "model": "deepseek-chat", "request_msgs": 1, "prompt_preview": "x",
                       "prompt_tokens": 1_000_000, "completion_tokens": 0})


@pytest.fixture
def live(tmp_path, monkeypatch):
    monkeypatch.setenv("MONITOK_PRICE_OVERRIDES_FILE", str(tmp_path / "ov.json"))
    pricing._ov_cache = None
    logs = tmp_path / "logs"
    logs.mkdir()
    now = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0) - timedelta(minutes=2)
    log = logs / f"{now:%Y-%m-%d}.jsonl"
    log.write_text(_line(now.isoformat()) + "\n")
    monkeypatch.setattr(server, "LOG_DIR", str(logs))
    clock = Clock()
    monkeypatch.setattr(server, "_clock", clock)
    monkeypatch.setattr(server, "RESPONSE_CACHE_TTL", 10.0)
    server.clear_response_cache()
    aggregator._records.clear()
    aggregator._prev_cache.clear()
    server.DashboardHandler.cursors = {}
    server.DashboardHandler._ov_seen = {}
    computed = []
    real = server._compute_period
    monkeypatch.setattr(server, "_compute_period", lambda *a, **k: computed.append(1) or real(*a, **k))
    httpd = server.create_server("127.0.0.1", 0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    class Ctx:
        port = httpd.server_address[1]
        clock_ = clock
        calls = computed
        path = log
        t0 = now

        def get(self, path, headers=None):
            c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
            c.request("GET", path, headers=headers or {})
            r = c.getresponse()
            body = r.read()
            out = (r.status, dict(r.getheaders()), body)
            c.close()
            return out

        def send(self, method, path, body):
            c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
            c.request(method, path, body=json.dumps(body), headers={"Content-Type": "application/json"})
            r = c.getresponse()
            data = r.read()
            c.close()
            return r.status, json.loads(data)

        def add_record(self):
            with open(self.path, "a") as f:
                f.write(_line((self.t0 + timedelta(seconds=30)).isoformat()) + "\n")

    yield Ctx()
    httpd.shutdown()
    httpd.server_close()
    server.clear_response_cache()
    aggregator._records.clear()
    pricing._ov_cache = None


Q = "/api/mitm-dashboard?period=day&offset=0"


def _calls(body: bytes) -> int:
    return json.loads(body)["periods"]["day"]["totals"]["api_calls"]


def test_second_call_within_ttl_is_the_same_body_without_recompute(live):
    s1, h1, b1 = live.get(Q)
    live.add_record()  # newer data on disk: the cached answer ignores it
    live.clock_.t += 9.9
    s2, h2, b2 = live.get(Q)
    assert (s1, s2) == (200, 200) and b1 == b2 and h1["ETag"] == h2["ETag"]
    assert len(live.calls) == 1 and _calls(b2) == 1


def test_call_after_ttl_recomputes_and_sees_new_records(live):
    live.get(Q)
    live.add_record()
    live.clock_.t += 10.0
    _, _, body = live.get(Q)
    assert len(live.calls) == 2 and _calls(body) == 2


def test_key_is_the_full_query_string(live):
    live.get(Q)
    live.get("/api/mitm-dashboard?period=day&offset=0&series=1")
    live.get("/api/mitm-dashboard?period=week&offset=0")
    assert len(live.calls) == 3


def test_cached_answer_still_supports_304(live):
    _, h, _ = live.get(Q)
    status, _, body = live.get(Q, {"If-None-Match": h["ETag"]})
    assert status == 304 and body == b"" and len(live.calls) == 1
    status, _, _ = live.get(Q, {"If-None-Match": '"other"'})
    assert status == 200


def test_prices_endpoint_is_cached_too(live):
    s, _, b1 = live.get("/api/prices?period=day&offset=0")
    live.add_record()
    _, _, b2 = live.get("/api/prices?period=day&offset=0")
    assert s == 200 and b1 == b2


def test_errors_are_not_cached(live):
    assert live.get("/api/mitm-dashboard?period=day&offset=-1")[0] == 400
    assert not server._response_cache


def test_override_post_and_delete_clear_the_cache(live):
    entry = {"provider": "DeepSeek", "model": "deepseek-chat", "in": 1.0, "out": 1.0, "cache_read": 0.0}
    _, _, before = live.get(Q)
    st, out = live.send("POST", "/api/price-overrides", entry)
    assert st == 200 and out["repriced"] == 1 and not server._response_cache
    _, _, after = live.get(Q)
    assert len(live.calls) == 2 and json.loads(after)["periods"]["day"]["totals"]["cost"] == 1.0
    assert json.loads(before)["periods"]["day"]["totals"]["cost"] != 1.0
    live.get(Q)
    assert len(live.calls) == 2  # warm again
    st, out = live.send("DELETE", "/api/price-overrides", {"provider": "DeepSeek", "model": "deepseek-chat"})
    assert st == 200 and not server._response_cache
    live.get(Q)
    assert len(live.calls) == 3


def test_hand_edited_overrides_file_clears_the_cache(live, tmp_path):
    live.get(Q)
    (tmp_path / "ov.json").write_text(json.dumps({"overrides": [
        {"provider": "DeepSeek", "model": "deepseek-chat", "in": 2.0, "out": 2.0, "cache_read": 0.0}]}))
    _, _, body = live.get(Q)
    assert len(live.calls) == 2 and json.loads(body)["periods"]["day"]["totals"]["cost"] == 2.0


def test_cache_is_bounded(live, monkeypatch):
    for i in range(server.RESPONSE_CACHE_MAX + 8):
        server._cache_store(f"k{i}", b"{}", '"e"')
    assert len(server._response_cache) == server.RESPONSE_CACHE_MAX
    assert "k0" not in server._response_cache and f"k{server.RESPONSE_CACHE_MAX + 7}" in server._response_cache


def test_ttl_zero_disables_the_cache(live, monkeypatch):
    monkeypatch.setattr(server, "RESPONSE_CACHE_TTL", 0.0)
    live.get(Q)
    live.get(Q)
    assert len(live.calls) == 2
