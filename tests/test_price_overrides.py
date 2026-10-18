"""Manual price overrides (priority, dates, free, delete, re-pricing, API)."""
from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

import pytest

from monitok import aggregator, pricing, server
from monitok.parser_mitm import parse

TS_OLD, TS_NEW = "2026-10-01T10:00:00", "2026-10-10T10:00:00"


@pytest.fixture
def ov(tmp_path, monkeypatch):
    monkeypatch.setenv("MONITOK_PRICE_OVERRIDES_FILE", str(tmp_path / "ov.json"))
    pricing._ov_cache = None
    yield tmp_path / "ov.json"
    pricing._ov_cache = None


def _entry(**kw):
    return dict({"provider": "DeepSeek", "model": "deepseek-chat", "in": 1.0, "out": 2.0, "cache_read": 0.5}, **kw)


def test_priority_over_static_and_source(ov):
    base = pricing.cost_with_status("deepseek-chat", "DeepSeek", 1_000_000, 1_000_000, ts=TS_NEW)[0]
    pricing.set_override(_entry())
    cost, priced = pricing.cost_with_status("deepseek-chat", "deepseek", 1_000_000, 1_000_000, ts=TS_NEW)
    assert (cost, priced) == (3.0, True) and cost != base  # provider case-insensitive
    assert pricing.price_source_for("deepseek-chat", "DeepSeek", TS_NEW) == "manual"
    assert pricing.rate_for("deepseek-chat", "DeepSeek", TS_NEW)[:3] == (1.0, 2.0, 0.5)


def test_unknown_model_becomes_priced(ov):
    assert pricing.cost_with_status("mystery", "Acme", 1_000_000, 0)[1] is False
    pricing.set_override(_entry(provider="Acme", model="mystery"))
    assert pricing.cost_with_status("mystery", "Acme", 1_000_000, 0) == (1.0, True)


def test_effective_from_applies_on_and_after_utc_date(ov):
    pricing.set_override(_entry(effective_from="2026-10-05"))
    old = pricing.cost_for("deepseek-chat", "DeepSeek", 1_000_000, 0, ts=TS_OLD)
    assert old != 1.0 and pricing.price_source_for("deepseek-chat", "DeepSeek", TS_OLD) != "manual"
    assert pricing.cost_for("deepseek-chat", "DeepSeek", 1_000_000, 0, ts="2026-10-05T00:00:00") == 1.0
    assert pricing.cost_for("deepseek-chat", "DeepSeek", 1_000_000, 0, ts=TS_NEW) == 1.0


def test_free_is_all_zero(ov):
    pricing.set_override(_entry(**{"in": 0, "out": 0, "cache_read": 0}))
    assert pricing.cost_with_status("deepseek-chat", "DeepSeek", 5_000_000, 5_000_000, 1000, ts=TS_NEW) == (0.0, True)


def test_free_override_changes_classification_and_reset_restores_it(ov):
    record = {"model": "deepseek-chat", "provider": "DeepSeek", "ts": TS_NEW,
              "tokens_in": 1000, "tokens_out": 100, "price_label": "estimated", "cost": 0.0}
    pricing.set_override(_entry(**{"in": 0, "out": 0, "cache_read": 0}))
    assert aggregator._is_free_call(record) is True
    assert pricing.delete_override("DeepSeek", "deepseek-chat") is True
    assert aggregator._is_free_call(record) is False


def test_cache_write_rule(ov):
    pricing.set_override(_entry(provider="Anthropic", model="claude-x"))
    assert pricing.manual_rate("claude-x", "Anthropic")[3] == 1.25
    pricing.set_override(_entry())
    assert pricing.manual_rate("deepseek-chat", "DeepSeek")[3] == 1.0


def test_delete_restores_and_missing_is_false(ov):
    pricing.set_override(_entry())
    assert pricing.delete_override("DeepSeek", "deepseek-chat") is True
    assert pricing.price_source_for("deepseek-chat", "DeepSeek", TS_NEW) == "fixed"
    assert pricing.delete_override("DeepSeek", "deepseek-chat") is False


@pytest.mark.parametrize("bad", [
    {"in": -1}, {"in": float("nan")}, {"out": float("inf")}, {"cache_read": "1"}, {"in": True},
    {"effective_from": "2026-13-01"}, {"effective_from": "10/10/2026"}, {"model": " "}, {"provider": 3},
])
def test_validation_rejects(ov, bad):
    with pytest.raises(ValueError):
        pricing.set_override(_entry(**bad))
    assert not ov.exists()


def test_atomic_file_and_hand_edit_reload(ov):
    pricing.set_override(_entry())
    assert json.loads(ov.read_text())["overrides"][0]["in"] == 1.0
    assert not list(ov.parent.glob("*.tmp"))
    ov.write_text(json.dumps({"overrides": [_entry(**{"in": 9.0}), {"junk": 1}]}))
    assert pricing.manual_rate("deepseek-chat", "DeepSeek")[0] == 9.0  # mtime/size change reloads


def _line(ts, **kw):
    d = {"ts": ts, "app": "t", "model": "deepseek-chat", "provider": "deepseek", "status": 200,
         "prompt_tokens": 1_000_000, "completion_tokens": 0, "latency_s": 0.1}
    d.update(kw)
    return json.dumps(d)


def test_actual_openrouter_charge_survives_override(ov, tmp_path):
    pricing.set_override(_entry(provider="OpenRouter", model="acme/x"))
    f = tmp_path / "a.jsonl"
    f.write_text(_line(TS_NEW, provider="openrouter", model="acme/x", reported_cost_usd=0.42,
                       reported_cost_source="openrouter.usage.cost") + "\n"
                 + _line(TS_NEW, provider="openrouter", model="acme/x") + "\n")
    actual, est = parse(str(f))[0]
    assert (actual["cost"], actual["price_label"]) == (0.42, "actual")
    assert (est["cost"], est["price_label"]) == (1.0, "estimated")


@pytest.fixture
def live(tmp_path, ov, monkeypatch):
    logs = tmp_path / "logs"
    logs.mkdir()
    # Dated relative to now: a fixed date drifts out of the current month window, and an
    # empty window returns early before the previous_period memo is filled.
    now = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0) - timedelta(minutes=1)
    (logs / f"{now:%Y-%m-%d}.jsonl").write_text(
        "\n".join(_line((now + timedelta(seconds=i)).isoformat()) for i in range(3)) + "\n")
    monkeypatch.setattr(server, "LOG_DIR", str(logs))
    aggregator._records.clear()
    aggregator._prev_cache.clear()
    server.DashboardHandler.cursors = {}
    server.DashboardHandler._ov_seen = {}  # class-level snapshot leaks between tests of one worker
    httpd = server.create_server("127.0.0.1", 0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()
    httpd.server_close()
    aggregator._records.clear()


def _req(url, method="GET", body=None):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(url, data=data, method=method, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(r) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def _total(url):
    return sum(r["cost"] for r in aggregator._records)


def test_api_roundtrip_reprices_memory_and_caches(live, ov):
    base = _total(live)
    # prime the previous_period memo, then change a rate: caches must be dropped
    _req(live + "/api/mitm-dashboard?period=month&offset=0")
    assert aggregator._prev_cache
    st, out = _req(live + "/api/price-overrides", "POST", _entry())
    assert st == 200 and out["repriced"] == 3 and not aggregator._prev_cache
    assert _total(live) == pytest.approx(3.0) and _total(live) != base
    st, prices = _req(live + "/api/prices?period=month&offset=0")
    row = prices["prices"][0]
    assert (row["source"], row["calls"], row["rate_in"]) == ("manual", 3, 1.0)
    assert row["override"] == {"in": 1.0, "out": 2.0, "cache_read": 0.5}
    st, out = _req(live + "/api/price-overrides", "DELETE", {"provider": "DeepSeek", "model": "deepseek-chat"})
    assert st == 200 and out["repriced"] == 3 and _total(live) == pytest.approx(base)


def test_api_hand_edit_is_picked_up_without_restart(live, ov):
    ov.write_text(json.dumps({"overrides": [_entry(**{"in": 0, "out": 0, "cache_read": 0})]}))
    _req(live + "/api/prices?period=month")
    assert _total(live) == 0.0


def test_api_validation_and_404(live, ov):
    assert _req(live + "/api/price-overrides", "POST", _entry(**{"in": -1}))[0] == 400
    assert _req(live + "/api/price-overrides", "POST", [1])[0] == 400
    assert _req(live + "/api/price-overrides", "DELETE", {"provider": "X", "model": "y"})[0] == 404
    assert _req(live + "/api/price-overrides", "DELETE", {"provider": 1})[0] == 400
    assert _req(live + "/api/prices?offset=-1")[0] == 400


def test_display_and_raw_provider_share_a_key(ov):
    pricing.set_override(_entry(provider="Z.ai", model="glm-5.1"))
    assert pricing.manual_rate("glm-5.1", "zai") is not None
    assert pricing.manual_rate("glm-5.1", "Z.ai") is not None
    assert pricing.delete_override("zai", "glm-5.1") is True


def test_parse_time_uses_override_saved_under_display_name(ov, tmp_path):
    pricing.set_override(_entry(provider="Z.ai", model="glm-5.1"))
    f = tmp_path / "z.jsonl"
    f.write_text(_line(TS_NEW, provider="zai", model="glm-5.1") + "\n")
    rec = parse(str(f))[0][0]
    assert (rec["cost"], rec["price_label"]) == (1.0, "estimated")


def test_huge_number_is_validation_error(ov, live):
    with pytest.raises(ValueError):
        pricing.set_override(_entry(**{"in": 10 ** 400}))
    body = '{"provider":"DeepSeek","model":"m","in":1%s,"out":1,"cache_read":1}' % ("0" * 400)
    r = urllib.request.Request(live + "/api/price-overrides", data=body.encode(), method="POST",
                               headers={"Content-Type": "application/json"})
    with pytest.raises(urllib.error.HTTPError) as ei:
        urllib.request.urlopen(r)
    assert ei.value.code == 400
