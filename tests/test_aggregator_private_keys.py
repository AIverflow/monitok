"""perf: cached parsed ts (_dt) must never leak into API JSON."""
import json
from datetime import datetime, timezone

from monitok import aggregator as ag


def test_private_dt_key_not_in_period_json():
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    rec = {"ts": now.isoformat() + "Z", "model": "m", "provider": "P", "app": "a",
           "tokens_in": 1, "tokens_out": 1, "cost": 0.5, "status": 200}
    out = ag._compute_period([rec], "day", now)
    assert "_dt" in rec  # cached on the record
    assert "_dt" not in json.dumps(out, default=str)


def test_etag_ignores_volatile_meta():
    from monitok import server

    sent = []

    class H(server.DashboardHandler):
        def __init__(self):
            self.headers = {}

        def _send(self, status, body, ct, extra_headers=None, cache_control=""):
            sent.append((status, extra_headers))

    h = H()
    h._send_json(200, {"a": 1, "meta": {"total_records": 1}})
    etag = sent[-1][1]["ETag"]
    h.headers = {"If-None-Match": etag}
    h._send_json(200, {"a": 1, "meta": {"total_records": 2}})
    assert sent[-1][0] == 304
    h._send_json(200, {"a": 2, "meta": {"total_records": 2}})
    assert sent[-1][0] == 200
