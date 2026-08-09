"""Tests for OpenCode (opencode.ai gateway) pricing.

OpenCode Go is a $10/mo subscription, but OpenCode publishes per-1M-token
reference rates used to meter usage (https://opencode.ai/docs/go). The
/models endpoints return no pricing, so these rates are seeded statically —
the same treatment as direct providers in pricing.py.

Records log as provider="opencode" (host opencode.ai), models are bare ids
("glm-5.3-flash", "deepseek-v4-flash").

Rules encoded here:
- opencode is a distinct *offering* from the same model direct or via
  OpenRouter/Nous: provider-qualified rates must never cross-contaminate
  (same load-bearing rule as nous/ vs bare in _resolve_price).
- DeepSeek via opencode has time-dependent tariffs (peak 01:00-04:00 and
  06:00-10:00 UTC Mon-Fri; all other hours off-peak).
"""


import pytest

from monitok import pricing


# ---------------------------------------------------------------- static table

def test_opencode_models_resolve_via_opencode_path():
    """Every Go model seen in capture logs must resolve a rate (never None).

    Via the opencode path — generic price_for() intentionally does NOT see
    gateway rates (offering isolation: bare-id lookup is ambiguous).
    """
    for m in ("glm-5.3-flash", "deepseek-v4-flash", "glm-5.2", "kimi-k2.7-code",
              "qwen3.8-flash", "minimax-m3"):
        assert pricing._resolve_price(m, "opencode", None, 0) is not None, m


def test_generic_price_for_does_not_leak_gateway_rates():
    """Bare-id static lookup stays separate from the opencode offering."""
    assert pricing.price_for("glm-5.3-flash") is None


def test_opencode_glm_53_flash_rates():
    """GLM-5.3-Flash via opencode: $0.15 in / $0.50 out / $0.03 cached-read."""
    assert pricing._resolve_price("glm-5.3-flash", "opencode", None, 0) == (0.15, 0.50, 0.03, 0.15)


def test_opencode_muse_spark_13_contributor_rates():
    """Muse Spark 1.3 Contributor via opencode: $0.10 in / $0.20 out / $0.002 cached-read.

    Source: https://opencode.ai/docs/go (2026-09-05 snapshot). Same rate as
    Muse Spark 1.2 Contributor on the gateway — the 1.2→1.3 bump did not change
    contributor pricing.
    """
    assert pricing._resolve_price("muse-spark-1.3-contributor", "opencode", None, 0) == (0.10, 0.20, 0.002, 0.10)
    assert pricing._resolve_price("muse-spark-1.2-contributor", "opencode", None, 0) == (0.10, 0.20, 0.002, 0.10)


def test_opencode_muse_spark_contributor_free_is_free():
    """:free suffix precedes the base contributor entry (FIRST match wins).

    -free on opencode is the user's opt-out of the paid contributor tier
    (opencode docs: "If you reach the usage limit, you can continue using the
    free models"). Same convention as the :free suffix on OpenRouter: $0.
    """
    assert pricing._resolve_price("muse-spark-1.3-contributor-free", "opencode", None, 0) == (0, 0, 0, 0)
    assert pricing._resolve_price("muse-spark-1.2-contributor-free", "opencode", None, 0) == (0, 0, 0, 0)
    # Substring match check: a record carrying "muse-spark-1.3-contributor-free"
    # must NOT bleed into the paid "muse-spark-1.3-contributor" rate.
    assert pricing.cost_for("muse-spark-1.3-contributor-free", "opencode",
                            1_000_000, 1_000_000, 0) == 0.0


def test_opencode_omen_alpha_rates():
    """Omen Alpha via opencode: $0.20 in / $0.66 out / $0.04 cached-read.

    Source: https://opencode.ai/docs/go (2026-09-05 snapshot). No saturation
    tier published.
    """
    assert pricing._resolve_price("omen-alpha", "opencode", None, 0) == (0.20, 0.66, 0.04, 0.20)


def test_deepseek_via_opencode_resolves_gateway_tariff_not_direct():
    """DeepSeek V4 Flash billed by opencode → gateway tariff (off-peak).

    The bare static entry ($0.14/$0.28, verified from the user's DeepSeek
    billing CSV) is the DIRECT offering; opencode is a distinct offering with
    its own rates ($0.22/$0.66/$0.007 off-peak). Same model, two access
    providers, two price histories — they must not cross-contaminate.
    """
    assert pricing.price_for("deepseek-v4-flash") == (0.14, 0.28, 0.0028, 0.14)  # direct, billing-verified
    assert pricing._resolve_price("deepseek-v4-flash", "opencode", None, 0) == (0.22, 0.66, 0.007, 0.22)


def test_static_override_glm_53_flash_saturation_tier():
    """>= 380k prompt tokens: in $0.375 / out $1.25 / cached $0.075 (2.5x)."""
    price = pricing._resolve_price("glm-5.3-flash", "opencode", None, 400_000)
    assert price == (0.375, 1.25, 0.075, 0.375)


def test_static_override_glm_53_flash_below_threshold():
    price = pricing._resolve_price("glm-5.3-flash", "opencode", None, 100_000)
    assert price == (0.15, 0.50, 0.03, 0.15)


# ---------------------------------------------------------------- cost math

def test_cost_for_glm_53_flash():
    """300k in, 200k cached, 1M out: 0.15·0.1 + 0.03·0.2 + 0.50 = 0.521.

    Cache-hit tokens are a subset of input: billed at the cache_read rate
    INSTEAD of the input rate, never on top. Below the 380k saturation tier
    (see test_static_override_glm_53_flash_saturation_tier for ≥380k).
    """
    assert pricing.cost_for("glm-5.3-flash", "opencode", 100_000, 1_000_000, 200_000) == pytest.approx(0.521)


def test_cost_for_uses_offpeak_outside_peak_hours():
    """A 12:00 UTC request (Tue 2026-09-01) is off-peak → $0.22/$0.66/$0.007.

    1M in (all cached at $0.007) + 1M out at $0.66 = 0.667.
    """
    # 2026-09-01 is a Tuesday, 12:00 UTC — well outside peak windows.
    assert pricing.cost_for("deepseek-v4-flash", "opencode", 0, 1_000_000, 1_000_000,
                            ts="2026-09-01T12:00:00") == pytest.approx(0.667)


def test_cost_for_uses_peak_rates_in_peak_hours():
    """A 07:00 UTC request (Tue 2026-09-01) is peak → $0.44/$1.32/$0.014.

    0.014 + 1.32 = 1.334.
    """
    assert pricing.cost_for("deepseek-v4-flash", "opencode", 0, 1_000_000, 1_000_000,
                            ts="2026-09-01T07:00:00") == pytest.approx(1.334)


def test_cost_for_deepseek_peak_weekend_is_offpeak():
    """2026-09-05 is a Saturday — peak window but weekend → off-peak rates."""
    assert pricing.cost_for("deepseek-v4-flash", "opencode", 0, 1_000_000, 1_000_000,
                            ts="2026-09-05T07:00:00") == pytest.approx(0.667)


def test_peak_logic_applies_to_opencode_provider_only():
    """DeepSeek via OpenRouter has no opencode tariff: static rates apply."""
    # Bare "deepseek-v4-flash" static = the DIRECT rate ($0.14/$0.28/$0.0028);
    # a peak-hour record must NOT be peak-doubled for non-opencode providers.
    # 0.0028 + 0.28 = 0.2828.
    assert pricing.cost_for("deepseek-v4-flash", "openrouter", 0, 1_000_000, 1_000_000,
                            ts="2026-07-01T07:00:00") == pytest.approx(0.2828)


def test_non_opencode_peak_ts_not_doubled_when_ts_absent():
    """Bare cost_for without ts → static rates, never peak-doubled."""
    assert pricing.cost_for("deepseek-v4-flash", "openrouter", 0, 1_000_000, 1_000_000) == pytest.approx(0.2828)


# ---------------------------------------------------------------- autopricing keys

def test_autopricing_uses_opencode_qualified_key(monkeypatch):
    """_resolve_price consults 'opencode/<model>' keys, isolated from nous/ and bare ids."""
    from monitok import autopricing

    monkeypatch.setattr(autopricing, "ENABLED", True)  # conftest disables suite-wide
    monkeypatch.setattr(autopricing, "_lookup", {
        "opencode/glm-5.3-flash": (
            [autopricing._parse_dt("2026-08-01T00:00:00Z")],
            [{"input": 9.99, "output": 9.99, "cache_read": 9.99}],
        ),
    })
    price = pricing._resolve_price("glm-5.3-flash", "opencode", "2026-08-15T00:00:00", 0)
    assert price == (9.99, 9.99, 9.99, 9.99)


def test_nous_key_not_visible_to_opencode(monkeypatch):
    """A nous/<model> cache entry must never serve opencode-billed records."""
    from monitok import autopricing

    monkeypatch.setattr(autopricing, "_lookup", {
        "nous/glm-5.3-flash": (
            [autopricing._parse_dt("2026-08-01T00:00 offerings")],
            [{"input": 9.99, "output": 9.99, "frobnicate": True}],
        ),
    })
    # bare static table has no "glm-5.5-flash": _resolve_price returns None → cost 0.
    price = pricing._resolve_price("glm-5.5-flash", "opencode", "2026-08-15T00:00:00", 0)
    assert price is None


@pytest.mark.parametrize("model", [
    "deepseek-v4-flash", "deepseek-v4-pro", "deepseek-v4-flash-vision-exp",
])
@pytest.mark.parametrize("hour,expected", [
    (0, 1), (1, 2), (3, 2), (4, 1), (5, 1),
    (6, 2), (9, 2), (10, 1), (23, 1),
])
def test_cached_opencode_deepseek_rates_follow_peak_boundaries(monkeypatch, model, hour, expected):
    """Dated direct-tagged OpenCode rows use the same UTC peak multiplier as seeds."""
    from monitok import autopricing

    monkeypatch.setattr(autopricing, "ENABLED", True)
    monkeypatch.setattr(autopricing, "_lookup", {
        f"opencode/{model}": (
            [autopricing._parse_dt("2026-08-01T00:00:00Z")],
            [{"input": 0.22, "output": 0.66, "cache_read": 0.007,
              "cache_write": 0.22, "source": "direct"}],
        ),
    })
    ts = f"2026-09-01T{hour:02d}:00:00Z"  # Tuesday
    rate = pricing._resolve_price(model, "opencode", ts, 0)
    assert rate == tuple(value * expected for value in (0.22, 0.66, 0.007, 0.22))


@pytest.mark.parametrize("model", [
    "deepseek-v4-flash", "deepseek-v4-pro", "deepseek-v4-flash-vision-exp",
])
@pytest.mark.parametrize("day", ["2026-09-05", "2026-09-06"])
def test_cached_opencode_deepseek_weekend_is_offpeak(monkeypatch, model, day):
    from monitok import autopricing

    monkeypatch.setattr(autopricing, "ENABLED", True)
    monkeypatch.setattr(autopricing, "_lookup", {
        f"opencode/{model}": (
            [autopricing._parse_dt("2026-08-01T00:00:00Z")],
            [{"input": 0.22, "output": 0.66, "cache_read": 0.007,
              "cache_write": 0.22, "source": "direct"}],
        ),
    })
    assert pricing._resolve_price(model, "opencode", f"{day}T07:00:00Z", 0) == (
        0.22, 0.66, 0.007, 0.22
    )


def test_cached_opencode_non_deepseek_rate_is_not_peak_doubled(monkeypatch):
    from monitok import autopricing

    monkeypatch.setattr(autopricing, "ENABLED", True)
    monkeypatch.setattr(autopricing, "_lookup", {
        "opencode/glm-5.3-flash": (
            [autopricing._parse_dt("2026-08-01T00:00:00Z")],
            [{"input": 9.99, "output": 8.88, "cache_read": 7.77,
              "cache_write": 6.66, "source": "direct"}],
        ),
    })
    assert pricing._resolve_price("glm-5.3-flash", "opencode", "2026-09-01T07:00:00Z", 0) == (
        9.99, 8.88, 7.77, 6.66
    )


@pytest.mark.parametrize("provider,key", [
    ("openrouter", "deepseek-v4-flash"), ("nous", "nous/deepseek-v4-flash"),
])
def test_other_provider_cached_deepseek_rates_are_not_peak_doubled(monkeypatch, provider, key):
    from monitok import autopricing

    monkeypatch.setattr(autopricing, "ENABLED", True)
    monkeypatch.setattr(autopricing, "_lookup", {
        key: (
            [autopricing._parse_dt("2026-08-01T00:00:00Z")],
            [{"input": 0.22, "output": 0.66, "cache_read": 0.007,
              "cache_write": 0.22, "source": "direct"}],
        ),
    })
    assert pricing._resolve_price("deepseek-v4-flash", provider, "2026-09-01T07:00:00Z", 0) == (
        0.22, 0.66, 0.007, 0.22
    )


# ------------------------------------------------- shared DeepSeek peak rule (direct + opencode)

FLASH = (0.15, 0.60, 0.003, 0.15)
PRO = (0.66, 1.98, 0.022, 0.66)


@pytest.mark.parametrize("model,off", [
    ("deepseek-v4-flash", FLASH), ("deepseek-v4.1-flash", FLASH), ("deepseek-flash", FLASH),
    ("deepseek-v4-pro", PRO),
])
@pytest.mark.parametrize("ts,mult", [
    ("2026-09-01T12:00:00Z", 1),  # Tue, off-peak hour
    ("2026-09-01T01:00:00Z", 2),  # Tue, peak start
    ("2026-09-01T03:59:00Z", 2),
    ("2026-09-01T04:00:00Z", 1),  # peak end is exclusive
    ("2026-09-01T07:00:00Z", 2),
    ("2026-09-05T07:00:00Z", 1),  # Saturday
])
def test_direct_deepseek_uses_official_rates_with_peak(model, off, ts, mult):
    assert pricing._resolve_price(model, "deepseek", ts, 0) == tuple(v * mult for v in off)


def test_direct_deepseek_before_peak_pricing_start_uses_old_table():
    """Peak pricing began 2026-08-16 16:00 UTC; earlier calls keep the old rates."""
    old = pricing._resolve_price("deepseek-v4-flash", "deepseek", "2026-08-10T07:00:00Z", 0)
    assert old == (0.14, 0.28, 0.0028, 0.14)
    assert pricing._resolve_price("deepseek-v4-flash", "deepseek", "2026-08-16T15:00:00Z", 0) == old
    assert pricing._resolve_price("deepseek-v4-flash", "deepseek", "2026-08-17T07:00:00Z", 0) == tuple(
        v * 2 for v in FLASH)


def test_opencode_peak_covers_v41_flash(monkeypatch):
    from monitok import autopricing

    monkeypatch.setattr(autopricing, "ENABLED", True)
    monkeypatch.setattr(autopricing, "_lookup", {
        "opencode/deepseek-v4.1-flash": (
            [autopricing._parse_dt("2026-08-01T00:00:00Z")],
            [{"input": 0.15, "output": 0.6, "cache_read": 0.003, "cache_write": 0.15, "source": "direct"}],
        ),
    })
    assert pricing._resolve_price("deepseek-v4.1-flash", "opencode", "2026-09-01T07:00:00Z", 0) == (
        0.30, 1.2, 0.006, 0.30)


def test_direct_deepseek_without_ts_uses_current_offpeak_rate():
    assert pricing.cost_for("deepseek-v4-flash", "deepseek", 1_000_000, 0) == pytest.approx(0.15)


@pytest.mark.parametrize("ts,expected", [
    ("2026-09-01T07:00:00Z", 1.378),
    ("2026-09-08T07:00:00Z", 4.136),
])
def test_cached_opencode_peak_cost_uses_effective_dated_rate(monkeypatch, ts, expected):
    """Public cost math applies peak once to the dated rate, including cached tokens."""
    from monitok import autopricing

    old = {"input": 0.22, "output": 0.66, "cache_read": 0.007,
           "cache_write": 0.22, "source": "direct"}
    new = {"input": 0.66, "output": 1.98, "cache_read": 0.022,
           "cache_write": 0.66, "source": "direct"}
    monkeypatch.setattr(autopricing, "ENABLED", True)
    monkeypatch.setattr(autopricing, "_lookup", {
        "opencode/deepseek-v4-pro": (
            [autopricing._parse_dt("2026-08-01T00:00:00Z"),
             autopricing._parse_dt("2026-09-07T00:00:00Z")],
            [old, new],
        ),
    })

    cost = pricing.cost_for("deepseek-v4-pro", "opencode", 0, 1_000_000,
                           tokens_cache_hit=1_000_000, tokens_cache_write=100_000, ts=ts)

    assert cost == pytest.approx(expected)
    assert old["input"] == 0.22 and new["input"] == 0.66


@pytest.mark.parametrize("ts,mult", [
    ("2026-09-25T07:00:00Z", 1),  # Fri, Mid-Autumn holiday: off-peak all day
    ("2026-09-28T07:00:00Z", 2),  # Mon after the holiday: peak again
    ("2026-10-01T02:00:00Z", 1),  # National Day, first day
    ("2026-10-05T07:00:00Z", 1),  # Mon inside the holiday
    ("2026-10-07T07:00:00Z", 1),  # last holiday day
    ("2026-10-08T07:00:00Z", 2),  # Thu: peak resumes
])
def test_chinese_public_holidays_are_offpeak(ts, mult):
    assert pricing._resolve_price("deepseek-v4-flash", "deepseek", ts, 0) == tuple(v * mult for v in FLASH)
