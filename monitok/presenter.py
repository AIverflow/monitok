"""Presenter: format aggregated Monitok usage data into API responses and
CLI-ready structures.

Adapted from hermes-analytics presenter.py
for Monitok.

The MITM aggregator produces per-period dicts shaped
{totals, daily[], models[], providers{}, sparklines, previous_period} (see
aggregator._compute_period); this module lifts them into the API response
shape:

    {
      "meta": {timezone, total_records, sources, period, version},
      "periods": {month, week, day, h3, h1: {totals, daily, models, providers,
                  sparklines, previous_period}},
      "models": [...selected period...],
      "providers": {...selected period...},
      "kpi_sparklines": {...selected period...},
      "previous_period": {...selected period...}
    }

Resampling respects config.MAX_POINTS: each period's daily[] timeline is
capped at model_stacked (200) by merging adjacent buckets (the
_resample_series merge logic kept from the source), subscription-limit reads
are thinned to the same cap per window (resample_limit_points), sparklines are
capped at 12, and to_cli() caps its time chart at cli_timechart (80). All functions are
pure — no I/O.
"""

from __future__ import annotations

import math
from datetime import datetime

from monitok import __version__
from monitok.config import (
    LIMITS_RESET_JITTER_S,
    MAX_POINTS,
    TIMEZONE,
)

from monitok.aggregator import _parse_ts, _percentile
from monitok.pricing import COST_PARTS


def _resample_series(time: list[str], series: dict, target_max: int) -> tuple[list[str], dict]:
    """Merge adjacent time slots to keep within target_max data points.

    Kept from hermes-analytics presenter.py — the {provider: {model:
    {metric: [values]*N}}} merge logic: ceil(N / target_max) adjacent slots
    are merged into one, numeric metrics are summed, sessions take the max,
    and the first slot's timestamp labels the group.

    Args:
        time: list of timestamps, length N
        series: {provider: {model: {metric: [values]*N}}}
        target_max: max number of time slots

    Returns:
        (resampled_time, resampled_series) — same structure, max target_max slots
    """
    if not time or len(time) <= target_max:
        return time, series

    # Group size — how many adjacent slots to merge into one
    group_size = math.ceil(len(time) / target_max)

    new_time: list[str] = []
    new_series: dict = {}

    # Initialize new_series structure
    for prov_name, models in series.items():
        new_series[prov_name] = {}
        for model_name, metrics in models.items():
            new_series[prov_name][model_name] = {
                "req": [],
                "tokens_in": [],
                "tokens_out": [],
                "tokens_cache_hit": [],
                "cost": [],
                "sessions": [],
            }

    for i in range(0, len(time), group_size):
        chunk_end = min(i + group_size, len(time))
        new_time.append(time[i])

        for prov_name, models in series.items():
            for model_name, metrics in models.items():
                target = new_series[prov_name][model_name]
                # Sum or max across chunk indices
                target["req"].append(sum(metrics["req"][i:chunk_end]))
                target["tokens_in"].append(sum(metrics["tokens_in"][i:chunk_end]))
                target["tokens_out"].append(sum(metrics["tokens_out"][i:chunk_end]))
                target["tokens_cache_hit"].append(sum(metrics["tokens_cache_hit"][i:chunk_end]))
                target["cost"].append(round(sum(metrics["cost"][i:chunk_end]), 4))
                target["sessions"].append(max(metrics["sessions"][i:chunk_end]))

    return new_time, new_series


def _group_size(n: int, target_max: int) -> int:
    """How many adjacent timeline slots merge into one when n exceeds target_max."""
    return max(1, math.ceil(n / target_max))


def _group_starts(timeline: list[str], target_max: int) -> dict[str, str]:
    """Map every timeline ``ts`` to the ``ts`` that labels its resampled group.

    The one grouping rule shared by ``_resample_daily`` and the series table:
    ceil(N / target_max) adjacent slots per group, the first slot's ``ts`` labels it.
    Within the limit every slot labels itself.
    """
    size = _group_size(len(timeline), target_max) if len(timeline) > target_max else 1
    return {ts: timeline[i - i % size] for i, ts in enumerate(timeline)}


_SERIES_SUMS = ("api_calls", "errors", "cost", "tokens_in", "tokens_out", "tokens_cache_read",
                "tokens_cache_hit", "tokens_cache_write", "tokens_reasoning", "latency_sum_s",
                "latency_count", "reasoning_calls", "tokens_out_reporting", "stop_known", "stop_cut", "stop_refusal",
                "break_calls", "break_resent", "break_extra")


def _resample_table(table: dict, timeline: list[str], target_max: int) -> dict:
    """Regroup a series table onto the resampled ``daily`` timeline.

    Rows are re-keyed to their group's start ``ts`` and rows with the same
    (ts, app, provider, model) are summed, so the table always matches
    ``daily`` bucket for bucket. Rows whose ``ts`` is not on the timeline are
    dropped (``daily`` drops those records too).
    """
    cols = list(table.get("cols") or [])
    ix = {c: i for i, c in enumerate(cols)}
    groups = _group_starts(timeline, target_max)
    sums = [ix[c] for c in _SERIES_SUMS if c in ix]
    merged: dict[tuple, list] = {}
    for row in table.get("rows", []):
        ts = groups.get(row[ix["ts"]])
        if ts is None:
            continue
        key = (ts, row[ix["app"]], row[ix["provider"]], row[ix["model"]])
        e = merged.get(key)
        if e is None:
            e = merged[key] = [0.0 if isinstance(row[i], float) else 0 for i in sums]
        for j, i in enumerate(sums):
            e[j] += row[i]
    rows = []
    for key in sorted(merged):
        out = list(key) + [0] * (len(cols) - 4)
        for j, i in enumerate(sums):
            v = merged[key][j]
            out[i] = round(v, 6 if cols[i] in ("cost", "break_extra") else 4) if isinstance(v, float) else v
        rows.append(out)
    return {"cols": cols, "rows": rows}


def _resample_rates(table: dict, timeline: list[str], target_max: int) -> dict:
    """Regroup a rates table onto the resampled ``daily`` timeline, weighted.

    Same grouping as ``_resample_table`` (rows off the timeline are dropped, so
    the table matches ``daily`` bucket for bucket), but the four rates are never
    summed: a merged bucket reports ``Σ(rate × weight) / Σ weight``, the weights
    being summed. A group whose weights are all 0 (token-less calls only) falls
    back to the plain mean of its rows.
    """
    cols = list(table.get("cols") or [])
    ix = {c: i for i, c in enumerate(cols)}
    groups = _group_starts(timeline, target_max)
    rate_cols = ("rate_in", "rate_out", "rate_cache_read", "rate_cache_write")
    merged: dict[tuple, list] = {}
    for row in table.get("rows", []):
        ts = groups.get(row[ix["ts"]])
        if ts is None:
            continue
        key = (ts, row[ix["provider"]], row[ix["model"]])
        e = merged.get(key)
        if e is None:  # 4 weighted sums, weight, 4 plain sums, count
            e = merged[key] = [0.0, 0.0, 0.0, 0.0, 0, 0.0, 0.0, 0.0, 0.0, 0]
        weight = row[ix["weight"]] or 0
        for j, col in enumerate(rate_cols):
            e[j] += row[ix[col]] * weight
            e[5 + j] += row[ix[col]]
        e[4] += weight
        e[9] += 1
    rows = []
    for key in sorted(merged):
        e = merged[key]
        weight, count = e[4], e[9]
        rates = [round(e[j] / weight, 6) if weight else round(e[5 + j] / count, 6) for j in range(4)]
        rows.append([key[0], key[1], key[2], *rates, weight])
    return {"cols": cols, "rows": rows}


def _same_reset_period(a: int | None, b: int | None) -> bool:
    """Two reset times of one period (``samePeriod`` in v4/charts/limits.js)."""
    return a == b or (a is not None and b is not None and abs(a - b) <= LIMITS_RESET_JITTER_S)


def resample_limit_points(points: list[tuple], start: datetime, end: datetime, target_max: int) -> list[tuple]:
    """Thin the reads of one subscription window for the chart.

    *points* are ``(ts, used_pct, resets_at)`` in ts order. Within *target_max* they
    are returned unchanged. Above it, ``[start, end)`` is cut into *target_max* equal
    time slots and each keeps the last read of every reset period it holds. Reads are
    kept as they are (nothing is summed or averaged), so the last read of each period
    and its reset time stay exact. The result can exceed *target_max* by at most the
    number of resets.
    """
    if len(points) <= target_max:
        return points
    width = (end - start).total_seconds() / target_max
    kept: dict[tuple[int, int], tuple] = {}
    period, previous = 0, points[0][2]
    for point in points:
        if not _same_reset_period(previous, point[2]):
            period += 1
        previous = point[2]
        slot = min(target_max - 1, int((_parse_ts(point[0]) - start).total_seconds() // width))
        kept[(slot, period)] = point
    return list(kept.values())


def _resample_daily(daily: list[dict], target_max: int) -> list[dict]:
    """Merge adjacent daily[] buckets to keep within target_max entries.

    Same merge logic as _resample_series, adapted to the aggregator's daily[]
    shape: ceil(N / target_max) adjacent buckets are merged into one, the
    first bucket's ``ts`` labels the group, numeric fields are summed and the
    per-bucket model breakdowns are merged by prefixed model name.

    When already within the limit the input list is returned unchanged (no
    copy, no mutation).
    """
    n = len(daily)
    if n <= target_max:
        # Strip internal accumulator keys (``_lat_vals``, ``_slow``,
        # ``_tp_sum``, ...) from model entries without mutating the input
        # (per-model p95 was already derived by the aggregator; only the
        # merge path below re-derives it).
        if any(k.startswith("_") for b in daily for m in b.get("models", []) for k in m):
            return [
                {
                    **b,
                    "models": [
                        {k: v for k, v in m.items() if not k.startswith("_")}
                        for m in b.get("models", [])
                    ],
                }
                for b in daily
            ]
        return daily

    group_size = _group_size(n, target_max)
    out: list[dict] = []
    for i in range(0, n, group_size):
        chunk = daily[i:i + group_size]

        merged_models: dict[str, dict] = {}
        for bucket in chunk:
            for m in bucket.get("models", []):
                name = m["name"]
                e = merged_models.setdefault(name, {
                    "name": name,
                    "cost": 0.0,
                    **dict.fromkeys(COST_PARTS, 0.0),
                    "actual_cost": 0.0,
                    "estimated_cost": 0.0,
                    "actual_calls": 0,
                    "estimated_calls": 0,
                    "unpriced_calls": 0,
                    "tokens_in": 0,
                    "tokens_out": 0,
                    "tokens_cache_hit": 0,
                    "tokens_reasoning": 0,
                    "tokens_cache_read": 0,
                    "tokens_cache_write": 0,
                    "api_calls": 0,
                    "errors": 0,
                    "errors_4xx": 0,
                    "errors_5xx": 0,
                    "provider": m.get("provider", ""),
                    "rate_limited": 0,
                    "outages": 0,
                    "free_calls": 0,
                    "_lat_sum": 0.0, "_lat_count": 0,
                    "_lat_vals": [],
                    "_tp_sum": 0.0, "_tp_count": 0,
                    "_prompt_sum": 0, "_msgs_sum": 0,
                    "_slow_sum": 0.0, "_meas_sum": 0,
                })
                e["cost"] += float(m.get("cost") or 0.0)
                for k in COST_PARTS:
                    e[k] += float(m.get(k) or 0.0)
                e["actual_cost"] += float(m.get("actual_cost") or 0.0)
                e["estimated_cost"] += float(m.get("estimated_cost") or 0.0)
                e["actual_calls"] += int(m.get("actual_calls") or 0)
                e["estimated_calls"] += int(m.get("estimated_calls") or 0)
                e["unpriced_calls"] += int(m.get("unpriced_calls") or 0)
                e["tokens_in"] += int(m.get("tokens_in") or 0)
                e["tokens_out"] += int(m.get("tokens_out") or 0)
                e["tokens_cache_hit"] += int(m.get("tokens_cache_hit") or 0)
                e["tokens_reasoning"] += int(m.get("tokens_reasoning") or 0)
                e["tokens_cache_read"] += int(m.get("tokens_cache_read") or 0)
                e["tokens_cache_write"] += int(m.get("tokens_cache_write") or 0)
                e["api_calls"] += int(m.get("api_calls") or 0)
                e["errors"] += int(m.get("errors") or 0)
                e["errors_4xx"] += int(m.get("errors_4xx") or 0)
                e["errors_5xx"] += int(m.get("errors_5xx") or 0)
                e["rate_limited"] += int(m.get("rate_limited") or 0)
                e["outages"] += int(m.get("outages") or 0)
                e["free_calls"] += int(m.get("free_calls") or 0)
                e["_lat_sum"] += float(m.get("avg_latency") or 0.0) * (int(m.get("api_calls") or 0) or 1)
                e["_lat_count"] += int(m.get("api_calls") or 0) or 1
                e["_lat_vals"].extend(m.get("_lat_vals") or [])
                tp_weight = int(m.get("_tp_count") or m.get("api_calls") or 0) or 1
                e["_tp_sum"] += float(m.get("throughput_tok_s") or 0.0) * tp_weight
                e["_tp_count"] += tp_weight
                e["_prompt_sum"] += int(m.get("avg_prompt_tokens") or 0) * (int(m.get("api_calls") or 0) or 1)
                e["_msgs_sum"] += int(m.get("avg_request_msgs") or 0) * (int(m.get("api_calls") or 0) or 1)
                e["_slow_sum"] += float(m.get("slow_rate") or 0.0) * (int(m.get("measurable") or 0) or 0)
                e["_meas_sum"] += int(m.get("measurable") or 0)
        for e in merged_models.values():
            e["cost"] = round(e["cost"], 4)
            for k in COST_PARTS:
                e[k] = round(e[k], 6)
            e["actual_cost"] = round(e["actual_cost"], 4)
            e["estimated_cost"] = round(e["estimated_cost"], 4)
            tp_c = e.pop("_tp_count")
            tp_sum = e.pop("_tp_sum")
            lat_c = e.pop("_lat_count")
            lat_sum = e.pop("_lat_sum")
            lat_vals = e.pop("_lat_vals")
            prompt_sum = e.pop("_prompt_sum")
            msgs_sum = e.pop("_msgs_sum")
            e["throughput_tok_s"] = round(tp_sum / tp_c, 4) if tp_c > 0 else 0.0
            e["avg_latency"] = round(lat_sum / lat_c, 4) if lat_c > 0 else 0.0
            e["p95_latency"] = round(_percentile(sorted(lat_vals), 0.95), 4) if lat_vals else 0.0
            e["avg_prompt_tokens"] = round(prompt_sum / lat_c, 4) if lat_c > 0 else 0.0
            e["avg_request_msgs"] = round(msgs_sum / lat_c, 4) if lat_c > 0 else 0.0
            _meas_sum = e.pop("_meas_sum")
            _slow_sum = e.pop("_slow_sum")
            e["measurable"] = _meas_sum
            e["slow_rate"] = round(_slow_sum / _meas_sum, 4) if _meas_sum > 0 else 0.0

        # Bucket-level accumulators (weights by bucket latency_count)
        lat_count = sum(int(d.get("latency_count") or d.get("api_calls") or 0) for d in chunk)
        tp_count = sum(int(d.get("throughput_count") or 0) for d in chunk)
        lat_sum = sum(float(d.get("latency_sum_s") or 0.0) for d in chunk)
        tp_sum = sum(float(d.get("throughput_sum_tok_s") or 0.0) for d in chunk)
        prompt_sum = sum(
            float(d.get("avg_prompt_tokens") or 0.0) * (int(d.get("latency_count") or d.get("api_calls") or 0) or 1)
            for d in chunk
        )
        msgs_sum = sum(
            float(d.get("avg_request_msgs") or 0.0) * (int(d.get("latency_count") or d.get("api_calls") or 0) or 1)
            for d in chunk
        )

        out.append({
            "ts": chunk[0]["ts"],
            "cost": round(sum(float(d.get("cost") or 0.0) for d in chunk), 4),
            **{k: round(sum(float(d.get(k) or 0.0) for d in chunk), 6) for k in COST_PARTS},
            "actual_cost": round(sum(float(d.get("actual_cost") or 0.0) for d in chunk), 4),
            "estimated_cost": round(sum(float(d.get("estimated_cost") or 0.0) for d in chunk), 4),
            "actual_calls": sum(int(d.get("actual_calls") or 0) for d in chunk),
            "estimated_calls": sum(int(d.get("estimated_calls") or 0) for d in chunk),
            "unpriced_calls": sum(int(d.get("unpriced_calls") or 0) for d in chunk),
            "tokens_in": sum(int(d.get("tokens_in") or 0) for d in chunk),
            "tokens_out": sum(int(d.get("tokens_out") or 0) for d in chunk),
            "tokens_cache_hit": sum(int(d.get("tokens_cache_hit") or 0) for d in chunk),
            "tokens_reasoning": sum(int(d.get("tokens_reasoning") or 0) for d in chunk),
            "tokens_cache_read": sum(int(d.get("tokens_cache_read") or 0) for d in chunk),
            "tokens_cache_write": sum(int(d.get("tokens_cache_write") or 0) for d in chunk),
            "api_calls": sum(int(d.get("api_calls") or 0) for d in chunk),
            "errors": sum(int(d.get("errors") or 0) for d in chunk),
            "errors_4xx": sum(int(d.get("errors_4xx") or 0) for d in chunk),
            "errors_5xx": sum(int(d.get("errors_5xx") or 0) for d in chunk),
            "rate_limited": sum(int(d.get("rate_limited") or 0) for d in chunk),
            "outages": sum(int(d.get("outages") or 0) for d in chunk),
            "free_calls": sum(int(d.get("free_calls") or 0) for d in chunk),
            "avg_latency": round(lat_sum / lat_count, 4) if lat_count > 0 else 0.0,
            "latency_sum_s": round(lat_sum, 4),
            "latency_count": lat_count,
            "throughput_tok_s": round(tp_sum / tp_count, 4) if tp_count > 0 else 0.0,
            "throughput_sum_tok_s": round(tp_sum, 4),
            "throughput_count": tp_count,
            "avg_prompt_tokens": round(prompt_sum / lat_count, 4) if lat_count > 0 else 0.0,
            "avg_request_msgs": round(msgs_sum / lat_count, 4) if lat_count > 0 else 0.0,
            "models": sorted(merged_models.values(), key=lambda e: (-e["cost"], e["name"])),
        })
    return out


def _resample_slim_daily(rows: list[dict], target_max: int) -> list[dict]:
    """Same grouping as ``_resample_daily`` for the slim reference timeline (only ``ts``,
    ``cost`` and ``api_calls`` per bucket, see ``aggregator._previous_daily_slim``): merged
    groups keep those three fields instead of the full zero-filled bucket shape."""
    n = len(rows)
    if n <= target_max:
        return rows
    size = _group_size(n, target_max)
    out: list[dict] = []
    for i in range(0, n, size):
        chunk = rows[i:i + size]
        out.append({
            "ts": chunk[0]["ts"],
            "cost": round(sum(float(d.get("cost") or 0.0) for d in chunk), 4),
            "api_calls": sum(int(d.get("api_calls") or 0) for d in chunk),
        })
    return out


def _cap_sparklines(sparklines: dict) -> dict:
    """Cap every sparkline series at config.MAX_POINTS['sparklines'] (12)."""
    limit = MAX_POINTS["sparklines"]
    return {k: list(v)[:limit] for k, v in sparklines.items()}


def _normalize(aggregated: dict) -> tuple[dict, dict]:
    """Return (periods_dict, meta_dict) accepting both aggregator shapes.

    - ``agg.bucket(records)`` / ``compute_buckets(...)``: the bare
      {period_name: period_data} dict.
    - the server's wrapped form: {'periods': {...}, 'meta': {...}}.
    """
    if isinstance(aggregated.get("periods"), dict):
        return aggregated["periods"], aggregated.get("meta", {})
    return aggregated, {}


def _total_records(periods: dict, meta: dict) -> int:
    """Total records seen: prefer an explicit meta value, else derive the
    widest period's api_calls (month covers the most records)."""
    explicit = meta.get("total_records")
    if explicit is not None:
        return int(explicit)
    return max(
        (p.get("totals", {}).get("api_calls", 0) for p in periods.values()),
        default=0,
    )


def _sources(models: list[dict]) -> list[str]:
    """Distinct record sources, always including 'mitm' (never empty)."""
    return sorted({m.get("source", "mitm") for m in models} | {"mitm"})


_EMPTY_ERROR_BREAKDOWN = {
    "by_status": {}, "by_status_class": {"4xx": 0, "5xx": 0},
    "by_provider": {}, "by_provider_status": {}, "by_app": {},
    "top_provider_app": [], "reliability": {},
}


def _error_breakdown_of(pd: dict) -> dict:
    """Period error_breakdown with the full key set (missing keys zero-filled)."""
    eb = pd.get("error_breakdown") or {}
    out = {k: eb.get(k, v) for k, v in _EMPTY_ERROR_BREAKDOWN.items()}
    # ensure the status-class map always carries both buckets
    sc = out["by_status_class"] or {}
    out["by_status_class"] = {k: sc.get(k, 0) for k in ("4xx", "5xx")}
    return out


def to_api_response(aggregated: dict, period: str = "day", granularity: str | None = None) -> dict:
    """Return the full API response dict in the documented shape.

    Args:
        aggregated: output of ``aggregator.Aggregator.bucket()`` /
            ``compute_buckets()`` ({period: {...}}), or the server's
            ``{'periods': {...}, 'meta': {...}}``.
        period: requested period — its data is lifted to the top-level
            ``models`` / ``providers`` / ``kpi_sparklines`` /
            ``previous_period`` keys. Unknown periods fall back to "day".

    Response shape: periods dict contains ONLY the requested period
    as a single key: {"periods": {<period>: {...}}}. This reduces payload
    size by ~4-5x by omitting the 4 unused periods' data.

    Every period's daily[] timeline is resampled to
    ``MAX_POINTS['model_stacked']`` (200) and sparklines are capped at 12.
    """
    periods, meta = _normalize(aggregated)
    if period not in periods:
        period = "day"
    selected = periods.get(period, {})
    if granularity is None:
        granularity = selected.get("granularity") or meta.get("granularity")

    daily_cap = MAX_POINTS["model_stacked"]
    # Only include the requested period in the response
    pd = periods.get(period, {})
    periods_out: dict[str, dict] = {
        period: {
            "totals": pd.get("totals", {}),
            "daily": _resample_daily(pd.get("daily", []), daily_cap),
            # The reference timeline is slim (burn-up chart: ts, cost, api_calls).
            "previous_daily": _resample_slim_daily(pd.get("previous_daily", []), daily_cap),
            "models": pd.get("models", []),
            "providers": pd.get("providers", {}),
            "request_matrix": pd.get("request_matrix", []),
            "top_requests": pd.get("top_requests", []),
            "apps": pd.get("apps", {}),
            "error_breakdown": _error_breakdown_of(pd),
            "sparklines": _cap_sparklines(pd.get("sparklines", {})),
            "previous_period": pd.get("previous_period", {}),
            "activity_heatmap": pd.get("activity_heatmap", [[0] * 24 for _ in range(7)]),
            # _compute_period always emits both tables; they are absent only when the
            # requested period itself is missing from *aggregated* (pd == {}).
            **({"series": _resample_table(pd["series"], [d["ts"] for d in pd.get("daily", [])], daily_cap)}
               if "series" in pd else {}),
            **({"rates": _resample_rates(pd["rates"], [d["ts"] for d in pd.get("daily", [])], daily_cap)}
               if "rates" in pd else {}),
            **({"stops": pd["stops"]} if "stops" in pd else {}),
        }
    }

    return {
        "meta": {
            "timezone": TIMEZONE,
            "total_records": _total_records(periods, meta),
            "sources": _sources(selected.get("models", [])),
            "period": period,
            "version": __version__,
            **({"granularity": granularity} if granularity is not None else {}),
            **{k: meta[k] for k in ("offset", "window_start", "window_end") if k in meta},
        },
        "periods": periods_out,
        "providers": selected.get("providers", {}),
        "top_requests": selected.get("top_requests", []),
        "kpi_sparklines": _cap_sparklines(selected.get("sparklines", {})),
        "error_breakdown": _error_breakdown_of(selected),
        "previous_period": selected.get("previous_period", {}),
    }


def to_cli(aggregated: dict, period: str = "day") -> dict:
    """Prepare CLI rendering data (Rich tables + text sparklines).

    Mirrors hermes-analytics present_cli() but reads directly from the MITM
    aggregator's per-period shape. The returned dict is data only — the CLI
    module turns it into Rich renderables:

        {
            "kpis": {"spent", "requests", "tokens", "cache_hit"},
            "time_chart": [(label, cost), ...],   # capped at cli_timechart
            "model_costs": [{"name", "cost", "pct"}, ...],
            "model_requests": [{"name", "api_calls", "pct"}, ...],
            "key_costs": [{"api_key", "cost", "requests"}, ...],  # top 10, "--" = unattributed
            "token_extras": {"reasoning", "cache_read", "cache_write"},
        }
    """
    periods, _ = _normalize(aggregated)
    if period not in periods:
        period = "day"
    pd = periods.get(period, {})

    totals = pd.get("totals", {})
    daily = pd.get("daily", [])
    models = pd.get("models", [])

    # Time chart capped at MAX_POINTS["cli_timechart"] (80)
    limit = MAX_POINTS["cli_timechart"]
    n = len(daily)
    step = max(1, math.ceil(n / limit)) if n else 1
    time_chart = [
        (d["ts"], round(float(d.get("cost") or 0.0), 4))
        for d in daily[::step][:limit]
    ]

    max_cost = max((float(m.get("cost") or 0.0) for m in models), default=1.0) or 1.0
    max_req = max((int(m.get("api_calls") or 0) for m in models), default=1) or 1
    model_costs = [
        {
            "name": m["name"],
            "cost": round(float(m.get("cost") or 0.0), 4),
            "pct": (float(m.get("cost") or 0.0) / max_cost) if max_cost else 0.0,
        }
        for m in models
    ]
    model_requests = [
        {
            "name": m["name"],
            "api_calls": int(m.get("api_calls") or 0),
            "pct": (int(m.get("api_calls") or 0) / max_req) if max_req else 0.0,
        }
        for m in models
    ]

    tokens_in = int(totals.get("tokens_in") or 0)
    tokens_out = int(totals.get("tokens_out") or 0)
    cache_hit = int(totals.get("tokens_cache_hit") or 0)
    cache_read = int(totals.get("tokens_cache_read") or 0)
    cache_write = int(totals.get("tokens_cache_write") or 0)
    # read + hit: the parser collapses the addon's duplicate roll-up, so summing
    # the two is exact (picking one drops every OpenAI-style cache hit).
    _cached = cache_read + cache_hit
    _denom = tokens_in + cache_read + cache_write
    cache_hit_rate = min(max(_cached / _denom if _denom > 0 else 0.0, 0.0), 1.0)

    kpis = {
        "spent": round(float(totals.get("cost") or 0.0), 4),
        "requests": int(totals.get("api_calls") or 0),
        "tokens": tokens_in + tokens_out,
        "cache_hit": round(cache_hit_rate * 100, 1),
    }

    # Per-key cost view: roll the request_matrix cube up by api_key.
    # "--" rows are pre-fingerprint calls without auth — still shown so
    # unattributed spend stays visible instead of vanishing.
    by_key: dict[str, dict] = {}
    for row in pd.get("request_matrix", []):
        k = row.get("api_key") or "--"
        e = by_key.setdefault(k, {"api_key": k, "cost": 0.0, "requests": 0})
        e["cost"] = round(e["cost"] + float(row.get("cost") or 0.0), 4)
        e["requests"] += int(row.get("requests") or 0)
    key_costs = sorted(by_key.values(), key=lambda e: (-e["cost"], -e["requests"], e["api_key"]))[:10]

    return {
        "kpis": kpis,
        "time_chart": time_chart,
        "model_costs": model_costs,
        "model_requests": model_requests,
        "key_costs": key_costs,
        "token_extras": {
            "reasoning": int(totals.get("tokens_reasoning") or 0),
            "cache_read": int(totals.get("tokens_cache_read") or 0),
            "cache_write": int(totals.get("tokens_cache_write") or 0),
        },
    }
