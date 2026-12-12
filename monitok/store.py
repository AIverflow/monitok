"""SQLite request index: the JSONL capture logs -> table ``records`` (one row per parsed record).

The logs stay the source of truth; the index can be dropped and rebuilt (``python -m monitok reindex``).
Rows are the parser's records, unchanged: ``records_since`` gives back dicts equal to what
``parser_mitm.parse`` built (same keys, types and values). A record without ``limits`` has NULL in that
column and no key when read back. ``extra`` keeps, as JSON, the line's fields the parser does not read
(host, path, peer, method, ...), see ``parser_mitm._extra_of``; it is not part of the record. Nor is
``cost_embedded``, the line's legacy embedded charge (``total_cost_usd``), kept for re-pricing.

Order: rows are read by ``(ts_epoch, day, seq)``, never by rowid. ``seq`` is the record's position among
its day's records (0, 1, 2... in file order, no gaps; NOT the physical line number: skipped lines such as
``"model": null`` probes take no ``seq``), so a day indexed late lands in the same place as if
indexed on time, and equal timestamps keep file order (float sums depend on order).

Cursors are per DAY (table ``days``), not per path: ``<day>.jsonl`` compressed into ``<day>.jsonl.gz`` by
housekeeping keeps its state. Rules applied by ``ingest`` to each day file ``logfiles.list_logs`` returns,
with L = its uncompressed length (plain: file size; gz: decompressed size), ``byte_offset`` the stored
cursor (just past the last complete line read) and ``fp`` the stored fingerprint: sha1 of the first 4 KB
and of the last 4 KB before ``byte_offset`` of the uncompressed content (so appending never changes it,
and gzipping the same content keeps it):

- unknown day: parsed from byte 0;
- L < byte_offset, or fingerprint differs (truncated, or rewritten with other content of any length):
  the day's rows are deleted and the day is parsed again from 0;
- L == byte_offset (e.g. the same content, now gzipped): only the file facts are updated, nothing re-imported;
- L > byte_offset: parsed from byte_offset, rows appended after the day's last ``seq``;
- a day whose file is gone keeps its rows and cursor (nothing is purged from the index);
- a file that cannot be read (corrupt gzip...) is skipped with a warning, the other days go on.

Cost of the check: a plain file's fingerprint (two 4 KB reads) is checked on every ingest, even when its
size, mtime and gz flag are unchanged; a ``.gz`` is decompressed only when one of those changed (a closed
day rewritten with the same size and mtime is not seen).

A plain last line without ``\\n`` is not read (docs/capture-reference.md, "Several writers, one log"): the
cursor stays at its start and a later ingest reads it whole.

``meta.parser_version`` != ``parser_mitm.PARSER_VERSION`` (or a fresh DB) -> the index is emptied and
rebuilt. Each day is written in one transaction (its rows + its ``days`` row), so a stop mid-way leaves
whole days only.

Fork rule (``db.py``): ``parse_many`` forks; the shared connection is closed before it is called.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import logging
import os
import sqlite3
import zlib
from datetime import datetime, timezone

from monitok import autopricing, config, db, logfiles, parser_mitm, pricing
from monitok.pricing import COST_PARTS

logger = logging.getLogger(__name__)

LOG_DIR = config.LOG_DIR

#: Record fields in parser order (``limits`` is handled apart: optional key).
FIELDS = (
    "ts", "model", "provider", "source", "status", "app",
    "tokens_in", "tokens_out", "tokens_cache_hit", "tokens_reasoning", "reasoning_reported",
    "tokens_cache_read", "tokens_cache_write", "key_fp", "cost", *COST_PARTS,
    "price_label", "latency_s", "request_msgs", "call_hash",
)
#: Optional record fields (NULL column = key absent in the record), read before ``limits``.
OPTIONAL = (*parser_mitm.RAW_FACTS, "reasoning_level", "stop_class")
_COLUMNS = ("day", "seq", "ts_epoch", *FIELDS, *OPTIONAL, "limits", "extra", "cost_embedded")
_INSERT = f"INSERT INTO records ({', '.join(_COLUMNS)}) VALUES ({', '.join('?' * len(_COLUMNS))})"
_SELECT = f"SELECT {', '.join(FIELDS)}, {', '.join(OPTIONAL)}, limits FROM records"
_REASONING = FIELDS.index("reasoning_reported")


def _day_of(path: str) -> str:
    name = os.path.basename(path)
    if name.endswith(".gz"):
        name = name[:-3]
    return name[:-6] if name.endswith(".jsonl") else name


def _epoch(ts: str) -> float:
    dt = datetime.fromisoformat(ts)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _row(day: str, seq: int, r: dict, extra: dict | None) -> tuple:
    values = [r.get(f, "") if f == "call_hash" else r[f] for f in FIELDS]
    values[_REASONING] = 1 if values[_REASONING] else 0
    limits = r.get("limits")
    embedded = None
    if extra and parser_mitm.EMBEDDED_COST_KEY in extra:
        extra = dict(extra)
        embedded = extra.pop(parser_mitm.EMBEDDED_COST_KEY)
    return (day, seq, _epoch(r["ts"]), *values, *(r.get(f) for f in OPTIONAL),
            None if limits is None else json.dumps(limits),
            json.dumps(extra) if extra else None, embedded)


def _record(row: tuple) -> dict:
    r = dict(zip(FIELDS, row))
    r["reasoning_reported"] = bool(r["reasoning_reported"])
    for f, v in zip(OPTIONAL, row[len(FIELDS):]):
        if v is not None:
            r[f] = v
    if row[-1] is not None:
        r["limits"] = json.loads(row[-1])
    return r


def _records(cur: sqlite3.Cursor) -> list[dict]:
    """``_record`` over a whole cursor, inlined (the month window reads ~10^5 rows)."""
    out = []
    append, loads, fields, n = out.append, json.loads, FIELDS, len(FIELDS)
    opt = tuple(enumerate(OPTIONAL, n))
    last = n + len(OPTIONAL)
    for row in cur.fetchall():
        r = dict(zip(fields, row))
        r["reasoning_reported"] = bool(r["reasoning_reported"])
        for i, f in opt:
            if row[i] is not None:
                r[f] = row[i]
        lim = row[last]
        if lim is not None:
            r["limits"] = loads(lim)
        append(r)
    return out


_FP_BYTES = 4096


def _scan(path: str, gz: bool, off: int | None) -> tuple[int, str, int]:
    """``(L, fingerprint, end)`` of a day file: fingerprint of the uncompressed content up to *off*.

    *off* None = up to the end (then *end* = L). A ``.gz`` is decompressed once, as a stream.
    """
    if not gz:
        length = os.path.getsize(path)
        end = length if off is None else min(off, length)
        with open(path, "rb") as f:
            head = f.read(min(_FP_BYTES, end))
            f.seek(max(0, end - _FP_BYTES))
            tail = f.read(end - max(0, end - _FP_BYTES))
        return length, _fp(head, tail), end
    head, window, length = b"", b"", 0
    with gzip.open(path, "rb") as f:
        while chunk := f.read(1 << 20):
            if len(head) < _FP_BYTES:
                head += chunk[:_FP_BYTES - len(head)]
            if off is None or length < off:
                upto = len(chunk) if off is None else min(len(chunk), off - length)
                window = (window + chunk[:upto])[-_FP_BYTES:]
            length += len(chunk)
    end = length if off is None else min(off, length)
    return length, _fp(head[:end], window), end


def _fp(head: bytes, tail: bytes) -> str:
    return hashlib.sha1(head).hexdigest() + hashlib.sha1(tail).hexdigest()


def _clear(conn: sqlite3.Connection, only_if_stale: bool = False) -> None:
    """Empty the index. *only_if_stale*: inside the write lock, do nothing if another process already
    rebuilt it for this parser version."""
    global _generation
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        if only_if_stale and db.get_meta(conn, "parser_version") == str(parser_mitm.PARSER_VERSION):
            return
        conn.execute("DELETE FROM records")
        conn.execute("DELETE FROM days")
        conn.execute("DELETE FROM price_fp")
        conn.execute("DELETE FROM meta WHERE key = ?", (_META_OV_SEEN,))
        db.set_meta(conn, "parser_version", str(parser_mitm.PARSER_VERSION))
    _generation += 1


def _cursor_of(conn: sqlite3.Connection, day: str) -> tuple | None:
    """The stored (byte_offset, fp) of *day*, None when the day is not indexed."""
    return conn.execute("SELECT byte_offset, fp FROM days WHERE day = ?", (day,)).fetchone()


def _plan(conn: sqlite3.Connection, paths: list[str]) -> tuple[list[tuple], list[tuple], list[tuple]]:
    """Sort day files into (full parses, tail parses, fact-only updates); see the module rules.

    Full and tail entries end with the day's cursor as read here ((byte_offset, fp) or None); ``_write_day``
    writes only if it is still the same inside its write lock."""
    known = {d: (off, size, mtime, gz, fp) for d, off, size, mtime, gz, fp in
             conn.execute("SELECT day, byte_offset, size, mtime, gz, fp FROM days")}
    full, tail, touch = [], [], []
    for path in paths:
        day = _day_of(path)
        gz = path.endswith(".gz")
        try:
            st = os.stat(path)
        except OSError:
            continue
        facts = (st.st_size, st.st_mtime, int(gz))
        if day not in known:
            full.append((day, path, facts, False, None))
            continue
        off, size, mtime, was_gz, fp = known[day]
        same_facts = (size, mtime, was_gz) == facts
        if same_facts and gz:
            continue
        try:
            length, now_fp, _ = _scan(path, gz, off)
        except (OSError, EOFError, zlib.error) as exc:
            logger.warning("store: %s not read: %s", path, exc)
            continue
        if length < off or now_fp != fp:
            full.append((day, path, facts, True, (off, fp)))
        elif same_facts:
            continue
        elif length == off:
            touch.append((day, facts))
        else:
            tail.append((day, path, facts, off, (off, fp)))
    return full, tail, touch


def _write_day(conn: sqlite3.Connection, day: str, path: str, records: list[dict], extras: list, cursor: int,
               facts: tuple, planned: tuple | None, start_seq: int | None = None, replace: bool = False) -> bool:
    """Write one day in one ``BEGIN IMMEDIATE`` transaction; False (nothing written) when the day's cursor
    changed since *planned* was read: another process (dashboard, CLI) indexed it first, the next ingest
    resumes from its cursor."""
    global _generation
    fp = _scan(path, bool(facts[2]), cursor)[1]
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        now = _cursor_of(conn, day)
        if (tuple(now) if now else None) != planned:
            return False
        if replace:
            conn.execute("DELETE FROM records WHERE day = ?", (day,))
            start_seq = 0
        elif start_seq is None:
            start_seq = conn.execute("SELECT COALESCE(MAX(seq), -1) + 1 FROM records WHERE day = ?",
                                     (day,)).fetchone()[0]
        conn.executemany(_INSERT, (_row(day, start_seq + i, r, x)
                                   for i, (r, x) in enumerate(zip(records, extras))))
        conn.execute("INSERT INTO days (day, byte_offset, size, mtime, gz, fp) VALUES (?, ?, ?, ?, ?, ?) "
                     "ON CONFLICT(day) DO UPDATE SET byte_offset = excluded.byte_offset, size = excluded.size, "
                     "mtime = excluded.mtime, gz = excluded.gz, fp = excluded.fp", (day, cursor, *facts, fp))
    if records or replace:
        _generation += 1
    return True


_READ_ERRORS = (OSError, EOFError, zlib.error)

#: Writes made by this process (see ``generation``); ``count`` caches by generation.
_generation = 0
_dv_seen: tuple | None = None
_count_cache: tuple[int, int] | None = None


def _parse_full(paths: list[str]) -> list[tuple | None]:
    """``parse_many(paths, with_extras=True)``; on a read error, each file alone, None for the bad ones."""
    try:
        return parser_mitm.parse_many(paths, with_extras=True)
    except _READ_ERRORS:
        pass
    out: list[tuple | None] = []
    for path in paths:
        extras: list = []
        try:
            records, cursor = parser_mitm.parse(path, 0, extras)
        except _READ_ERRORS as exc:
            logger.warning("store: %s not read, day skipped: %s", path, exc)
            out.append(None)
            continue
        out.append((records, cursor, extras))
    return out


def ingest(log_dir: str | None = None, full: bool = False) -> int:
    """Catch the index up with the logs (rules in the module docstring); return the number of rows added.

    *full* (or a parser version change) empties the index first and rebuilds it.
    """
    log_dir = LOG_DIR if log_dir is None else log_dir
    conn = db.connect()
    if full:
        _clear(conn)
    elif db.get_meta(conn, "parser_version") != str(parser_mitm.PARSER_VERSION):
        _clear(conn, only_if_stale=True)
    full_days, tail_days, touch = _plan(conn, logfiles.list_logs(log_dir))
    parsed_full: list[tuple | None] = []
    if full_days:
        db.close()  # no SQLite handle across the fork in parse_many
        parsed_full = _parse_full([p for _, p, _, _, _ in full_days])
        conn = db.connect()
    added = 0
    for (day, path, facts, replace, planned), parsed in zip(full_days, parsed_full):
        if parsed is None:
            continue
        records, cursor, extras = parsed
        try:
            if not _write_day(conn, day, path, records, extras, cursor, facts, planned, start_seq=0,
                              replace=replace):
                continue
        except _READ_ERRORS as exc:
            logger.warning("store: %s not read, day skipped: %s", path, exc)
            continue
        added += len(records)
    for day, path, facts, off, planned in tail_days:
        extras: list = []
        try:
            records, cursor = parser_mitm.parse(path, off, extras)
            if not _write_day(conn, day, path, records, extras, cursor, facts, planned):
                continue
        except _READ_ERRORS as exc:
            logger.warning("store: %s not read, day skipped: %s", path, exc)
            continue
        added += len(records)
    if touch:
        with conn:
            conn.executemany("UPDATE days SET size = ?, mtime = ?, gz = ? WHERE day = ?",
                             [(*facts, day) for day, facts in touch])
    return added


def reindex(log_dir: str | None = None) -> int:
    """Empty the index and rebuild it from the logs; return the number of rows."""
    return ingest(log_dir, full=True)


def insert_records(records: list[dict], day: str | None = None) -> None:
    """Append parser records (no ``extra``) after the existing rows of their day.

    *day* defaults to each record's own UTC day (``ts[:10]``). One transaction.
    """
    global _generation
    conn = db.connect()
    next_line: dict[str, int] = {}
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        rows = []
        for r in records:
            d = day or r["ts"][:10]
            if d not in next_line:
                next_line[d] = conn.execute("SELECT COALESCE(MAX(seq), -1) + 1 FROM records WHERE day = ?",
                                            (d,)).fetchone()[0]
            rows.append(_row(d, next_line[d], r, None))
            next_line[d] += 1
        conn.executemany(_INSERT, rows)
    _generation += 1


def _as_epoch(t: datetime | float | int) -> float:
    if isinstance(t, datetime):
        return (t if t.tzinfo else t.replace(tzinfo=timezone.utc)).timestamp()
    return float(t)


def records_since(start: datetime | float, end: datetime | float | None = None) -> list[dict]:
    """Records with ``start <= ts`` (and ``ts < end``), ordered by (ts_epoch, day, seq).

    *start* / *end*: a datetime (naive = UTC) or a Unix epoch.
    """
    conn = db.connect()
    if end is None:
        cur = conn.execute(f"{_SELECT} WHERE ts_epoch >= ? ORDER BY ts_epoch, day, seq", (_as_epoch(start),))
    else:
        cur = conn.execute(f"{_SELECT} WHERE ts_epoch >= ? AND ts_epoch < ? ORDER BY ts_epoch, day, seq",
                           (_as_epoch(start), _as_epoch(end)))
    return _records(cur)


#: Row filters of ``records_where`` (SQL supersets of what their readers keep; the readers filter again).
WHERE_ACTUAL_COST = "price_label = 'actual' AND cost > 0"


def records_where(start: datetime | float, where: str, params: tuple = ()) -> list[dict]:
    """``records_since(start)`` restricted to the rows matching the SQL *where* (same order, same dicts).
    For the wide rolling reads (rate gaps, limit alerts) that need only a few rows of many days."""
    cur = db.connect().execute(f"{_SELECT} WHERE ts_epoch >= ? AND ({where}) ORDER BY ts_epoch, day, seq",
                               (_as_epoch(start), *params))
    return _records(cur)


def generation() -> int:
    """Counter that grows whenever the rows may have changed: each write of this process, and each change
    of SQLite's ``data_version`` (commits of other connections, e.g. a ``reindex`` run elsewhere) or of the
    connection itself. Used as a cache key, never stored."""
    global _generation, _dv_seen
    conn = db.connect()
    dv = (id(conn), conn.execute("PRAGMA data_version").fetchone()[0])
    if dv != _dv_seen:
        if _dv_seen is not None:
            _generation += 1
        _dv_seen = dv
    return _generation


def count() -> int:
    """``COUNT(*)`` of the index, recomputed only when ``generation()`` moved."""
    global _count_cache
    gen = generation()
    if _count_cache is None or _count_cache[0] != gen:
        _count_cache = (gen, db.connect().execute("SELECT COUNT(*) FROM records").fetchone()[0])
    return _count_cache[1]


# -- re-pricing stored costs ----------------------------------------------------------------------
#
# A row's cost is computed once, when it is indexed. When prices change afterwards, the stored costs are
# rewritten with UPDATEs (``parser_mitm.reprice`` on each row, at the rate in force at its own ``ts``;
# a verified ``actual`` charge keeps its cost and label, only its cost parts, split pro rata to the
# rates, are rewritten). A pass reads and prices without a lock, then writes in
# one ``BEGIN IMMEDIATE`` transaction; each UPDATE matches the row it read (day, seq, ts, provider, model
# and the old price values), so a row another process replaced or re-priced meanwhile is left as it is:
#
# - ``apply_overrides``: rows of the (provider key, model) pairs whose manual override changed since the
#   last call. ``meta.overrides_seen`` keeps the overrides last applied, so a hand edit made while the
#   server was down is applied at the next boot; ``_clear`` empties it (a rebuilt index is priced with the
#   overrides in force at parse time, the first call then finds every pair changed and rewrites nothing).
# - ``reprice_changed``: rows of the (provider, model) pairs whose ``pricing.price_fingerprint`` (price
#   cache histories, static entries, pricing code version) differs from the one stored in table
#   ``price_fp``. A pair not in the table yet (new model, fresh or migrated index) counts as changed: its
#   rows may have been priced before a refresh made during the same ingest. ``_clear`` empties the table.
#   ``reprice_changed(full=True)`` (``python -m monitok reprice``) re-prices every row.
#
# A row with ``cost_embedded`` (legacy embedded charge, old capture versions) gets that cost back, split
# again at the current rates, unless a manual override applies: the same rule as ``parse``.

_META_OV_SEEN = "overrides_seen"
_REPRICE_COLS = ("day", "seq", "ts", "model", "provider", "tokens_in", "tokens_out", "tokens_cache_hit",
                 "tokens_cache_read", "tokens_cache_write", "cost", *COST_PARTS, "price_label", "cost_embedded")
_PRICE_COLS = ("cost", *COST_PARTS, "price_label")
_BATCH = 5000


def _ov_dump(overrides: dict) -> str:
    return json.dumps(sorted([pk, model, entry] for (pk, model), entry in overrides.items()))


_GUARD = " AND ".join(f"{c} IS ?" for c in ("ts", "provider", "model", *_PRICE_COLS))
_UPDATE = f"UPDATE records SET {', '.join(c + ' = ?' for c in _PRICE_COLS)} WHERE day = ? AND seq = ? AND {_GUARD}"


def _reprice_rows(conn: sqlite3.Connection, where: str, params: list, keep=None) -> tuple[int, list[tuple]]:
    """Re-price the rows matching *where* (optionally filtered by ``keep(row dict)``), in memory. Returns
    ``(rows whose cost or label changed, _UPDATE parameters of the rows whose stored values changed)``."""
    cur = conn.execute(f"SELECT {', '.join(_REPRICE_COLS)} FROM records WHERE {where} "
                       "ORDER BY ts_epoch, day, seq", params)
    updates: list[tuple] = []
    changed = 0
    while True:
        rows = cur.fetchmany(_BATCH)
        if not rows:
            break
        for row in rows:
            r = dict(zip(_REPRICE_COLS, row))
            if keep is not None and not keep(r):
                continue
            before = tuple(r[c] for c in _PRICE_COLS)
            if parser_mitm.reprice(r):
                changed += 1
            after = tuple(r[c] for c in _PRICE_COLS)
            if after != before:
                updates.append((*after, r["day"], r["seq"], r["ts"], r["provider"], r["model"], *before))
    return changed, updates


def _write_updates(conn: sqlite3.Connection, updates: list[tuple]) -> int:
    """Run the ``_UPDATE`` batch inside the caller's open transaction; return the rows written."""
    written = 0
    for i in range(0, len(updates), _BATCH):
        cur = conn.executemany(_UPDATE, updates[i:i + _BATCH])
        written += max(cur.rowcount, 0)
    return written


def apply_overrides(current: dict) -> tuple[bool, int]:
    """Rewrite the stored costs of the pairs whose override differs from the last applied one.

    *current* = ``pricing.load_overrides()``. Returns ``(overrides changed, rows whose cost or label
    changed)``. Call it inside ``pricing.overrides_snapshot()`` for one consistent read.
    """
    global _generation
    conn = db.connect()
    raw = db.get_meta(conn, _META_OV_SEEN)
    seen = {(pk, model): entry for pk, model, entry in json.loads(raw)} if raw else {}
    changed = {k for k in set(current) | set(seen) if current.get(k) != seen.get(k)}
    if not changed:
        return False, 0
    n, updates = 0, []
    models = sorted({model for _, model in changed})
    marks = ", ".join("?" * len(models))
    providers = [p for (p,) in conn.execute(f"SELECT DISTINCT provider FROM records WHERE model IN ({marks})",
                                             models)
                 if any(pk == pricing.provider_key(p) for pk, _ in changed)]
    if providers:
        pmarks = ", ".join("?" * len(providers))
        n, updates = _reprice_rows(conn, f"model IN ({marks}) AND provider IN ({pmarks})", [*models, *providers],
                                   keep=lambda r: (pricing.provider_key(r["provider"]), r["model"]) in changed)
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        written = _write_updates(conn, updates)
        db.set_meta(conn, _META_OV_SEEN, _ov_dump(current))
    if written:
        _generation += 1
    return True, n


def reprice_changed(full: bool = False) -> int:
    """Re-price the rows of the (provider, model) pairs whose price fingerprint changed
    (or is not stored yet), then store the new fingerprints; *full*: every pair. Returns the number of
    rows whose cost or label changed; 0 on an index of an older parser version (``ingest`` first). Call
    it inside ``pricing.overrides_snapshot()``."""
    global _generation
    autopricing.reload_if_changed()
    conn = db.connect()
    if db.get_meta(conn, "parser_version") != str(parser_mitm.PARSER_VERSION):
        return 0  # rows of an older parser (no cost_embedded): the next ingest rebuilds them
    pairs = conn.execute("SELECT DISTINCT provider, model FROM records").fetchall()
    current = {(p, m): pricing.price_fingerprint(m, p) for p, m in pairs}
    stored = {(p, m): fp for p, m, fp in conn.execute("SELECT provider, model, fp FROM price_fp")}
    stale = sorted(k for k, fp in current.items() if full or stored.get(k) != fp)
    if not stale:
        return 0
    if full:
        where, params = "1", []
    else:
        where = f"(provider, model) IN (VALUES {', '.join(['(?, ?)'] * len(stale))})"
        params = [v for pair in stale for v in pair]
    n, updates = _reprice_rows(conn, where, params)
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        written = _write_updates(conn, updates)
        conn.executemany("INSERT INTO price_fp (provider, model, fp) VALUES (?, ?, ?) "
                         "ON CONFLICT(provider, model) DO UPDATE SET fp = excluded.fp",
                         [(p, m, current[(p, m)]) for p, m in stale])
    if written:
        _generation += 1
    return n
