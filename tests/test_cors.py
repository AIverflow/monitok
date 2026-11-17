"""Cross-origin rules: CORS only for the dashboard's own origin, guarded price writes."""
from __future__ import annotations

import http.client
import json
import threading
from datetime import datetime, timedelta, timezone

import pytest

from monitok import aggregator, pricing, server

Q = "/api/mitm-dashboard?period=day&offset=0"
ENTRY = {"provider": "DeepSeek", "model": "deepseek-chat", "in": 1.0, "out": 2.0, "cache_read": 0.5}
KEY = {"provider": "DeepSeek", "model": "deepseek-chat"}


@pytest.fixture
def live(tmp_path, monkeypatch):
    """Real server on a free port, own override file and log dir, response cache on."""
    ov = tmp_path / "ov.json"
    monkeypatch.setenv("MONITOK_PRICE_OVERRIDES_FILE", str(ov))
    pricing._ov_cache = None
    logs = tmp_path / "logs"
    logs.mkdir()
    now = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0) - timedelta(minutes=2)
    (logs / f"{now:%Y-%m-%d}.jsonl").write_text(json.dumps({
        "ts": now.isoformat(), "host": "h", "provider": "deepseek", "app": "t", "status": 200,
        "latency_s": 0.5, "model": "deepseek-chat", "request_msgs": 1, "prompt_preview": "x",
        "prompt_tokens": 1000, "completion_tokens": 0}) + "\n")
    monkeypatch.setattr(server, "LOG_DIR", str(logs))
    monkeypatch.setattr(server, "RESPONSE_CACHE_TTL", 10.0)
    server.clear_response_cache()
    aggregator._records.clear()
    aggregator._prev_cache.clear()
    server.DashboardHandler.cursors = {}
    server.DashboardHandler._ov_seen = {}
    httpd = server.create_server("127.0.0.1", 0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    class Ctx:
        port = httpd.server_address[1]
        override_file = ov

        def call(self, method, path, headers=None, body=None):
            c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
            c.request(method, path, body=body, headers=headers or {})
            r = c.getresponse()
            out = (r.status, dict(r.getheaders()), r.read())
            c.close()
            return out

        def write(self, method, body, **headers):
            h = {"Content-Type": "application/json", **headers}
            return self.call(method, "/api/price-overrides", h, json.dumps(body))

        def overrides(self):
            return json.loads(ov.read_text())["overrides"] if ov.exists() else []

    yield Ctx()
    httpd.shutdown()
    httpd.server_close()
    server.clear_response_cache()
    aggregator._records.clear()
    aggregator._prev_cache.clear()
    pricing._ov_cache = None


def _own(live):
    return [f"http://127.0.0.1:{live.port}", f"http://localhost:{live.port}", f"http://[::1]:{live.port}"]


def _foreign(live):
    return [f"http://127.0.0.1:{live.port + 1}", f"http://localhost:{live.port + 1}",
            f"http://evil.example:{live.port}", f"https://127.0.0.1:{live.port}",
            "null", "http://", f"http://127.0.0.1:{live.port}/x", f"http://u@127.0.0.1:{live.port}",
            f"http://127.0.0.1:{live.port}.evil.example", "garbage"]


def test_no_origin_is_never_refused_and_gets_no_cors_header(live):
    for path in (Q, "/api/prices?period=day", "/scope", "/v4/app.js"):
        status, headers, _ = live.call("GET", path)
        assert status == 200
        assert "Access-Control-Allow-Origin" not in headers
        assert headers["Vary"] == "Origin"


def test_own_origin_is_echoed_on_api_and_static(live):
    for origin in _own(live):
        for path in (Q, "/api/prices?period=day", "/scope", "/v4/app.js"):
            _, headers, _ = live.call("GET", path, {"Origin": origin})
            assert headers["Access-Control-Allow-Origin"] == origin


def test_foreign_origin_gets_no_cors_header(live):
    for origin in _foreign(live):
        for path in (Q, "/scope"):
            status, headers, _ = live.call("GET", path, {"Origin": origin})
            assert status == 200
            assert "Access-Control-Allow-Origin" not in headers, origin
            assert headers["Vary"] == "Origin"


def test_origin_matching_the_host_header_on_a_forwarded_port_is_own(live):
    # port forward: the page was reached as localhost:9000, so its Origin repeats that Host
    ok = {"Origin": "http://localhost:9000", "Host": "localhost:9000"}
    assert live.call("GET", Q, ok)[1]["Access-Control-Allow-Origin"] == "http://localhost:9000"
    # a rebinding name that resolves to 127.0.0.1 is not loopback by name
    bad = {"Origin": "http://evil.example:9000", "Host": "evil.example:9000"}
    assert "Access-Control-Allow-Origin" not in live.call("GET", Q, bad)[1]


def test_cached_and_304_replies_decide_cors_per_request(live):
    own, foreign = _own(live)[0], _foreign(live)[0]
    s, h, body = live.call("GET", Q, {"Origin": own})  # fills the cache
    assert s == 200 and h["Access-Control-Allow-Origin"] == own and server._response_cache
    etag = h["ETag"]
    # cache hit, foreign origin: same body, no header copied from the own-origin reply
    s, h2, body2 = live.call("GET", Q, {"Origin": foreign})
    assert s == 200 and body2 == body and "Access-Control-Allow-Origin" not in h2
    # cache hit, no Origin
    assert "Access-Control-Allow-Origin" not in live.call("GET", Q)[1]
    # 304 follows the same rule
    s, h3, b3 = live.call("GET", Q, {"Origin": own, "If-None-Match": etag})
    assert (s, b3) == (304, b"") and h3["Access-Control-Allow-Origin"] == own
    s, h4, _ = live.call("GET", Q, {"Origin": foreign, "If-None-Match": etag})
    assert s == 304 and "Access-Control-Allow-Origin" not in h4
    # and back to own: the foreign reply did not poison the cache
    assert live.call("GET", Q, {"Origin": own})[1]["Access-Control-Allow-Origin"] == own


def test_writes_without_origin_pass(live):
    st, _, out = live.write("POST", ENTRY)
    assert st == 200 and json.loads(out)["ok"] is True and len(live.overrides()) == 1
    st, _, _ = live.write("DELETE", KEY)
    assert st == 200 and live.overrides() == []


def test_writes_from_own_origin_pass(live):
    for origin in _own(live):
        assert live.write("POST", ENTRY, Origin=origin)[0] == 200
        assert live.write("DELETE", KEY, Origin=origin)[0] == 200


def test_writes_from_foreign_origin_are_refused_and_change_nothing(live):
    assert live.write("POST", ENTRY)[0] == 200  # a price a foreign page could try to wipe
    before = live.overrides()
    for origin in _foreign(live):
        # json and the CORS-safelisted types that skip the preflight
        for ctype in ("application/json", "text/plain", "application/x-www-form-urlencoded"):
            st, headers, _ = live.write("POST", dict(ENTRY, **{"in": 99.0}), Origin=origin, **{"Content-Type": ctype})
            assert st == 403, (origin, ctype)
            assert "Access-Control-Allow-Origin" not in headers
        assert live.write("DELETE", KEY, Origin=origin)[0] == 403
    assert live.overrides() == before


def test_writes_require_json_content_type(live):
    body = json.dumps(ENTRY)
    for headers in ({}, {"Content-Type": "text/plain"}, {"Content-Type": "application/x-www-form-urlencoded"},
                    {"Content-Type": "multipart/form-data; boundary=x"}):
        assert live.call("POST", "/api/price-overrides", headers, body)[0] == 415
        assert live.call("DELETE", "/api/price-overrides", headers, json.dumps(KEY))[0] == 415
    assert live.overrides() == []
    # media-type parameters are fine
    assert live.write("POST", ENTRY, **{"Content-Type": "application/json; charset=utf-8"})[0] == 200
    assert live.write("DELETE", KEY, **{"Content-Type": "Application/JSON"})[0] == 200


def test_preflight_gets_no_cors_approval(live):
    h = {"Origin": _foreign(live)[0], "Access-Control-Request-Method": "POST",
         "Access-Control-Request-Headers": "content-type"}
    st, headers, _ = live.call("OPTIONS", "/api/price-overrides", h)
    assert st >= 400 and "Access-Control-Allow-Origin" not in headers
