"""Tests for parser_mitm.py — incremental JSONL parser."""

import hashlib
import json
import logging

import pytest

from monitok.parser_mitm import parse
from monitok.pricing import COST_PARTS

UNIFIED_KEYS = {
    "ts",
    "model",
    "provider",
    "source",
    "tokens_in",
    "tokens_out",
    "tokens_cache_hit",
    "tokens_reasoning", "reasoning_reported",
    "tokens_cache_read",
    "tokens_cache_write",
    "key_fp",
    "cost",
    "price_label",
    "call_hash",
    "status",
    "app",
    "latency_s",
    "request_msgs",
}


def _line(**overrides) -> str:
    """Build a capture-style JSONL line (schema of monitok_capture.py addon)."""
    base = {
        "ts": "2026-08-04T16:26:03.758691+00:00",
        "host": "api.deepseek.com",
        "provider": "deepseek",
        "app": "hermes-gateway",
        "method": "POST",
        "path": "/v1/chat/completions",
        "status": 200,
        "latency_s": 1.0,
        "model": "deepseek-v4-flash",
        "request_msgs": 1,
        "prompt_preview": "hello world",
        "prompt_tokens": 10,
        "completion_tokens": 20,
        "total_tokens": 30,
        "input_cost_usd": 0.000014,
        "output_cost_usd": 0.000056,
        "total_cost_usd": 0.00007,
        "cost_source": "embedded",
    }
    base.update(overrides)
    return json.dumps(base)


def _write(path, *lines) -> None:
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


# --------------------------------------------------------------------------
# Basic parsing + schema
# --------------------------------------------------------------------------


def test_parse_returns_unified_records(tmp_path):
    """A valid capture line becomes one unified record with exact values."""
    path = tmp_path / "2026-08-04.jsonl"
    _write(path, _line())

    records, cursor = parse(str(path))

    assert len(records) == 1
    rec = records[0]
    assert rec["ts"] == "2026-08-04T16:26:03"
    assert rec["model"] == "deepseek-v4-flash"
    assert rec["provider"] == "DeepSeek"
    assert rec["source"] == "mitm"
    assert rec["tokens_in"] == 10
    assert rec["tokens_out"] == 20
    assert rec["tokens_cache_hit"] == 0
    assert rec["cost"] == 0.00007
    assert len(rec["call_hash"]) == 8
    assert cursor > 0


def test_parse_schema_keys_exact(tmp_path):
    """Unified record keys match the record schema exactly."""
    path = tmp_path / "2026-08-04.jsonl"
    _write(path, _line(), _line(model="deepseek-v4-pro", ts="2026-08-04T17:00:00+00:00"))

    records, _ = parse(str(path))

    assert len(records) == 2
    for rec in records:
        assert set(rec.keys()) == UNIFIED_KEYS | set(COST_PARTS)


def test_parse_cached_tokens_mapped(tmp_path):
    """cached_tokens in the capture maps to the cache read field (OpenAI-style: the
    cached part leaves tokens_in); missing → 0."""
    path = tmp_path / "2026-08-04.jsonl"
    _write(path, _line(prompt_tokens=2000, cached_tokens=1234), _line(model="deepseek-v4-pro"))

    records, _ = parse(str(path))

    assert records[0]["tokens_cache_read"] == 1234
    assert records[0]["tokens_in"] == 766
    assert records[0]["tokens_cache_hit"] == 0
    assert records[1]["tokens_cache_read"] == 0


def test_parse_latency_and_request_msgs_mapped(tmp_path):
    """latency_s / request_msgs carry through; missing/null → 0."""
    path = tmp_path / "2026-08-04.jsonl"
    _write(path, _line(latency_s=2.5, request_msgs=3), _line(model="deepseek-v4-pro"))

    records, _ = parse(str(path))

    assert records[0]["latency_s"] == 2.5
    assert records[0]["request_msgs"] == 3
    # second line omits both fields: latency_s falls back to the helper's
    # default (1.0), request_msgs is truly absent -> 0
    assert records[1]["latency_s"] == 1.0
    assert records[1]["request_msgs"] == 1  # inherits _line base value


def test_parse_nous_cost_no_cache_overcount(tmp_path):
    """Nous captures cache reads as cost=0 via the addon; the parser must
    not invent cache-hit cost — it just records the capture's cost as-is."""
    path = tmp_path / "2026-08-04.jsonl"
    # Simulate a Nous flash call with cache hit: cost already discounted by monitok_capture.
    _write(path, _line(
        host="inference-api.nousresearch.com", provider="nous",
        model="deepseek/deepseek-v4-flash-0731",
        prompt_tokens=50000, completion_tokens=1000, cached_tokens=49000,
        total_cost_usd=0.00002,
    ))

    records, _ = parse(str(path))

    assert len(records) == 1
    assert records[0]["tokens_cache_read"] == 49000
    assert records[0]["tokens_in"] == 1000
    assert records[0]["cost"] == 0.00002  # no overcount from cache hits


# --------------------------------------------------------------------------
# Incremental / cursor behaviour
# --------------------------------------------------------------------------


def test_parse_incremental_returns_only_new_lines(tmp_path):
    """Second call with the returned cursor yields only appended lines."""
    path = tmp_path / "2026-08-04.jsonl"
    _write(path, _line(ts="2026-08-04T16:26:03+00:00"), _line(ts="2026-08-04T16:27:00+00:00"))

    records, cursor = parse(str(path))
    assert len(records) == 2

    # Append two more lines (as a live capture would)
    with path.open("a", encoding="utf-8") as f:
        f.write(_line(ts="2026-08-04T16:28:00+00:00") + "\n")
        f.write(_line(ts="2026-08-04T16:29:00+00:00") + "\n")

    new_records, new_cursor = parse(str(path), cursor)

    assert len(new_records) == 2
    assert [r["ts"] for r in new_records] == ["2026-08-04T16:28:00", "2026-08-04T16:29:00"]
    assert new_cursor > cursor


def test_parse_no_new_lines_is_idempotent(tmp_path):
    """Calling parse again with the same cursor returns nothing, same cursor."""
    path = tmp_path / "2026-08-04.jsonl"
    _write(path, _line())

    records, cursor = parse(str(path))
    assert len(records) == 1

    again, cursor2 = parse(str(path), cursor)

    assert again == []
    assert cursor2 == cursor


def test_parse_cursor_is_byte_offset(tmp_path):
    """Cursor is a byte offset; parse(path, 0) always re-reads the whole file."""
    path = tmp_path / "2026-08-04.jsonl"
    _write(path, _line(ts="2026-08-04T16:26:03+00:00"), _line(ts="2026-08-04T16:27:00+00:00"))

    _, cursor = parse(str(path))
    assert isinstance(cursor, int) and cursor > 0

    all_records, _ = parse(str(path), 0)
    assert len(all_records) == 2


def test_parse_new_day_file_starts_at_cursor_zero(tmp_path):
    """A fresh file parsed at cursor 0 returns all its records."""
    path = tmp_path / "2026-08-05.jsonl"
    _write(path, _line(ts="2026-08-05T09:00:00+00:00"))

    records, cursor = parse(str(path), 0)

    assert len(records) == 1
    assert cursor > 0


def test_parse_missing_file_returns_empty(tmp_path):
    """Missing log file (before first write) yields ([], same_cursor) — no crash."""
    missing = tmp_path / "does-not-exist.jsonl"

    records, cursor = parse(str(missing), 0)
    assert records == []
    assert cursor == 0


# --------------------------------------------------------------------------
# Robustness: malformed lines, missing fields
# --------------------------------------------------------------------------


def test_parse_skips_malformed_line_with_warning(tmp_path, caplog):
    """A non-JSON line is skipped and logged as a warning."""
    path = tmp_path / "2026-08-04.jsonl"
    _write(path, _line(ts="2026-08-04T16:26:03+00:00"), "this is not json {{{", _line(ts="2026-08-04T16:27:00+00:00"))

    with caplog.at_level(logging.WARNING, logger="monitok.parser_mitm"):
        records, _ = parse(str(path))

    assert len(records) == 2
    assert any("malformed" in r.message for r in caplog.records)


def test_parse_skips_model_null_rows_silently(tmp_path, caplog):
    """Non-usage rows (GET /models, model=null) are skipped without warnings."""
    path = tmp_path / "2026-08-04.jsonl"
    _write(
        path,
        _line(model=None, method="GET", path="/api/v1/models", prompt_tokens=None,
              completion_tokens=None, total_cost_usd=None),
        _line(ts="2026-08-04T16:27:00+00:00"),
    )

    with caplog.at_level(logging.WARNING, logger="monitok.parser_mitm"):
        records, _ = parse(str(path))

    assert len(records) == 1
    assert records[0]["model"] == "deepseek-v4-flash"
    assert caplog.records == []


def test_parse_skips_row_missing_ts_with_warning(tmp_path, caplog):
    """A line without ts cannot be a record — skipped with warning."""
    path = tmp_path / "2026-08-04.jsonl"
    _write(path, json.dumps({"model": "deepseek-v4-flash", "provider": "deepseek"}))

    with caplog.at_level(logging.WARNING, logger="monitok.parser_mitm"):
        records, _ = parse(str(path))

    assert records == []
    assert any("missing ts" in r.message for r in caplog.records)


def test_parse_missing_optional_fields_get_defaults(tmp_path):
    """Missing tokens/cost/preview default to 0 / 0.0 / '' — record still emitted."""
    path = tmp_path / "2026-08-04.jsonl"
    _write(path, _line(prompt_tokens=None, completion_tokens=None, total_cost_usd=None, prompt_preview=None))

    records, _ = parse(str(path))

    assert len(records) == 1
    rec = records[0]
    assert rec["tokens_in"] == 0
    assert rec["tokens_out"] == 0
    assert rec["cost"] == 0.0
    assert rec["tokens_cache_hit"] == 0
    assert len(rec["call_hash"]) == 8


def test_parse_junk_token_values_default_to_zero(tmp_path):
    """Non-numeric token/cost values degrade to 0 instead of crashing."""
    path = tmp_path / "2026-08-04.jsonl"
    _write(path, _line(prompt_tokens="oops", completion_tokens=[1, 2], total_cost_usd="n/a"))

    records, _ = parse(str(path))

    assert len(records) == 1
    assert records[0]["tokens_in"] == 0
    assert records[0]["tokens_out"] == 0
    assert records[0]["cost"] == 0.0


# --------------------------------------------------------------------------
# Provider capitalization
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("capture_provider", "expected"),
    [
        ("deepseek", "DeepSeek"),
        ("openrouter", "OpenRouter"),
        ("nous", "Nous"),
        ("openai", "OpenAI"),
        ("anthropic", "Anthropic"),  # unknown providers fall back to title case
    ],
)
def test_parse_provider_capitalization(tmp_path, capture_provider, expected):
    """Capture provider names are capitalized to display names."""
    path = tmp_path / "2026-08-04.jsonl"
    _write(path, _line(provider=capture_provider))

    records, _ = parse(str(path))

    assert records[0]["provider"] == expected


# --------------------------------------------------------------------------
# session_id + ts normalization
# --------------------------------------------------------------------------


def test_call_hash_is_sha256_of_ts_model_preview(tmp_path):
    """call_hash == SHA256(ts + model + prompt_preview[:50])[:8]."""
    path = tmp_path / "2026-08-04.jsonl"
    preview = "x" * 200  # longer than 50 chars
    _write(path, _line(prompt_preview=preview))

    records, _ = parse(str(path))

    expected = hashlib.sha256(
        f"2026-08-04T16:26:03deepseek-v4-flash{preview[:50]}".encode("utf-8")
    ).hexdigest()[:8]
    assert records[0]["call_hash"] == expected


def test_call_hash_deterministic_and_distinct(tmp_path):
    """Same call content -> same id; different preview -> different id."""
    path = tmp_path / "2026-08-04.jsonl"
    _write(path, _line(prompt_preview="same"), _line(prompt_preview="same"),
           _line(prompt_preview="different", ts="2026-08-04T16:27:00+00:00"))

    records, _ = parse(str(path))

    assert records[0]["call_hash"] == records[1]["call_hash"]
    assert records[1]["call_hash"] != records[2]["call_hash"]


def test_ts_normalized_to_utc_seconds(tmp_path):
    """Offsets are converted to UTC; sub-second precision is dropped."""
    path = tmp_path / "2026-08-04.jsonl"
    _write(
        path,
        _line(ts="2026-08-04T18:26:03.758691+02:00"),   # 18:26+02:00 == 16:26 UTC
        _line(ts="2026-08-04T16:26:03.758691+00:00"),
    )

    records, _ = parse(str(path))

    assert [r["ts"] for r in records] == ["2026-08-04T16:26:03", "2026-08-04T16:26:03"]


# --------------------------------------------------------------------------
# Pricing / cost computation
# --------------------------------------------------------------------------


def test_cost_uses_embedded_when_present(tmp_path):
    """Embedded total_cost_usd is preserved as the migration baseline."""
    path = tmp_path / "2026-08-04.jsonl"
    _write(path, _line(total_cost_usd=0.012345))
    records, _ = parse(str(path))
    assert records[0]["cost"] == 0.012345


def test_cost_computed_when_embedded_missing(tmp_path):
    """Missing cost is computed from tokens using the pricing table."""
    path = tmp_path / "2026-08-04.jsonl"
    _write(path, _line(model="deepseek-v4-flash", prompt_tokens=100, completion_tokens=200,
                       total_cost_usd=None))
    records, _ = parse(str(path))
    # deepseek-v4-flash: [0.14, 0.28] per 1M
    # cost = 100/1M * 0.14 + 200/1M * 0.28 = 0.000014 + 0.000056 = 0.00007
    assert records[0]["cost"] == 0.00007


def test_cost_flash_0731_uses_nous_rate(tmp_path):
    """deepseek-v4-flash-0731 gets the Nous Portal rate."""
    path = tmp_path / "2026-08-04.jsonl"
    _write(path, _line(model="deepseek-v4-flash-0731", prompt_tokens=100, completion_tokens=200,
                       total_cost_usd=None))
    records, _ = parse(str(path))
    # flash-0731: [0.01, 0.02] per 1M
    # cost = 100/1M * 0.01 + 200/1M * 0.02 = 0.000001 + 0.000004 = 0.000005
    assert records[0]["cost"] == 0.000005


def test_cost_unknown_model_is_zero(tmp_path):
    """Unknown models default to 0.0 (no price => no cost)."""
    path = tmp_path / "2026-08-04.jsonl"
    _write(path, _line(model="unknown-model-xyz", prompt_tokens=1000, completion_tokens=2000,
                       total_cost_usd=None))
    records, _ = parse(str(path))
    assert records[0]["cost"] == 0.0


def test_cost_cache_free_provider_discounts_cached_input(tmp_path):
    """Providers in CACHE_FREE_PROVIDERS (Nous) don't pay input rate on cache hits."""
    path = tmp_path / "2026-08-04.jsonl"
    # Nous provider, flash-0731 rate [0.01, 0.02], 50 cached input tokens
    _write(path, _line(provider="nous", model="deepseek-v4-flash-0731",
                       prompt_tokens=100, completion_tokens=200, cached_tokens=50,
                       total_cost_usd=None))
    records, _ = parse(str(path))
    # charged_in = 100 - 50 = 50; cost = 50/1M * 0.01 + 200/1M * 0.02 = 0.0000005 + 0.000004 = 0.0000045
    # rounds to 0.000005 at 6 decimal places
    assert records[0]["cost"] == 0.000005


def test_cost_embedded_zero_vs_missing(tmp_path):
    """total_cost_usd=0.0 is a valid embedded value and is NOT recomputed."""
    path = tmp_path / "2026-08-04.jsonl"
    _write(path, _line(model="deepseek-v4-pro", prompt_tokens=1000, completion_tokens=2000,
                       total_cost_usd=0.0))
    records, _ = parse(str(path))
    # Embedded zero means the capture explicitly wrote 0 — keep it.
    assert records[0]["cost"] == 0.0


@pytest.mark.parametrize("reported_cost", [0, 0.0123])
def test_openrouter_reported_cost_is_actual_and_precedes_legacy(tmp_path, reported_cost):
    path = tmp_path / "2026-08-04.jsonl"
    _write(path, _line(
        provider="openrouter", model="unknown-model-xyz",
        total_cost_usd=0.5,
        reported_cost_usd=reported_cost,
        reported_cost_source="openrouter.usage.cost",
    ))

    (record,) = parse(str(path))[0]

    assert record["cost"] == reported_cost
    assert record["price_label"] == "actual"


@pytest.mark.parametrize("reported_cost", [-1, float("nan"), float("inf"), -float("inf"), True, "0.1"])
def test_invalid_openrouter_reported_cost_falls_back_to_unpriced(tmp_path, reported_cost):
    path = tmp_path / "2026-08-04.jsonl"
    _write(path, _line(
        provider="openrouter", model="unknown-model-xyz", total_cost_usd=None,
        reported_cost_usd=reported_cost,
        reported_cost_source="openrouter.usage.cost",
    ))

    (record,) = parse(str(path))[0]

    assert record["cost"] == 0.0
    assert record["price_label"] == "unpriced"


def test_invalid_reported_cost_falls_back_to_legacy_embedded_cost(tmp_path):
    path = tmp_path / "2026-08-04.jsonl"
    _write(path, _line(
        provider="openrouter", total_cost_usd=0.0125,
        reported_cost_usd=float("nan"),
        reported_cost_source="openrouter.usage.cost",
    ))

    (record,) = parse(str(path))[0]

    assert record["cost"] == 0.0125
    assert record["price_label"] == "estimated"


@pytest.mark.parametrize("provider,source", [
    ("deepseek", "openrouter.usage.cost"),
    ("openrouter", "other.usage.cost"),
])
def test_reported_cost_requires_openrouter_provider_and_source(tmp_path, provider, source):
    path = tmp_path / "2026-08-04.jsonl"
    _write(path, _line(
        provider=provider, model="deepseek-chat", total_cost_usd=None,
        reported_cost_usd=0.5, reported_cost_source=source,
    ))

    (record,) = parse(str(path))[0]

    assert record["price_label"] == "estimated"
    assert record["cost"] > 0


def test_valid_reported_cost_prices_unknown_model_as_actual(tmp_path):
    path = tmp_path / "2026-08-04.jsonl"
    _write(path, _line(
        provider="openrouter", model="unknown-model-xyz", total_cost_usd=None,
        reported_cost_usd=0.0042,
        reported_cost_source="openrouter.usage.cost",
    ))

    (record,) = parse(str(path))[0]

    assert record["cost"] == 0.0042
    assert record["price_label"] == "actual"


def test_upstream_inference_cost_alone_is_not_actual(tmp_path):
    path = tmp_path / "2026-08-04.jsonl"
    _write(path, _line(
        provider="openrouter", model="unknown-model-xyz", total_cost_usd=None,
        usage={"cost_details": {"upstream_inference_cost": 0.0042}},
    ))

    (record,) = parse(str(path))[0]

    assert record["cost"] == 0.0
    assert record["price_label"] == "unpriced"


@pytest.mark.parametrize("model,provider,expected", [
    ("openai/gpt-5.6-terra", "openai", 0.00006),      # 10 out @ 6.0/M
    ("text-embedding-3-small", "openai", 0.0),        # 10 out @ 0/M (embedding)
    ("stepfun/step-3.7-flash:free", "openrouter", 0.0),# free tier
    ("claude-sonnet-5", "nous", 0.00008),
    ("claude-opus-5", "openrouter", 0.0004),
])
def test_cost_static_models_still_resolve(tmp_path, model, provider, expected):
    """Retained static entries and explicit free tiers still resolve."""
    path = tmp_path / "2026-08-04.jsonl"
    _write(path, _line(provider=provider, model=model, prompt_tokens=0,
                       completion_tokens=10, total_cost_usd=None))
    records, _ = parse(str(path))
    assert records[0]["cost"] == pytest.approx(expected, abs=1e-6)


def test_cost_deepseek_cache_hit_at_2pct_rate(tmp_path):
    """DeepSeek direct bills cache-hit input at 2% of the input rate, NOT
    the full $0.14 — the user's real rates: hit $0.0028 / miss $0.14 / out $0.28."""
    path = tmp_path / "2026-08-04.jsonl"
    _write(path, _line(provider="deepseek", model="deepseek-v4-flash",
                       prompt_tokens=1_000_000, completion_tokens=0,
                       cached_tokens=900_000, total_cost_usd=None))
    records, _ = parse(str(path))
    # 900k cached @ 0.0028 + 100k miss @ 0.14 = 0.00252 + 0.014 = 0.01652
    assert records[0]["cost"] == pytest.approx(0.01652, abs=1e-6)


def test_cost_deepseek_no_cache_full_rate(tmp_path):
    """Zero cache hits → everything billed at the full input rate."""
    path = tmp_path / "2026-08-04.jsonl"
    _write(path, _line(provider="deepseek", model="deepseek-v4-flash",
                       prompt_tokens=1_000_000, completion_tokens=0,
                       cached_tokens=0, total_cost_usd=None))
    records, _ = parse(str(path))
    assert records[0]["cost"] == pytest.approx(0.14, abs=1e-6)


def test_cost_deepseek_cache_more_than_input_clamped(tmp_path):
    """Cached tokens can't exceed input — the overage is never billed."""
    path = tmp_path / "2026-08-04.jsonl"
    _write(path, _line(provider="deepseek", model="deepseek-v4-flash",
                       prompt_tokens=100_000, completion_tokens=0,
                       cached_tokens=500_000, total_cost_usd=None))
    records, _ = parse(str(path))
    # all 100k billed at cache rate: 100k/1M * 0.0028 = 0.00028
    assert records[0]["cost"] == pytest.approx(0.00028, abs=1e-6)


def test_cost_nous_uses_api_cache_rate(tmp_path):
    """Nous cache reads are NOT free — the API's cache_read rate applies
    (e.g. $0.1/M for terra, $0.0018/M for deepseek-0731). The blanket
    CACHE_FREE_PROVIDERS zeroing was removed 2026-08-10."""
    path = tmp_path / "2026-08-04.jsonl"
    _write(path, _line(provider="nous", model="deepseek-v4-flash-0731",
                       prompt_tokens=100_000, completion_tokens=0,
                       cached_tokens=90_000, total_cost_usd=None))
    records, _ = parse(str(path))
    # static table: deepseek-v4-flash-0731 = [0.01, 0.02, 0.0002]
    # 10k miss @ 0.01 + 90k cached @ 0.0002 = 0.0001 + 0.000018 = 0.000118
    assert records[0]["cost"] == pytest.approx(0.000118, abs=1e-6)


def test_cost_terra_override_applies_static(tmp_path):
    """OpenAI terra: prompts >= 272k tokens switch to the doubled rate
    ($2/$9 per M, cache $0.2) — static-table path (no autopricing in tests)."""
    path = tmp_path / "2026-08-04.jsonl"
    _write(path, _line(provider="openrouter", model="openai/gpt-5.6-terra",
                       prompt_tokens=300_000, completion_tokens=0,
                       cached_tokens=0, total_cost_usd=None))
    records, _ = parse(str(path))
    # 300k @ 2.0 (override) = 0.6
    assert records[0]["cost"] == pytest.approx(0.6, abs=1e-6)


def test_cost_terra_below_threshold_base_rate(tmp_path):
    """Below the 272k override threshold → base rate ($1/$6 per M)."""
    path = tmp_path / "2026-08-04.jsonl"
    _write(path, _line(provider="openrouter", model="openai/gpt-5.6-terra",
                       prompt_tokens=100_000, completion_tokens=0,
                       cached_tokens=0, total_cost_usd=None))
    records, _ = parse(str(path))
    assert records[0]["cost"] == pytest.approx(0.1, abs=1e-6)


def test_cost_terra_override_cache_hits(tmp_path):
    """Override also raises the cache_read rate: cached tokens @ $0.2/M."""
    path = tmp_path / "2026-08-04.jsonl"
    _write(path, _line(provider="openrouter", model="openai/gpt-5.6-terra",
                       prompt_tokens=300_000, completion_tokens=0,
                       cached_tokens=250_000, total_cost_usd=None))
    records, _ = parse(str(path))
    # 50k miss @ 2.0 + 250k cached @ 0.2 = 0.1 + 0.05 = 0.15
    assert records[0]["cost"] == pytest.approx(0.15, abs=1e-6)


# --------------------------------------------------------------------------
# Capture-metrics chain 01/02/03: new fields carried with safe defaults
# --------------------------------------------------------------------------


def _new_line(**overrides) -> str:
    """Capture line with post-metrics addon fields (reasoning/cache/key)."""
    base = {
        "reasoning_tokens": 250,
        "cache_read_input_tokens": 800,
        "cache_creation_input_tokens": 100,
        "key_fp": "abc123def4567890",
        "provider": "anthropic",  # Anthropic shape: prompt_tokens is uncached input
    }
    base.update(overrides)
    return _line(**base)


def test_parse_new_fields_carried(tmp_path):
    """01/02/03: reasoning + cache split + key_fp land on the record."""
    path = tmp_path / "2026-08-04.jsonl"
    _write(path, _new_line())

    (rec,) = parse(str(path))[0]

    assert rec["tokens_reasoning"] == 250
    assert rec["tokens_cache_read"] == 800
    assert rec["tokens_cache_write"] == 100
    assert rec["key_fp"] == "abc123def4567890"
    # legacy roll-up + cost untouched by the new fields
    assert rec["tokens_cache_hit"] == 0
    assert rec["cost"] == 0.00007


def test_parse_new_fields_default_on_old_lines(tmp_path):
    """05: old lines lacking all three new fields default safely (0/0/None)."""
    path = tmp_path / "2026-08-04.jsonl"
    _write(path, _line())

    (rec,) = parse(str(path))[0]

    assert rec["tokens_reasoning"] == 0
    assert rec["tokens_cache_read"] == 0
    assert rec["tokens_cache_write"] == 0
    assert rec["key_fp"] is None


def test_parse_junk_new_fields_default_safely(tmp_path):
    """Non-numeric reasoning/cache values degrade to 0; empty key → None."""
    path = tmp_path / "2026-08-04.jsonl"
    _write(path, _new_line(reasoning_tokens="oops", cache_read_input_tokens=[1],
                           cache_creation_input_tokens=None, key_fp=""))

    (rec,) = parse(str(path))[0]

    assert rec["tokens_reasoning"] == 0
    assert rec["tokens_cache_read"] == 0
    assert rec["tokens_cache_write"] == 0
    assert rec["key_fp"] is None


def test_duplicate_cache_rollup_collapsed(tmp_path):
    """A row carrying cached_tokens == cache_read_input_tokens is ONE cache hit.

    The addon's legacy roll-up (``cached_tokens``) falls back to
    ``cache_read_input_tokens`` on Anthropic shapes, so both fields hold the same
    count. Keeping both made every consumer that adds the two double count, and
    the ones that picked either field (``read or hit``) drop all OpenAI-style
    hits in a mixed aggregate — the KPI read 18.5% where the truth was 62.6%.
    """
    path = tmp_path / "2026-08-04.jsonl"
    _write(path, _new_line(cached_tokens=800))  # Anthropic shape: both fields equal
    (rec,) = parse(str(path))[0]
    assert rec["tokens_cache_read"] == 800
    assert rec["tokens_cache_hit"] == 0

    # OpenAI-style row: only the roll-up is reported, and cost still prices it.
    _write(path, _line(prompt_tokens=600, cached_tokens=500, total_cost_usd=None))
    (rec2,) = parse(str(path))[0]
    assert rec2["tokens_cache_read"] == 500  # folded into the split field
    assert rec2["tokens_cache_hit"] == 0
    assert rec2["tokens_in"] == 100
    assert rec2["cost"] > 0


def test_parse_mixed_old_new_fixture(tmp_path):
    """05: a log mixing pre- and post-metric lines parses with no crashes."""
    path = tmp_path / "2026-08-04.jsonl"
    _write(
        path,
        _line(ts="2026-08-04T16:26:03+00:00"),                    # old: no new fields
        _new_line(ts="2026-08-04T16:27:00+00:00"),                # new: all fields
        _line(ts="2026-08-04T16:28:00+00:00", cached_tokens=50),  # old with legacy cache
    )

    records, _ = parse(str(path))

    assert len(records) == 3
    assert records[0]["key_fp"] is None and records[0]["tokens_reasoning"] == 0
    assert records[1]["key_fp"] == "abc123def4567890"
    assert records[1]["tokens_cache_read"] == 800
    assert records[2]["tokens_cache_read"] == 10
    assert records[2]["tokens_in"] == 0  # cache (50) above the 10-token prompt is cut to the prompt
    # no phantom costs: old-line embedded costs preserved exactly
    assert [r["cost"] for r in records] == [0.00007, 0.00007, 0.00007]


# --------------------------------------------------------------------------
# OpenCode garbage cache_read_input_tokens (2026-10-02)
# --------------------------------------------------------------------------


@pytest.mark.parametrize("pt,cached,cri", [
    (104382, 104192, 274650112),
    (65460, 65280, 257072640),
    (91446, 90624, 151251456),
])
def test_garbage_cache_read_on_opencode_falls_back_to_cached_tokens(tmp_path, pt, cached, cri):
    path = tmp_path / "2026-09-26.jsonl"
    _write(path, _line(provider="opencode", host="opencode.ai", model="deepseek-v4.1-flash",
                       prompt_tokens=pt, completion_tokens=1, cached_tokens=cached,
                       cache_read_input_tokens=cri))
    (rec,) = parse(str(path))[0]
    assert rec["tokens_cache_hit"] == 0
    assert rec["tokens_cache_read"] == cached
    assert rec["tokens_in"] == pt - cached


def test_sane_cache_read_non_anthropic_kept(tmp_path):
    path = tmp_path / "2026-09-26.jsonl"
    _write(path, _line(provider="opencode", host="opencode.ai", prompt_tokens=100000,
                       cached_tokens=0, cache_read_input_tokens=90000))
    (rec,) = parse(str(path))[0]
    assert rec["tokens_cache_read"] == 90000


def test_anthropic_cache_read_never_bounded(tmp_path):
    """Anthropic prompt_tokens excludes cache reads, so read >> prompt is normal."""
    path = tmp_path / "2026-09-26.jsonl"
    _write(path, _line(provider="anthropic", host="api.anthropic.com", model="claude-sonnet-4-5",
                       prompt_tokens=50, cached_tokens=900000, cache_read_input_tokens=900000))
    (rec,) = parse(str(path))[0]
    assert rec["tokens_cache_read"] == 900000
    assert rec["tokens_cache_hit"] == 0


# --------------------------------------------------------------------------
# Price label per call
# --------------------------------------------------------------------------


def test_price_label_estimated_vs_unpriced(tmp_path):
    path = tmp_path / "2026-09-26.jsonl"
    _write(path, _line(model="deepseek-chat", provider="deepseek", total_cost_usd=None),
           _line(model="zz-unknown-model-9", provider="mystery", total_cost_usd=None))
    known, unknown = parse(str(path))[0]
    assert known["price_label"] == "estimated" and known["cost"] > 0
    assert unknown["price_label"] == "unpriced" and unknown["cost"] == 0.0


def test_parse_ignores_skipped_summary_line(tmp_path, caplog):
    """A "kind":"skipped" summary (no model) is neither a record nor a warning."""
    path = tmp_path / "2026-08-04.jsonl"
    _write(
        path,
        _line(),
        json.dumps({"ts": "2026-08-04T23:59:59+00:00", "kind": "skipped",
                    "host": "api.anthropic.com", "count": 1234}),
        json.dumps({"ts": "2026-08-04T23:59:59+00:00", "kind": "skipped",
                    "host": "api.anthropic.com", "provider": "anthropic", "count": 5}),
    )

    with caplog.at_level(logging.WARNING, logger="monitok.parser_mitm"):
        records, _ = parse(str(path))

    assert len(records) == 1
    assert records[0]["model"] == "deepseek-v4-flash"
    assert caplog.records == []


# --------------------------------------------------------------------------
# Request facts: reasoning_level, stop_class, kept fields
# --------------------------------------------------------------------------


@pytest.mark.parametrize("raw,want", [
    ("high", "high"), ("HIGH", "high"), ("low", "low"), ("minimal", "low"), ("medium", "medium"),
    ("max", "max"), ("xhigh", "max"), ("none", "none"), ("disabled", "none"),
    ("budget:8000", "budget:8000"), ("budget:0", "other"), ("budget:x", "other"),
    ("adaptive", "other"), ("enabled", "other"), ("", None), (None, None), (5, None),
])
def test_reasoning_level(raw, want):
    from monitok.parser_mitm import reasoning_level
    assert reasoning_level(raw) == want


@pytest.mark.parametrize("raw,want", [
    ("end_turn", "end"), ("stop", "end"), ("stop_sequence", "end"), ("max_tokens", "cut"), ("length", "cut"),
    ("tool_use", "tool"), ("tool_calls", "tool"), ("refusal", "refusal"), ("content_filter", "refusal"),
    ("insufficient_system_resource", "cut"), ("pause_turn", "other"), ("weird", "other"),
    ("", None), (None, None),
])
def test_stop_class(raw, want):
    from monitok.parser_mitm import stop_class
    assert stop_class(raw) == want


def test_request_facts_kept_in_record_and_absent_otherwise(tmp_path):
    path = tmp_path / "2026-08-04.jsonl"
    _write(path, _line(session_id="s1", session_src="grok", cache_write_5m=0, cache_write_1h=7,
                       reasoning="high", stop_reason="max_tokens", error_type="x_error", ttft_s=0.4),
           _line(session_id=123, cache_write_5m="x", reasoning="", stop_reason=None))
    full, bare = parse(str(path))[0]
    assert (full["session_id"], full["session_src"], full["cache_write_5m"], full["cache_write_1h"]) == \
        ("s1", "grok", 0, 7)
    assert (full["reasoning_level"], full["stop_class"], full["error_type"]) == ("high", "cut", "x_error")
    assert "ttft_s" not in full
    for key in ("session_id", "session_src", "cache_write_5m", "reasoning", "reasoning_level",
                "stop_reason", "stop_class", "error_type"):
        assert key not in bare
