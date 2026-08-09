"""Dated static price table - editing a rate never rewrites past costs."""
import pytest

from monitok import pricing

OLD = [2.00, 10.00, 0.20, 2.00]
NEW = [1.00, 5.00, 0.10, 1.00]
BEFORE = "2026-10-31T23:59:59+00:00"
AFTER = "2026-11-01T00:00:00+00:00"


@pytest.fixture
def two_rates(monkeypatch):
    monkeypatch.setitem(pricing.PRICING, "acme-test-model", NEW)
    monkeypatch.setitem(pricing.PRICING_HISTORY, "acme-test-model",
                        [("1970-01-01", OLD), ("2026-11-01", NEW)])


def test_cost_before_and_after_switch(two_rates):
    kw = dict(tokens_in=1_000_000, tokens_out=1_000_000)
    assert pricing.cost_for("acme-test-model", "acme", ts=BEFORE, **kw) == 12.0
    assert pricing.cost_for("acme-test-model", "acme", ts=AFTER, **kw) == 6.0


def test_no_ts_uses_latest(two_rates):
    assert pricing.price_for("acme-test-model") == tuple(NEW)


def test_before_first_entry_uses_earliest(monkeypatch):
    monkeypatch.setitem(pricing.PRICING, "acme-test-model", NEW)
    monkeypatch.setitem(pricing.PRICING_HISTORY, "acme-test-model",
                        [("2026-01-01", OLD), ("2026-11-01", NEW)])
    assert pricing.price_for("acme-test-model", ts="2025-06-01T00:00:00+00:00") == tuple(OLD)


def test_history_matches_current_table():
    for key, hist in pricing.PRICING_HISTORY.items():
        assert key in pricing.PRICING
        assert [d for d, _ in hist] == sorted(d for d, _ in hist)
        assert hist[-1][1] == pricing.PRICING[key]


def test_undated_entries_unchanged():
    assert pricing.price_for("gpt-4o", ts="2020-01-01T00:00:00+00:00") == pricing.price_for("gpt-4o")


@pytest.mark.parametrize("model", ["claude-opus-5-5", "claude-opus-5.5"])
def test_opus_55_resolves_to_standard_rates(model):
    """Opus 5.5 standard API price; must match before the Opus 5 (fast) row."""
    assert pricing.price_for(model, "anthropic") == (4.0, 20.0, 0.20, 5.0)
    assert pricing.price_for("claude-opus-5", "anthropic") == (8.0, 40.0, 0.80, 10.0)
