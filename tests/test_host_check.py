"""Host header check: a request whose ``Host`` is not loopback is refused (DNS rebinding).

The server listens on 127.0.0.1, but a web page can point its own name at it and then
read ``/api/*`` same-origin, so the ``Host`` must name this dashboard (loopback name or
the bound host, any port). A request with no ``Host`` (HTTP/1.0, some tools) passes.
"""
from __future__ import annotations

import http.client
import json
import socket
import threading

import pytest

from monitok import aggregator, pricing, server

Q = "/api/mitm-dashboard?period=day&offset=0"
ENTRY = {"provider": "DeepSeek", "model": "deepseek-chat", "in": 1.0, "out": 2.0, "cache_read": 0.5}


@pytest.fixture
def live(tmp_path, monkeypatch):
    """Real server on a free loopback port, own override file and log dir."""
    ov = tmp_path / "ov.json"
    monkeypatch.setenv("MONITOK_PRICE_OVERRIDES_FILE", str(ov))
    pricing._ov_cache = None
    logs = tmp_path / "logs"
    logs.mkdir()
    monkeypatch.setattr(server, "LOG_DIR", str(logs))
    aggregator._records.clear()
    aggregator._prev_cache.clear()
    server.clear_response_cache()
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

        def raw(self, request: bytes) -> bytes:
            """Send a literal request (the client adds no ``Host``) and read the reply."""
            with socket.create_connection(("127.0.0.1", self.port), timeout=10) as s:
                s.sendall(request)
                chunks = []
                while True:
                    chunk = s.recv(65536)
                    if not chunk:
                        break
                    chunks.append(chunk)
            return b"".join(chunks)

        def overrides(self):
            return json.loads(ov.read_text())["overrides"] if ov.exists() else []

    yield Ctx()
    httpd.shutdown()
    httpd.server_close()
    aggregator._records.clear()
    aggregator._prev_cache.clear()
    server.clear_response_cache()
    pricing._ov_cache = None


def _status(reply: bytes) -> int:
    return int(reply.split(b" ", 2)[1])


def test_foreign_host_is_refused_on_every_route(live):
    for host in ("evil.example", f"evil.example:{live.port}", "rebind.example:9000",
                 "127.0.0.1.nip.io", "192.168.1.10"):
        for path in ("/", "/money", "/v4/app.js", Q, "/api/prices?period=day"):
            status, headers, body = live.call("GET", path, {"Host": host})
            assert status == 403, (host, path)
            assert json.loads(body)["error"] == "foreign Host header refused"
            assert "Access-Control-Allow-Origin" not in headers
    # the rebinding page's own writes are refused too, and change nothing
    for method in ("POST", "DELETE"):
        status, _, _ = live.call(
            method,
            "/api/price-overrides",
            {"Host": "evil.example:8080", "Origin": "http://evil.example:8080",
             "Content-Type": "application/json"},
            json.dumps(dict(ENTRY, **{"in": 99.0})),
        )
        assert status == 403, method
    assert live.overrides() == []


def test_loopback_hosts_are_served(live):
    for host in ("localhost", f"localhost:{live.port}", "localhost:9000", "127.0.0.1",
                 f"127.0.0.1:{live.port}", "127.0.0.1:9000", "[::1]", f"[::1]:{live.port}",
                 "::1", f"LOCALHOST:{live.port}"):
        for path in ("/", Q):
            status, _, _ = live.call("GET", path, {"Host": host})
            assert status == 200, (host, path)
    # a port forward (ssh -L 9000:localhost:<port>) reads and writes as usual
    assert live.call("POST", "/api/price-overrides",
                     {"Host": "localhost:9000", "Content-Type": "application/json"},
                     json.dumps(ENTRY))[0] == 200
    assert len(live.overrides()) == 1
    assert live.call("DELETE", "/api/price-overrides",
                     {"Host": "127.0.0.1:9000", "Content-Type": "application/json"},
                     json.dumps(ENTRY))[0] == 200
    assert live.overrides() == []


def test_request_without_host_is_served(live):
    html = live.raw(b"GET / HTTP/1.0\r\n\r\n")
    assert _status(html) == 200
    assert b"text/html" in html
    api = live.raw(b"GET " + Q.encode() + b" HTTP/1.0\r\n\r\n")
    assert _status(api) == 200
    assert b"application/json" in api
