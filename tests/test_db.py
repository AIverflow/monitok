"""SQLite index module: WAL, versioned schema, idempotent migrations, lazy connect."""
import os
import subprocess
import sys

from monitok import db


def test_creates_db_in_wal():
    conn = db.connect()
    assert os.path.exists(db.DB_FILE)
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert conn.execute("PRAGMA synchronous").fetchone()[0] == 1  # NORMAL


def test_schema_version():
    conn = db.connect()
    assert db.schema_version(conn) == db.SCHEMA_VERSION
    assert db.get_meta(conn, "parser_version") is None  # owned by store.py


def test_replayed_migration_is_noop():
    conn = db.connect()
    assert db.migrate(conn) == 0
    db.close()
    conn = db.connect()
    assert db.migrate(conn) == 0
    assert db.schema_version(conn) == db.SCHEMA_VERSION


def test_connect_is_lazy(tmp_path):
    path = tmp_path / "lazy.db"
    code = "import monitok.db as d, monitok.server, os, sys; sys.exit(1 if d._conn is not None or os.path.exists(d.DB_FILE) else 0)"
    env = dict(os.environ, MONITOK_DB_FILE=str(path))
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    assert subprocess.run([sys.executable, "-c", code], env=env, cwd=root).returncode == 0
    assert not path.exists()
