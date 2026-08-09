"""Free-model detection: catalog $0 entries are known prices; :free / -free names are $0."""
from datetime import datetime, timezone

import pytest

from monitok import autopricing as ap
from monitok import pricing

TS = "2026-10-04T10:00:00"
EPOCH = datetime(2000, 1, 1, tzinfo=timezone.utc)
ZERO = {"input": 0.0, "output": 0.0, "cache_read": 0.0}


@pytest.fixture
def cache(monkeypatch):
    lookup = {}
    monkeypatch.setattr(ap, "ENABLED", True)
    monkeypatch.setattr(ap, "_lookup", lookup)
    return lookup


def _cost(model, provider):
    return pricing.cost_with_status(model, provider, 1_000_000, 1_000_000, ts=TS)


def test_catalog_zero_entry_is_known_free(cache):
    cache["nous/acme/ling:free"] = ([EPOCH], [dict(ZERO)])
    cache["acme/listed-free"] = ([EPOCH], [dict(ZERO)])
    assert _cost("acme/ling:free", "nous") == (0.0, True)
    assert _cost("acme/listed-free", "openrouter") == (0.0, True)
    assert pricing.price_source_for("acme/ling:free", "nous", TS) == "autopriced"


def test_model_missing_from_catalog_stays_unpriced(cache):
    assert _cost("acme/not-listed", "openrouter") == (0.0, False)
    assert pricing.price_source_for("acme/not-listed", "openrouter", TS) == "unknown"


@pytest.mark.parametrize("model,provider", [
    ("acme/unlisted:free", "openrouter"),
    ("acme/unlisted:free", "nous"),
    ("space-bunny-free", "opencode"),
    ("mimo-v2.6-flash-free", "opencode"),
])
def test_free_names_are_priced_at_zero(cache, model, provider):
    assert _cost(model, provider) == (0.0, True)
    assert pricing.price_source_for(model, provider, TS) == "fixed"


def test_free_suffix_beats_paid_substring_match(cache):
    # "deepseek-v4-flash" is paid on opencode (0.22 in); the -free variant is not.
    assert _cost("deepseek-v4-flash-free", "opencode") == (0.0, True)
    assert _cost("deepseek-v4-flash", "opencode")[0] > 0
    assert pricing.rate_for("deepseek-v4-flash-free", "opencode", TS) == (0.0, 0.0, 0.0, 0.0)


@pytest.mark.parametrize("model", ["freedom-model", "free-lunch-9", "acme/free-ish-7b"])
def test_names_merely_containing_free_are_not_free(cache, model):
    assert _cost(model, "openrouter") == (0.0, False)


def test_paid_listed_model_keeps_its_rate(cache):
    cache["acme/paid"] = ([EPOCH], [{"input": 1.0, "output": 2.0, "cache_read": 0.0}])
    assert _cost("acme/paid", "openrouter") == (3.0, True)


def test_deepseek_direct_only_model_is_fixed():
    ts = "2026-11-18T12:00:00Z"
    assert pricing.price_source_for("deepseek-flash", "DeepSeek", ts) == "fixed"
    assert pricing.price_source_for("deepseek-nonexistent", "DeepSeek", ts) == "unknown"
