"""SQLite request index: one row per request, rebuildable from the JSONL logs.

The JSONL logs stay the source of truth; this file is an index that can be deleted and rebuilt. Price history and
overrides stay in JSON. Stdlib only; imports nothing from aggregator, server, presenter or parser.

Thread rule: one shared connection (``check_same_thread=False``), used only while holding ``server._STATE_LOCK``,
which already serialises every ``/api/*`` request. Never use it from another thread without that lock.

Fork rule: nothing is opened at import; ``connect()`` is lazy. No connection may be opened before
``parser_mitm.parse_many`` forks its workers (a forked SQLite handle is unsafe); call ``close()`` first if unsure.

Order rule: float sums depend on order, so rows must be read back ordered by (ts_epoch, day, seq), never rowid
(``seq`` = position of the record among its day's records, not a physical line number).

Migrations: ``_MIGRATIONS[n]`` upgrades schema n-1 to n; ``connect()`` applies the missing ones, each in a
transaction that also bumps ``schema_version``, so replaying is a no-op. ``meta.parser_version`` is owned by
``store.py`` (the constant lives in ``parser_mitm``, which this module must not import).
"""
from __future__ import annotations

import os
import sqlite3
import time
from typing import Callable

from monitok import config

DB_FILE = config.DB_FILE

_conn: sqlite3.Connection | None = None


def _v1(conn: sqlite3.Connection) -> None:
    conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")


def _v2(conn: sqlite3.Connection) -> None:
    """Request index (see ``store.py``): one row per parsed record, plus one cursor row per log day.

    Columns mirror the parser record. Cost columns carry no declared type, so an int stays an int and a float a
    float (a REAL or NUMERIC column would convert). ``limits`` / ``extra`` are JSON text, NULL when absent.
    """
    conn.execute("""CREATE TABLE records (
        day TEXT NOT NULL, seq INTEGER NOT NULL, ts TEXT NOT NULL, ts_epoch REAL NOT NULL,
        model TEXT NOT NULL, provider TEXT NOT NULL, source TEXT NOT NULL, status INTEGER NOT NULL, app TEXT NOT NULL,
        tokens_in INTEGER NOT NULL, tokens_out INTEGER NOT NULL, tokens_cache_hit INTEGER NOT NULL,
        tokens_reasoning INTEGER NOT NULL, reasoning_reported INTEGER NOT NULL, tokens_cache_read INTEGER NOT NULL,
        tokens_cache_write INTEGER NOT NULL, key_fp TEXT, cost, cost_in, cost_out, cost_cache_read, cost_cache_write,
        cost_unsplit, price_label TEXT NOT NULL, latency_s REAL NOT NULL, request_msgs INTEGER NOT NULL,
        session_id TEXT NOT NULL, limits TEXT, extra TEXT,
        PRIMARY KEY (day, seq))""")
    conn.execute("CREATE INDEX records_order ON records (ts_epoch, day, seq)")
    conn.execute("""CREATE TABLE days (
        day TEXT PRIMARY KEY, byte_offset INTEGER NOT NULL, size INTEGER NOT NULL, mtime REAL NOT NULL,
        gz INTEGER NOT NULL, fp TEXT NOT NULL)""")


def _v3(conn: sqlite3.Connection) -> None:
    """Price fingerprints (``store.reprice_changed``): one row per (provider, model) with the
    ``pricing.price_fingerprint`` its stored costs were last priced with. The index on the pair keeps the
    ``DISTINCT`` of every check and the per-pair re-pricing reads off the table scan."""
    conn.execute("CREATE TABLE price_fp (provider TEXT NOT NULL, model TEXT NOT NULL, fp TEXT NOT NULL, "
                 "PRIMARY KEY (provider, model))")
    conn.execute("CREATE INDEX records_pair ON records (provider, model)")


def _v4(conn: sqlite3.Connection) -> None:
    """``records.cost_embedded``: the line's legacy embedded charge (capture ``total_cost_usd``), NULL
    when none, so a re-price gives it back as ``parse`` does. Rows indexed before have NULL; the parser
    version bump that came with it rebuilds them."""
    conn.execute("ALTER TABLE records ADD COLUMN cost_embedded")


def _v5(conn: sqlite3.Connection) -> None:
    """Request facts (``parser_mitm.RAW_FACTS``): the synthetic per-call hash that was ``session_id`` becomes
    ``call_hash``; ``session_id`` is now the client session (NULL when unknown), next to the other optional
    facts and the two derived ones (``reasoning_level``, ``stop_class``). Rows indexed before have NULL; the
    parser version bump that came with it rebuilds them."""
    conn.execute("ALTER TABLE records RENAME COLUMN session_id TO call_hash")
    for col, typ in (("session_id", "TEXT"), ("session_src", "TEXT"), ("cache_write_5m", "INTEGER"),
                     ("cache_write_1h", "INTEGER"), ("reasoning", "TEXT"), ("reasoning_level", "TEXT"),
                     ("stop_reason", "TEXT"), ("stop_class", "TEXT"), ("error_type", "TEXT")):
        conn.execute(f"ALTER TABLE records ADD COLUMN {col} {typ}")


_MIGRATIONS: list[Callable[[sqlite3.Connection], None]] = [_v1, _v2, _v3, _v4, _v5]
SCHEMA_VERSION = len(_MIGRATIONS)


def get_meta(conn: sqlite3.Connection, key: str) -> str | None:
    try:
        row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    except sqlite3.OperationalError:
        return None
    return row[0] if row else None


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute("INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                 (key, str(value)))


def schema_version(conn: sqlite3.Connection) -> int:
    return int(get_meta(conn, "schema_version") or 0)


def migrate(conn: sqlite3.Connection) -> int:
    """Apply missing migrations; return how many ran (0 = already current).

    Each step re-reads the version under ``BEGIN IMMEDIATE``, so a process opening the same file at the same
    time skips the steps the other one already applied."""
    ran = 0
    for version in range(schema_version(conn) + 1, SCHEMA_VERSION + 1):
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            if schema_version(conn) >= version:
                continue
            _MIGRATIONS[version - 1](conn)
            set_meta(conn, "schema_version", str(version))
        ran += 1
    return ran


#: Seconds a write waits for another process's lock (busy_timeout) before failing.
BUSY_TIMEOUT_S = 10.0


def _set_wal(conn: sqlite3.Connection) -> None:
    """Switch the file to WAL. The pragma ignores busy_timeout while another process writes, so retry it
    for up to BUSY_TIMEOUT_S; a file already in WAL needs no switch."""
    deadline = time.monotonic() + BUSY_TIMEOUT_S
    while True:
        try:
            if conn.execute("PRAGMA journal_mode").fetchone()[0].lower() != "wal":
                conn.execute("PRAGMA journal_mode=WAL")
            return
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc) or time.monotonic() > deadline:
                raise
            time.sleep(0.05)


def connect() -> sqlite3.Connection:
    """Return the shared connection, opening and migrating it on first use."""
    global _conn
    if _conn is None:
        parent = os.path.dirname(DB_FILE)
        if parent:
            os.makedirs(parent, exist_ok=True)
        conn = sqlite3.connect(DB_FILE, check_same_thread=False, timeout=BUSY_TIMEOUT_S)
        _set_wal(conn)
        conn.execute("PRAGMA synchronous=NORMAL")
        migrate(conn)
        _conn = conn
    return _conn


def close() -> None:
    """Close the shared connection (tests, or before forking)."""
    global _conn
    if _conn is not None:
        _conn.close()
        _conn = None
