"""Stored costs rewritten in SQLite: override changes and price table changes after indexing."""
from __future__ import annotations

import json
import os

import pytest

from monitok import autopricing, db, pricing, store

TS_OLD, TS_NEW = "2026-10-01T10:00:00", "2026-10-10T10:00:00"


def _no_network() -> int:
    raise RuntimeError("no price fetch in tests")


@pytest.fixture
def env(tmp_path, monkeypatch):
    db.close()
    monkeypatch.setattr(db, "DB_FILE", str(tmp_path / "t.db"))
    monkeypatch.setenv("MONITOK_PRICE_OVERRIDES_FILE", str(tmp_path / "ov.json"))
    monkeypatch.setattr(autopricing, "CACHE_FILE", str(tmp_path / "no-cache.json"))
    monkeypatch.setattr(autopricing, "ENABLED", True)
    monkeypatch.setattr(autopricing, "_lookup", None)
    monkeypatch.setattr(autopricing, "_cache_memo", None)
    monkeypatch.setattr(autopricing, "refresh_pricing", _no_network)  # note_model on a new "/" model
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
    assert store.reprice_changed() == 0  # still no price: nothing written
    monkeypatch.setitem(autopricing.PRICING, "acme/zz-new", (2.0, 4.0))
    monkeypatch.setattr(autopricing, "_lookup", None)
    gen = store.generation()
    assert store.reprice_changed() == 2
    assert store.generation() > gen
    assert [(r[2], r[3]) for r in _rows()] == [(2.0, "estimated"), (2.0, "estimated")]
    assert store.reprice_changed() == 0


def _write_cache(path, rates: dict) -> None:
    """Price cache with one dated entry per model (``{model: input rate or (input, output)}``); mtime
    moved on each write."""
    models = {}
    for m, rate in rates.items():
        pin, pout = rate if isinstance(rate, tuple) else (rate, 0.0)
        models[m] = {"history": [["2026-01-01T00:00:00Z", {"input": pin, "output": pout, "cache_read": 0.0,
                                                            "source": autopricing.PRICING_SOURCE}]]}
    path.write_text(json.dumps({"models": models}))
    st = os.stat(path)
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000 * (1 + len(path.read_text()))))


@pytest.fixture
def cache(env, tmp_path, monkeypatch):
    path = tmp_path / "cache.json"
    monkeypatch.setattr(autopricing, "CACHE_FILE", str(path))
    return path


def test_cache_entry_change_reprices_only_that_model_actual_intact(env, cache):
    _write_cache(cache, {"acme/m1": 1.0, "acme/m2": 3.0})
    _ingest(env, [_line(TS_NEW, provider="openrouter", model="acme/m1"),
                  _line(TS_NEW, provider="openrouter", model="acme/m1", reported_cost_usd=0.42,
                        reported_cost_source="openrouter.usage.cost"),
                  _line(TS_NEW, provider="openrouter", model="acme/m2")])
    with pricing.overrides_snapshot():
        assert store.reprice_changed() == 0  # first check: pairs stored, costs already right
    base = _rows()
    assert [r[2] for r in base] == [1.0, 0.42, 3.0]
    _write_cache(cache, {"acme/m1": 2.0, "acme/m2": 3.0})
    gen = store.generation()
    with pricing.overrides_snapshot():
        assert store.reprice_changed() == 1
    assert store.generation() > gen
    rows = _rows()
    assert rows[0][2:] == (2.0, "estimated")
    assert rows[1] == base[1] and rows[2] == base[2]  # actual cost intact, other model untouched
    with pricing.overrides_snapshot():
        assert store.reprice_changed() == 0


def test_full_reprice_equals_a_fresh_index(env, cache):
    """After a price change, ``reprice_changed(full=True)`` leaves the same records as a rebuild: an
    ``actual`` charge and a legacy embedded one keep their cost, their parts are split at the new rates."""
    _write_cache(cache, {"acme/m1": 1.0})
    _ingest(env, [_line(TS_NEW, provider="openrouter", model="acme/m1", cached_tokens=1000),
                  _line(TS_NEW, provider="openrouter", model="acme/m1", total_cost_usd=0.5,
                        completion_tokens=1_000_000),
                  _line(TS_NEW, provider="openrouter", model="acme/zz-unknown"),
                  _line(TS_NEW, provider="openrouter", model="acme/m1", reported_cost_usd=0.42,
                        completion_tokens=1_000_000, reported_cost_source="openrouter.usage.cost")])
    assert store.records_since(0)[1]["cost_in"] == 0.5  # output rate 0: all on input
    _write_cache(cache, {"acme/m1": (4.0, 4.0), "acme/zz-unknown": 1.5})
    with pricing.overrides_snapshot():
        assert store.reprice_changed(full=True) == 2  # m1 estimated + the unknown one; embedded keeps 0.5
    repriced = store.records_since(0)
    assert [r["cost"] for r in repriced] == [3.996, 0.5, 1.5, 0.42]
    assert (repriced[1]["cost_in"], repriced[1]["cost_out"]) == (0.25, 0.25)  # split again at the new rates
    assert (repriced[3]["cost_in"], repriced[3]["cost_out"], repriced[3]["price_label"]) == (0.21, 0.21, "actual")
    store.reindex(str(env))
    assert store.records_since(0) == repriced


def test_embedded_cost_comes_back_when_its_override_is_deleted(env):
    """A legacy embedded charge (``total_cost_usd``) is kept in ``cost_embedded``: an override beats it,
    deleting the override gives it back, as a fresh parse would."""
    _ingest(env, [_line(TS_NEW, total_cost_usd=0.5), _line(TS_NEW)])
    base = _rows()
    assert [r[2:] for r in base] == [(0.5, "estimated"), (0.14, "estimated")]
    pricing.set_override(_entry())
    assert _apply() == (True, 2)
    assert [r[2] for r in _rows()] == [1.0, 1.0]
    pricing.delete_override("DeepSeek", "deepseek-chat")
    assert _apply() == (True, 2)
    assert _rows() == base
    with pricing.overrides_snapshot():
        assert store.reprice_changed(full=True) == 0
    assert _rows() == base


def test_reprice_waits_for_the_rebuild_of_an_older_parser_version(env, monkeypatch):
    _ingest(env, [_line(TS_NEW)])
    monkeypatch.setattr(store.parser_mitm, "PARSER_VERSION", 999)
    with pricing.overrides_snapshot():
        assert store.reprice_changed(full=True) == 0
