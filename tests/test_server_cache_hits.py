"""periods[p].cache_hits: only with ?cache_hits=1, nth ranked before the row cap, total exact."""
import http.client
import json
import threading
from datetime import datetime, timedelta, timezone

import pytest

from monitok import aggregator, server


def _rec(ts, model="claude-haiku-4-5", read=900, write=0, tin=10, status=200):
    return {"ts": ts.strftime("%Y-%m-%dT%H:%M:%S"), "app": "cc", "provider": "Anthropic", "model": model,
            "status": status, "tokens_in": tin, "tokens_cache_read": read, "tokens_cache_hit": 0,
            "tokens_cache_write": write, "request_msgs": 5}


@pytest.fixture
def get(monkeypatch):
    now = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)
    recs = [_rec(now - timedelta(minutes=50 - i)) for i in range(4)]  # 4 hits of model A
    recs.append(_rec(now - timedelta(minutes=45), read=0, write=1000))  # a break, not a hit
    recs.append(_rec(now - timedelta(minutes=44), status=500))  # an error, not a hit
    recs.append(_rec(now - timedelta(minutes=43), model="claude-sonnet-4-5", write=20))  # hit of model B
    monkeypatch.setattr(server, "_records_from", lambda start: recs)
    monkeypatch.setattr(server.DashboardHandler, "ingest", lambda *a: None)
    httpd = server.create_server("127.0.0.1", 0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    port = httpd.server_address[1]

    def _get(path):
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        c.request("GET", path)
        r = c.getresponse()
        body = json.loads(r.read())
        c.close()
        return r.status, body

    yield _get
    httpd.shutdown()
    httpd.server_close()


def test_no_param_no_key(get):
    status, body = get("/api/mitm-dashboard?period=day")
    assert status == 200
    assert "cache_hits" not in body["periods"]["day"]


def test_nth_and_exact_total_under_cap(get, monkeypatch):
    monkeypatch.setattr(aggregator, "CACHE_HIT_MAX_ROWS", 2)
    status, body = get("/api/mitm-dashboard?period=day&cache_hits=1")
    assert status == 200
    ch = body["periods"]["day"]["cache_hits"]
    assert ch["cols"] == ["ts", "app", "provider", "model", "share", "resent", "nth"]
    assert ch["total"] == 5
    rows = ch["rows"]
    assert len(rows) == 2
    # newest two rows: model A's 4th hit, model B's 1st hit (ranked over all hits, before the cap)
    assert [(r[3], r[6]) for r in rows] == [("claude-haiku-4-5", 4), ("claude-sonnet-4-5", 1)]
    assert rows[0][5] == 10 and rows[1][5] == 30
