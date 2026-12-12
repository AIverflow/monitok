"""Monitok — main entrypoint.

Full ``python -m monitok`` command dispatch, superseding the
minimal ``__main__.py`` from the first version::

    python -m monitok serve                      # start the HTTP server
    python -m monitok parse --file <path> [--limit <n>]
    python -m monitok cli ...                    # Rich CLI
    python -m monitok reindex                    # rebuild the SQLite request index from the logs
    python -m monitok reprice                    # re-price every stored request with the current prices

Pattern follows hermes-analytics ``main.py`` (sys.path
handling + argparse dispatch). The ``cli`` subcommand is intercepted BEFORE
argparse — argparse ``REMAINDER`` does not capture option-looking tokens
inside subparsers (``cli --period day`` would die on the main parser), so the
raw remainder is delegated straight to ``cli.main`` (found the hard way).

Every subcommand returns an int exit code; ``sys.exit(main())`` at the bottom
keeps codes clean (0 = ok, 2 = argparse usage error).
"""

from __future__ import annotations

import argparse
import json
import sys

from monitok import __version__


# ── subcommands ─────────────────────────────────────────────────────────
def cmd_serve() -> int:
    """Start the dashboard HTTP server (blocking, graceful SIGINT/SIGTERM)."""
    from monitok.server import start_server

    start_server()  # prints its own URL lines; server defaults 127.0.0.1:8487
    return 0


def cmd_parse(file_path: str, limit: int | None) -> int:
    """Parse a MITM JSONL log into unified records; print up to *limit*."""
    from monitok.parser_mitm import parse

    records, _cursor = parse(file_path, 0)
    for record in records[:limit] if limit is not None else records:
        print(json.dumps(record))
    return 0


def cmd_reindex() -> int:
    """Empty the SQLite request index and rebuild it from the capture logs."""
    import time

    from monitok import db, store

    t0 = time.monotonic()
    rows = store.reindex()
    print(f"reindexed {rows} records from {store.LOG_DIR} into {db.DB_FILE} in {time.monotonic() - t0:.1f}s")
    return 0


def cmd_reprice() -> int:
    """Catch the index up with the logs (rebuilt if its parser version is old), then re-price every stored
    row with the current price tables and overrides (``actual`` keeps its cost)."""
    import time

    from monitok import db, pricing, store

    t0 = time.monotonic()
    store.ingest()
    with pricing.overrides_snapshot():
        rows = store.reprice_changed(full=True)
    print(f"repriced {db.DB_FILE}: {rows} records changed in {time.monotonic() - t0:.1f}s")
    return 0


def cmd_cli(argv: list[str]) -> int:
    """Delegate the raw remainder to cli.main (Rich dashboard)."""
    from monitok.cli import main as cli_main

    return cli_main(argv)


# ── dispatch ────────────────────────────────────────────────────────────
def main(argv: list[str] | None = None) -> int:
    """Entry point: parse argv and dispatch to a subcommand."""
    argv = list(sys.argv[1:] if argv is None else argv)

    # Intercept `cli` BEFORE argparse: its options (--period, --live, ...)
    # would be rejected by the main parser (REMAINDER only swallows
    # positionals). Delegate the raw remainder.
    if argv and argv[0] == "cli":
        return cmd_cli(argv[1:])

    parser = argparse.ArgumentParser(
        prog="python -m monitok",
        description="Monitok — serve, parse, reindex, reprice, cli",
    )
    parser.add_argument("--version", action="version", version=f"monitok {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("serve", help="Start the dashboard HTTP server (port 8487)")
    p.set_defaults(func=cmd_serve)

    p = sub.add_parser("parse", help="Parse a MITM JSONL log into unified records")
    p.add_argument("--file", required=True, help="Path to a <YYYY-MM-DD>.jsonl capture log")
    p.add_argument("--limit", type=int, default=None, help="Max records to print (default: all)")
    p.set_defaults(func=cmd_parse)

    p = sub.add_parser("reindex", help="Rebuild the SQLite request index from the capture logs")
    p.set_defaults(func=cmd_reindex)

    p = sub.add_parser("reprice", help="Re-price every stored request with the current prices (actual charges keep their cost)")
    p.set_defaults(func=cmd_reprice)

    args = parser.parse_args(argv)

    if args.command == "serve":
        return cmd_serve()
    if args.command == "parse":
        return cmd_parse(args.file, args.limit)
    if args.command == "reindex":
        return cmd_reindex()
    if args.command == "reprice":
        return cmd_reprice()
    return 2


if __name__ == "__main__":
    sys.exit(main())
