"""Prompt-size tiers count the whole prompt: cache reads and cache writes included.

Anthropic's long-context threshold looks at the total input, cache reads and cache
writes included, and the tier's rates bill all three. ``pricing.prompt_size`` is that
sum, and every tier caller (cost, free-call test, rates table) passes it.
"""
import pytest

from monitok import aggregator, pricing


def test_prompt_size_is_input_plus_cache_read_plus_cache_write():
    assert pricing.prompt_size(1_000, 2_000, 3_000) == 6_000
    assert pricing.prompt_size(1_000) == 1_000


def test_cache_write_counts_toward_the_tier():
    # Haiku 5.5: 0.10 / 0.50 / 0.01 / 0.125 up to 100K prompt tokens, then
    # 0.50 / 2.50 / 0.05 / 0.625. 1K in + 1K out + 90K cache writes is a 91K
    # prompt (short tier); 110K cache writes make it 111K, so the long tier
    # bills the input, the output and the writes.
    short = pricing.cost_for("claude-haiku-5-5", "Anthropic", 1_000, 1_000,
                             tokens_cache_write=90_000)
    assert short == pytest.approx(0.01185)
    long = pricing.cost_for("claude-haiku-5-5", "Anthropic", 1_000, 1_000,
                            tokens_cache_write=110_000)
    assert long == pytest.approx(0.07175)


def test_tier_threshold_is_strictly_above_the_boundary():
    # 99 000 prompt tokens stay on the short tier; 100 001 take the long one.
    assert pricing.rate_for("claude-haiku-5-5", "Anthropic", None, 99_000)[:2] == (0.10, 0.50)
    assert pricing.rate_for("claude-haiku-5-5", "Anthropic", None, 100_000)[:2] == (0.10, 0.50)
    assert pricing.rate_for("claude-haiku-5-5", "Anthropic", None, 100_001)[:2] == (0.50, 2.50)


def test_rates_table_uses_the_same_prompt_size():
    # The rates table must report the rates the records were billed at, so a
    # 111K-prompt call shows the long tier too.
    record = {
        "ts": "2026-11-20T12:00:00Z", "model": "claude-haiku-5-5",
        "provider": "Anthropic", "app": "test", "status": 200,
        "tokens_in": 1_000, "tokens_out": 1_000, "tokens_cache_write": 110_000,
        "cost": 0.07175, "price_label": "estimated",
    }
    rows = aggregator._compute_rates([record], "day")["rows"]
    assert len(rows) == 1
    ts, provider, model, rate_in, rate_out, rate_read, rate_write, _weight = rows[0]
    assert (provider, model) == ("Anthropic", "AN-claude-haiku-5-5")
    assert (rate_in, rate_out, rate_read, rate_write) == (0.5, 2.5, 0.05, 0.625)
