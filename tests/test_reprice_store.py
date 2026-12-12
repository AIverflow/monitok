"""Stored costs rewritten in SQLite: override changes and prices that arrive after indexing."""
from __future__ import annotations

import json

import pytest

from monitok import autopricing, db, pricing, store

TS_OLD, TS_NEW = "2026-10-01T10:00:00", "2026-10-10T10:00:00"


@pytest.fixture
def env(tmp_path, monkeypatch):
    db.close()
    monkeypatch.setattr(db, "DB_FILE", str(tmp_path / "t.db"))
    monkeypatch.setenv("MONITOK_PRICE_OVERRIDES_FILE", str(tmp_path / "ov.json"))
    monkeypatch.setattr(autopricing, "CACHE_FILE", str(tmp_path / "no-cache.json"))
    monkeypatch.setattr(autopricing, "ENABLED", True)
    monkeypatch.setattr(autopricing, "_lookup", None)
    monkeypatch.setattr(autopricing, "_cache_memo", None)
    pricing._ov_cache = None
    logs = tmp_path / "logs"
    logs.mkdir()
    yield logs
    pricing._ov_cache = None
    db.close()


def _line(ts, **kw):
    d = {"ts": ts, "app": "t", "model": "deepseek-chat", "provider": "deepseek", "status": 200,
         "prompt_tokens": 1_000_000, "completion_tokens": 0, "latency_s": 0.1}
    d.update(kw)
    return json.dumps(d)


def _ingest(logs, lines):
    (logs / "2026-10-10.jsonl").write_text("\n".join(lines) + "\n")
    store.ingest(str(logs))


def _apply():
    with pricing.overrides_snapshot():
        return store.apply_overrides(pricing.load_overrides())


def _rows():
    return [(r["ts"], r["provider"], r["cost"], r["price_label"]) for r in store.records_since(0)]


def _entry(**kw):
    return dict({"provider": "DeepSeek", "model": "deepseek-chat", "in": 1.0, "out": 2.0, "cache_read": 0.5}, **kw)


def test_override_set_and_removed_rewrites_cost_actual_untouched(env):
    _ingest(env, [_line(TS_NEW), _line(TS_NEW),
                  _line(TS_NEW, provider="openrouter", model="deepseek-chat", reported_cost_usd=0.42,
                        reported_cost_source="openrouter.usage.cost")])
    assert _apply() == (False, 0)  # no override yet
    base = _rows()
    pricing.set_override(_entry())
    gen = store.generation()
    assert _apply() == (True, 2)
    assert store.generation() > gen
    rows = _rows()
    assert [r[2] for r in rows[:2]] == [1.0, 1.0] and rows[2] == base[2] == (TS_NEW, "OpenRouter", 0.42, "actual")
    assert _apply() == (False, 0)  # already applied
    pricing.delete_override("DeepSeek", "deepseek-chat")
    assert _apply() == (True, 2)
    assert _rows() == base


def test_override_effective_from_only_later_requests(env):
    _ingest(env, [_line(TS_OLD), _line(TS_NEW)])
    base = _rows()
    pricing.set_override(_entry(effective_from="2026-10-05"))
    assert _apply() == (True, 1)
    old, new = _rows()
    assert old == base[0] and new[2] == 1.0


def test_unknown_model_gets_priced_when_price_arrives(env, monkeypatch):
    _ingest(env, [_line(TS_OLD, provider="openrouter", model="acme/zz-new"),
                  _line(TS_NEW, provider="openrouter", model="acme/zz-new")])
    assert [r[3] for r in _rows()] == ["unpriced", "unpriced"]
    assert store.reprice_unpriced() == 0  # still no price: nothing written
    monkeypatch.setitem(autopricing.PRICING, "acme/zz-new", (2.0, 4.0))
    monkeypatch.setattr(autopricing, "_lookup", None)
    gen = store.generation()
    assert store.reprice_unpriced() == 2
    assert store.generation() > gen
    assert [(r[2], r[3]) for r in _rows()] == [(2.0, "estimated"), (2.0, "estimated")]
    assert store.reprice_unpriced() == 0
