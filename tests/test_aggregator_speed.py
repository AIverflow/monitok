"""Aggregation speed work: shared per-record facts, fast bucket labels, slim previous_daily, lean boot."""
import random
from datetime import datetime, timedelta, timezone

import pytest

from monitok import aggregator as ag
from monitok import presenter, server


def _records(now: datetime, n: int = 400, seed: int = 3) -> list[dict]:
    rng = random.Random(seed)
    out = []
    for _ in range(n):
        ts = now - timedelta(seconds=rng.uniform(0, 3 * 86400))
        out.append({
            "ts": ts.strftime("%Y-%m-%dT%H:%M:%S"), "app": rng.choice(["a", "b"]),
            "provider": rng.choice(["DeepSeek", "Anthropic", "OpenRouter"]), "model": rng.choice(["m1", "m2", "claude-x"]),
            "status": rng.choice([200, 200, 200, 429, 500, 404]), "latency_s": rng.choice([0.0, 0.4, 3.0, 20.0]),
            "tokens_in": rng.randint(0, 500), "tokens_out": rng.choice([0, 0, 50, 400, 1500]),
            "tokens_cache_read": rng.randint(0, 30), "tokens_cache_hit": rng.randint(0, 30),
            "tokens_cache_write": rng.randint(0, 9), "cost": rng.choice([0.0, 0.0001, 0.0123, 0.5]),
            "price_label": rng.choice(["actual", "estimated", "unpriced", None]),
        })
    return out


def test_facts_match_the_per_record_helpers():
    recs = _records(datetime(2026, 11, 17, 1, 6, 6))
    recs.append({"ts": "2026-11-17T00:00:00", "status": "oops", "provider": "X", "model": "y"})
    for f, r in zip(ag._facts(recs), recs):
        assert f[ag.F_REC] is r
        assert f[ag.F_ERR] is ag._is_error(r.get("status"))
        assert f[ag.F_RL] is ag._is_rate_limited(r.get("status"))
        assert f[ag.F_OUT] is ag._is_outage(r.get("status"))
        assert f[ag.F_CLS] == ag._status_class(r.get("status"))
        assert f[ag.F_FREE] is ag._is_free_call(r)
        assert ("actual", "estimated", "unpriced")[f[ag.F_CAT]] == ag._price_category(r)
        assert f[ag.F_NAME] == ag._prefixed_name(r.get("provider") or "unknown", r.get("model") or "unknown")


def test_totals_models_daily_agree_with_each_other():
    now = datetime(2026, 11, 17, 1, 6, 6)
    recs = _records(now)
    p = ag._compute_period(recs, "week", now)
    t = p["totals"]
    assert t["api_calls"] == len(recs) == sum(d["api_calls"] for d in p["daily"])
    assert t["api_calls"] == sum(m["api_calls"] for m in p["models"]) == sum(a["totals"]["api_calls"] for a in p["apps"].values())
    assert t["errors"] == sum(m["errors"] for m in p["models"]) == sum(d["errors"] for d in p["daily"])
    assert t["free_calls"] == sum(m["free_calls"] for m in p["models"]) == sum(v["free_calls"] for v in p["providers"].values())


@pytest.mark.parametrize("bucket", sorted(ag._BUCKET_SECONDS))
def test_fast_bucket_labels_equal_strftime_labels(bucket):
    fn = ag._bucket_fn(bucket)
    rng = random.Random(1)
    base = datetime(2026, 3, 1)
    for _ in range(300):
        dt = base + timedelta(seconds=rng.uniform(0, 400 * 86400), microseconds=rng.randint(0, 999999))
        assert fn(dt) == ag._bucket_timestamp(dt, bucket)


def test_unknown_bucket_still_raises_on_use_not_on_build():
    fn = ag._bucket_fn("nope")
    with pytest.raises(KeyError):
        fn(datetime(2026, 1, 1))


def test_parse_ts_fast_path_matches_general_path():
    assert ag._parse_ts("2026-10-02T10:20:30") == datetime(2026, 10, 2, 10, 20, 30)
    assert ag._parse_ts("2026-10-02T10:20:30Z") == datetime(2026, 10, 2, 10, 20, 30)
    assert ag._parse_ts("2026-10-02T10:20:30.5+00:00") == datetime(2026, 10, 2, 10, 20, 30, 500000)


def test_previous_daily_is_slim_with_the_same_values_as_the_full_timeline():
    now = datetime(2026, 11, 17, 1, 6, 6)
    recs = _records(now, n=600)
    full = ag._compute_daily(recs, "day", now, "1h")
    slim = ag._previous_daily_slim(recs, "day", now, "1h")
    assert full and len(slim) == len(full)
    assert [(d["ts"], d["cost"], d["api_calls"]) for d in slim] == [(d["ts"], d["cost"], d["api_calls"]) for d in full]
    assert [set(d) for d in ag._compute_period(recs, "day", now, "1h")["previous_daily"]] in ([], [{"ts", "cost", "api_calls"}] * len(slim))


def test_slim_previous_daily_survives_resampling():
    now = datetime(2026, 11, 17, 1, 6, 6)
    recs = _records(now, n=900)
    p = ag._compute_period(recs, "day", now, "1m")
    assert len(p["previous_daily"]) > 200  # forces the merge path
    merged = presenter.to_api_response({"periods": {"day": p}}, "day")["periods"]["day"]["previous_daily"]
    assert 0 < len(merged) <= 200
    assert [set(d) for d in merged] == [{"ts", "cost", "api_calls"}] * len(merged)
    assert round(sum(d["cost"] for d in merged), 4) == round(sum(d["cost"] for d in p["previous_daily"]), 4)
    assert sum(d["api_calls"] for d in merged) == sum(d["api_calls"] for d in p["previous_daily"])


def test_top_requests_order_matches_a_full_sort():
    recs = _records(datetime(2026, 11, 17, 1, 6, 6), n=300)
    got = ag._compute_top_requests(recs, limit=20)
    rows = [{"ts": r.get("ts"), "cost": round(float(r.get("cost") or 0.0), 6), "tokens_in": int(r.get("tokens_in") or 0)}
            for r in recs if float(r.get("cost") or 0.0) > 0]
    rows.sort(key=lambda e: (-e["cost"], e["ts"] or ""))
    assert [(g["ts"], g["cost"], g["tokens_in"]) for g in got] == [(e["ts"], e["cost"], e["tokens_in"]) for e in rows[:20]]


def test_create_server_does_not_aggregate_periods_at_boot(tmp_path, monkeypatch):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    (tmp_path / f"{now:%Y-%m-%d}.jsonl").write_text(
        '{"ts": "%s", "provider": "deepseek", "model": "deepseek-chat", "app": "t", "status": 200, '
        '"prompt_tokens": 5, "completion_tokens": 1}\n' % now.strftime("%Y-%m-%dT%H:%M:%S"))
    monkeypatch.setattr(server, "LOG_DIR", str(tmp_path))
    monkeypatch.setattr(ag, "_compute_period", lambda *a, **k: (_ for _ in ()).throw(AssertionError("computed at boot")))
    ag._records.clear()
    server.DashboardHandler.cursors = {}
    httpd = server.create_server("127.0.0.1", 0)
    httpd.server_close()
    assert len(ag._records) == 1 and server.DashboardHandler.total_records == 1
    assert len(ag.records_since(datetime(2000, 1, 1))) == 1
    ag._records.clear()
