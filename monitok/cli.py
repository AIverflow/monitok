"""Rich CLI for Monitok.

Adapted from hermes-analytics hermes_analytics_cli.py
and the live-polling pattern of the older usage script, but
kept simpler: no interactive keys — ``--live`` refreshes every
``config.REFRESH_SECONDS`` (30 s) for a fixed duration and Ctrl+C exits.

Usage::

    python -m monitok cli --period day          # one-shot Rich dashboard
    python -m monitok cli --period day --live 1h  # live, 30 s refresh
    python -m monitok cli --period day --json    # API JSON to stdout

Pipeline: read ``config.LOG_DIR/<YYYY-MM-DD>.jsonl`` files via
``parser_mitm.parse`` (per-file byte cursors), aggregate via
``aggregator.Aggregator`` (incremental store), format via ``presenter``
(``to_cli`` for Rich rendering, ``to_api_response`` for --json).
"""

from __future__ import annotations

import argparse
import json
import logging
import shutil
import sys
import time
import urllib.request
from datetime import datetime, timezone
from typing import Any

from rich import box
from rich.console import Console, Group
from rich.live import Live
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from monitok import config
from monitok.aggregator import Aggregator
from monitok.logfiles import list_logs
from monitok.parser_mitm import parse
from monitok.presenter import to_api_response, to_cli

logger = logging.getLogger(__name__)

#: Resolved at import time; env vars (and monkeypatch in tests) isolate from
#: the real store — same convention as server.py.
LOG_DIR = config.LOG_DIR

#: Compact text-sparkline levels, lowest to highest (▁▂▃▄▅▆▇█).
_SPARK_CHARS = "\u2581\u2582\u2583\u2584\u2585\u2586\u2587\u2588"


# ── duration ──────────────────────────────────────────────────────────
def parse_window(s: str) -> int:
    """Parse a ``--live`` duration (``1h``, ``30m``, ``2d``, ``90s``) into seconds.

    Raises:
        argparse.ArgumentTypeError: unparseable or non-positive duration.
    """
    text = s.strip().lower()
    try:
        n = int(text[:-1])
        unit = text[-1]
    except (ValueError, IndexError) as exc:
        raise argparse.ArgumentTypeError(
            f"bad duration: {s!r} (use e.g. 1h, 30m, 2d)"
        ) from exc
    mult = {"h": 3600, "m": 60, "d": 86400, "s": 1}.get(unit)
    if not mult or n <= 0:
        raise argparse.ArgumentTypeError(f"bad duration: {s!r} (use e.g. 1h, 30m, 2d)")
    return n * mult


# ── log ingestion ─────────────────────────────────────────────────────
def log_files(log_dir: str) -> list[str]:
    """Sorted list of capture log paths (``*.jsonl``, or ``.jsonl.gz`` once compressed) under *log_dir*."""
    return list_logs(log_dir)


def collect_records(log_dir: str, cursors: dict[str, int]) -> tuple[list[dict], dict[str, int]]:
    """Parse only newly appended lines of every log file since its cursor.

    Files not in *cursors* start at byte offset 0 (a new day's file is read
    in full on first sight — the parser's per-file cursor pattern). Returns
    ``(new_records, updated_cursors)``. A missing directory yields no
    records and leaves the cursors map untouched.
    """
    records: list[dict] = []
    for path in log_files(log_dir):
        recs, new_cursor = parse(path, cursors.get(path, 0))
        if recs:
            records.extend(recs)
        cursors[path] = new_cursor
    return records, cursors


def load_and_aggregate(
    log_dir: str, cursors: dict[str, int], aggregator: Aggregator
) -> tuple[dict, dict[str, int]]:
    """Ingest new log lines into *aggregator* and recompute all periods.

    Returns ``(aggregated, updated_cursors)`` where *aggregated* is the bare
    ``{period: {...}}`` dict from ``Aggregator.bucket()`` — the shape the
    presenter accepts. ``bucket()`` with an empty record list recomputes
    without extending, so idle refreshes still advance the timelines.
    """
    records, cursors = collect_records(log_dir, cursors)
    return aggregator.bucket(records), cursors


# ── rendering ─────────────────────────────────────────────────────────
def render_sparkline(values: list[float]) -> str:
    """Compact text sparkline using 8 block levels (▁▂▃▄▅▆▇█).

    Each value maps to a level proportional to the series max; an all-zero
    series renders flat, an empty series renders ``(no data)``.
    """
    if not values:
        return "(no data)"
    vmax = max(values)
    if vmax <= 0:
        return _SPARK_CHARS[0] * len(values)
    return "".join(_SPARK_CHARS[min(7, int(v / vmax * 8))] for v in values)


def render_line_chart(points: list[tuple[str, float]], width: int = 70, height: int = 6) -> str:
    """Render a time-based cost chart with ASCII line characters.

    ``points`` is ``[(timestamp_label, cost_value), ...]`` (from
    ``presenter.to_cli``'s ``time_chart``). Returns a multi-line string with
    a $-labelled y axis, a ``┤``-grid, the line drawn with ``/`` (rising),
    ``\\`` (falling) and ``-`` (level), and a labelled x axis.
    """
    if not points or len(points) < 2:
        return "(not enough data)"

    values = [v for _, v in points]
    labels = [label for label, _ in points]
    max_val = max(values) if max(values) > 0 else 1.0
    min_val = min(values)
    val_range = max_val - min_val if max_val > min_val else max_val or 1.0

    chart_width = max(2, width - 10)
    chart_height = max(2, height - 1)
    grid = [[" " for _ in range(chart_width)] for _ in range(chart_height)]

    # Interpolate the line's row at every column
    ys: list[int] = []
    for col in range(chart_width):
        ratio = col / max(chart_width - 1, 1)
        exact = ratio * (len(values) - 1)
        idx = int(exact)
        frac = exact - idx
        if idx >= len(values) - 1:
            v = values[-1]
        else:
            v = values[idx] + (values[idx + 1] - values[idx]) * frac
        row = int((max_val - v) / val_range * (chart_height - 1))
        ys.append(max(0, min(chart_height - 1, row)))

    for col in range(chart_width):
        y = ys[col]
        if col == 0:
            grid[y][col] = "/" if ys[1] < y else ("\\" if ys[1] > y else "-")
        else:
            grid[y][col] = "/" if y < ys[col - 1] else ("\\" if y > ys[col - 1] else "-")

    lines: list[str] = []
    for row_idx in range(chart_height):
        y_label = f"${max_val - (val_range * row_idx / max(chart_height - 1, 1)):.4f}".rjust(9)
        lines.append(y_label + "\u2524" + "".join(grid[row_idx]))

    num_ticks = min(6, len(labels))
    ticks: list[str] = []
    for i in range(num_ticks):
        idx = int(i * (len(labels) - 1) / max(num_ticks - 1, 1))
        ticks.append(labels[idx][-5:])
    lines.append(" " * 10 + "\u2514" + "\u2500" * chart_width)
    lines.append(" " * 10 + " ".join(ticks).center(chart_width))
    return "\n".join(lines)


def _fmt_tokens(n: int) -> str:
    """Compact token count: 1.5M / 2.3K / 900."""
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}K"
    return str(n)


def build_model_table(cli_data: dict) -> Table:
    """Rich table of per-model cost share + request volume."""
    table = Table(title="Models by cost", box=box.ROUNDED, header_style="bold cyan")
    table.add_column("Model")
    table.add_column("Cost ($)", justify="right")
    table.add_column("Share", justify="right")
    table.add_column("Requests", justify="right")
    req_by_name = {r["name"]: r["api_calls"] for r in cli_data.get("model_requests", [])}
    for m in cli_data.get("model_costs", []):
        table.add_row(
            m["name"],
            f"${m['cost']:.4f}",
            f"{m['pct'] * 100:.0f}%",
            str(req_by_name.get(m["name"], 0)),
        )
    return table


def build_top_keys_table(cli_data: dict) -> Table:
    """Rich table of per-API-key cost + request volume (top 10).

    ``"--"`` rows are pre-fingerprint calls without auth — always kept
    visible so unattributed spend never vanishes.
    """
    table = Table(title="Top API keys", box=box.ROUNDED, header_style="bold cyan")
    table.add_column("API Key")
    table.add_column("Cost ($)", justify="right")
    table.add_column("Requests", justify="right")
    for e in cli_data.get("key_costs", []):
        table.add_row(
            str(e.get("api_key") or "--"),
            f"${float(e.get('cost') or 0.0):.4f}",
            str(int(e.get("requests") or 0)),
        )
    return table


def render_token_extras_panel(token_extras: dict) -> Panel:
    """Panel of reasoning / cache read / cache write token totals."""
    extras = token_extras or {}
    lines = [
        f"[dim]reasoning:[/] {_fmt_tokens(int(extras.get('reasoning') or 0))}",
        f"[dim]cache read:[/] {_fmt_tokens(int(extras.get('cache_read') or 0))}",
        f"[dim]cache write:[/] {_fmt_tokens(int(extras.get('cache_write') or 0))}",
    ]
    return Panel(
        "\n".join(lines),
        title="Token extras",
        box=box.ROUNDED,
    )


def _app_color(app: str) -> str:
    """Deterministic palette color for an app name (mirrors model coloring)."""
    if not app or app == "unknown":
        return config.DEFAULT_COLOR
    return config.COLOR_PALETTE[config.color_index(app)]


def _provider_color(name: str) -> str:
    """Provider display color with palette fallback."""
    if name in config.PROVIDER_COLORS:
        return config.PROVIDER_COLORS[name]
    return config.COLOR_PALETTE[config.color_index(name)]


def build_app_audit_table(aggregated: dict, period: str, records: list[dict] | None = None) -> Table:
    """Rich table: per-app usage audit (who is calling LLMs).

    *records* defaults to the aggregator module store (server pattern);
    the CLI passes its own ``Aggregator`` instance's store, which the
    module store never sees.
    """
    from monitok.aggregator import _parse_ts, _compute_totals, _records, PERIOD_BUCKETS
    from datetime import timedelta

    p = PERIOD_BUCKETS.get(period, PERIOD_BUCKETS["day"])
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    if "days" in p:
        start = now - timedelta(days=p["days"])
    else:
        start = now - timedelta(hours=p["hours"])
    all_recs = _records if records is None else records
    period_recs = [r for r in all_recs if _parse_ts(r["ts"]) >= start]

    by_app: dict[str, list[dict]] = {}
    for r in period_recs:
        by_app.setdefault(r.get("app") or "unknown", []).append(r)

    table = Table(title="App Audit — who is calling LLMs", box=box.ROUNDED, header_style="bold cyan")
    table.add_column("App")
    table.add_column("Calls", justify="right")
    table.add_column("Cost", justify="right")
    table.add_column("Tokens In", justify="right")
    table.add_column("Tokens Out", justify="right")
    table.add_column("Errors", justify="right")
    table.add_column("Avg Latency", justify="right")
    table.add_column("Providers")

    for app, recs in sorted(by_app.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        totals = _compute_totals(recs)
        providers = {}
        for r in recs:
            p_name = r.get("provider") or "unknown"
            providers[p_name] = providers.get(p_name, 0) + 1
        prov_str = " ".join(
            f"[{_provider_color(p)}]{p}[/]({n})"
            for p, n in sorted(providers.items(), key=lambda kv: -kv[1])
        )
        app_cell = "[dim]unknown[/]" if app == "unknown" else f"[{_app_color(app)}]{app}[/]"
        errors_cell = f"[red]{totals['errors']}[/]" if totals["errors"] else ""
        table.add_row(
            app_cell,
            str(totals["api_calls"]),
            f"${totals['cost']:.4f}",
            str(totals["tokens_in"]),
            str(totals["tokens_out"]),
            errors_cell,
            f"{totals['avg_latency']:.1f}s" if totals["avg_latency"] else "—",
            prov_str,
        )
    return table


def render_sparkline_panel(sparklines: dict) -> Panel:
    """Panel of the four KPI sparkline series (cost/requests/tokens/cache_rate)."""
    lines = [
        f"[dim]{label}:[/] {render_sparkline(list(sparklines.get(label, [])))}"
        for label in ("cost", "requests", "tokens", "cache_rate")
    ]
    return Panel(
        "\n".join(lines) or "[dim](no data)[/]",
        title="KPI sparklines",
        box=box.ROUNDED,
    )


def render_dashboard(aggregated: dict, period: str, status: str = "", term_w: int | None = None,
                     records: list[dict] | None = None) -> Group:
    """Build the full Rich dashboard renderable from an aggregator result.

    Uses ``presenter.to_cli`` for KPIs / time chart / model bars and
    ``presenter.to_api_response`` for the KPI sparklines (both accept the
    bare ``{period: {...}}`` aggregator shape). Empty input renders a safe
    zeroed dashboard.
    """
    cli_data = to_cli(aggregated, period)
    api = to_api_response(aggregated, period)

    if term_w is None:
        term_w = shutil.get_terminal_size().columns or 80
    chart_w = max(60, term_w - 10)

    header = Text(f"Monitok — {period}", style="bold cyan")
    if status:
        header.append(f"  ({status})", style="dim white")

    kpis = cli_data["kpis"]
    kpi_table = Table(show_header=False, box=None, padding=(0, 2))
    for _ in range(4):
        kpi_table.add_column(justify="center")
    kpi_table.add_row(
        f"[bold green]${kpis['spent']:.4f}[/]\n[dim]spent[/]",
        f"[bold blue]{kpis['requests']}[/]\n[dim]requests[/]",
        f"[bold magenta]{_fmt_tokens(kpis['tokens'])}[/]\n[dim]tokens[/]",
        f"[bold green]{kpis['cache_hit']:.1f}%[/]\n[dim]cache hit[/]",
    )

    chart = render_line_chart(cli_data["time_chart"], width=chart_w, height=6)

    return Group(
        Panel(header, box=box.ROUNDED),
        Panel(kpi_table, box=box.ROUNDED),
        Panel(f"[bold]Cost over time[/]\n{chart}", box=box.ROUNDED),
        render_token_extras_panel(cli_data.get("token_extras", {})),
        build_model_table(cli_data),
        build_top_keys_table(cli_data),
        build_app_audit_table(aggregated, period, records),
        render_sparkline_panel(api.get("kpi_sparklines", {})),
    )


# ── live mode ─────────────────────────────────────────────────────────
def run_live(period: str, duration_s: int, refresh_s: int = config.REFRESH_SECONDS, screen: bool = True) -> int:
    """Live dashboard: re-read logs incrementally and refresh every *refresh_s*.

    Runs for *duration_s* seconds (or until Ctrl+C). The aggregator keeps an
    instance-local store; per-file byte cursors make each refresh read only
    newly appended lines.
    """
    cursors: dict[str, int] = {}
    aggregator: Aggregator = Aggregator([])
    end = time.monotonic() + duration_s
    try:
        with Live(
            render_dashboard({}, period, "starting"),
            refresh_per_second=4,
            screen=screen,
        ) as live:
            while True:
                aggregated, cursors = load_and_aggregate(LOG_DIR, cursors, aggregator)
                live.update(
                    render_dashboard(
                        aggregated,
                        period,
                        f"refresh every {refresh_s}s · Ctrl+C to quit",
                        records=aggregator._store,
                    )
                )
                remaining = end - time.monotonic()
                if remaining <= 0:
                    break
                time.sleep(min(refresh_s, remaining))
    except KeyboardInterrupt:
        print("\nbye")
    return 0


# ── status bar (Claude Code `statusLine`) ─────────────────────────────
STATUSLINE_TIMEOUT_S = 2.0
STATUSLINE_OFFLINE = "monitok: offline"


def _fmt_count(n: int) -> str:
    """Compact count: 999 -> '999', 2488 -> '2.5K', 1234567 -> '1.2M'."""
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}K"
    return str(n)


def statusline_text(totals: dict[str, Any]) -> str:
    """One status line from the day period totals of /api/mitm-dashboard."""
    cost = float(totals.get("cost") or 0.0)
    calls = int(totals.get("api_calls") or 0)
    cache = float(totals.get("cache_hit_rate") or 0.0)
    errors = int(totals.get("errors") or 0)
    return (
        f"today ${cost:.2f} · {_fmt_count(calls)} calls · "
        f"cache {round(cache * 100)}% · {errors} errors"
    )


def _fetch_day_totals() -> dict[str, Any]:
    """GET the day totals from the local dashboard, ignoring proxy env vars."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    url = f"http://127.0.0.1:{config.PORT}/api/mitm-dashboard?period=day"
    with opener.open(url, timeout=STATUSLINE_TIMEOUT_S) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return data["periods"]["day"]["totals"]


def statusline_line() -> str:
    """Return the status bar line. Never raises: any failure means offline."""
    try:
        # Claude Code pipes a JSON session blob on stdin. The summary does not
        # use it, but drain the pipe. A TTY (manual run) is not read.
        if not sys.stdin.isatty():
            sys.stdin.read()
    except (OSError, ValueError):
        pass
    try:
        return statusline_text(_fetch_day_totals())
    except Exception:
        return STATUSLINE_OFFLINE


# ── entry point ───────────────────────────────────────────────────────
def main(argv: list[str] | None = None) -> int:
    """CLI entry point: ``cli --period <p> [--live DURATION | --json | --statusline]``."""
    parser = argparse.ArgumentParser(
        prog="python -m monitok cli",
        description="Monitok: terminal view of your LLM usage",
    )
    parser.add_argument(
        "--period",
        choices=config.PERIODS,
        default="day",
        help=f"aggregation period (default: day; one of {', '.join(config.PERIODS)})",
    )
    parser.add_argument(
        "--live",
        metavar="DURATION",
        type=parse_window,
        default=None,
        help=f"live mode: refresh every {config.REFRESH_SECONDS}s for DURATION (e.g. 1h, 30m)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="print the API JSON response (presenter.to_api_response) to stdout",
    )
    parser.add_argument(
        "--statusline",
        action="store_true",
        help="print one line of today's totals for Claude Code's statusLine (never fails)",
    )
    args = parser.parse_args(argv)

    if args.statusline:
        print(statusline_line())
        return 0

    if args.live is not None:
        return run_live(args.period, args.live)

    console = Console()
    cursors: dict[str, int] = {}
    aggregator: Aggregator = Aggregator([])
    aggregated, _ = load_and_aggregate(LOG_DIR, cursors, aggregator)

    if args.json:
        resp: dict[str, Any] = to_api_response(aggregated, args.period)
        print(json.dumps(resp, indent=2, default=str))
        return 0

    console.print(render_dashboard(aggregated, args.period, records=aggregator._store))
    return 0


if __name__ == "__main__":
    sys.exit(main())
