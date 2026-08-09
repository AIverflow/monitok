"""Official OpenAI standard API rates used to estimate Codex traffic."""
import pytest

from monitok import pricing


@pytest.mark.parametrize("model, expected", [
    ("gpt-6.1-sol", (2.0, 10.0, 0.10, 2.50)),
    ("gpt-6-sol", (2.0, 10.0, 0.20, 2.50)),
    ("gpt-6-luna", (0.10, 0.50, 0.01, 0.125)),
    ("gpt-6-astra", (10.0, 50.0, 1.0, 12.50)),
    ("gpt-5.6-sol", (4.0, 20.0, 0.40, 5.0)),
    ("gpt-5.6-luna", (0.20, 1.20, 0.02, 0.25)),
    ("gpt-5.3-codex", (1.75, 14.0, 0.175, 1.75)),
    ("gpt-5.2-codex", (1.75, 14.0, 0.175, 1.75)),
    ("gpt-5.1-codex", (1.25, 10.0, 0.125, 1.25)),
    ("gpt-5.1-codex-mini", (0.25, 2.0, 0.025, 0.25)),
    ("gpt-5.1-codex-max", (1.25, 10.0, 0.125, 1.25)),
])
def test_official_standard_rates(model, expected):
    assert pricing.rate_for(model, "OpenAI", tokens_in=100_000) == expected


@pytest.mark.parametrize("model, short, long", [
    ("gpt-6.1-sol", (2.0, 10.0, 0.10, 2.50), (4.0, 15.0, 0.20, 5.0)),
    ("gpt-6-sol", (2.0, 10.0, 0.20, 2.50), (4.0, 15.0, 0.40, 5.0)),
    ("gpt-6-luna", (0.10, 0.50, 0.01, 0.125), (0.20, 0.75, 0.02, 0.25)),
    ("gpt-6-astra", (10.0, 50.0, 1.0, 12.50), (20.0, 75.0, 2.0, 25.0)),
    ("gpt-5.6-sol", (4.0, 20.0, 0.40, 5.0), (8.0, 30.0, 0.80, 10.0)),
    ("gpt-5.6-luna", (0.20, 1.20, 0.02, 0.25), (0.40, 1.80, 0.04, 0.50)),
])
def test_long_context_starts_above_272k(model, short, long):
    assert pricing.rate_for(model, "OpenAI", tokens_in=272_000) == short
    assert pricing.rate_for(model, "OpenAI", tokens_in=272_001) == long


def test_openai_cost_includes_cache_reads_and_writes():
    cost, known = pricing.cost_with_status(
        "gpt-6.1-sol", "OpenAI", tokens_in=100_000, tokens_out=1_000,
        tokens_cache_hit=100_000, tokens_cache_write=1_000,
    )
    assert known
    assert cost == pytest.approx((100_000 * 2 + 100_000 * 0.10 + 1_000 * 10 + 1_000 * 2.50) / 1_000_000)


def test_internal_codex_model_remains_unpriced():
    assert pricing.cost_with_status("codex-auto-review", "OpenAI", 1_000, 100) == (0.0, False)
