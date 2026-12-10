"""SQLite access: connection, schema init, small helpers. Stdlib only."""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import sqlite3
import threading
from pathlib import Path

PKG = Path(__file__).resolve().parent
ROOT = PKG.parent
SCHEMA = PKG / "schema.sql"
_PROC_LOCK = threading.RLock()
_LOCK_DEPTH = 0
_LOCK_FD: int | None = None


@contextlib.contextmanager
def write_lock(path: str | Path | None = None):
    """Cross-process advisory write lock (`<data>/menus.lock`), re-entrant within a process.
    Prevents two CLI sessions (or CLI + API) from interleaving writes or duplicating model calls."""
    global _LOCK_DEPTH, _LOCK_FD
    if str(path or os.environ.get("MENUSCAN_DB") or "") == ":memory:":
        yield
        return
    with _PROC_LOCK:
        if _LOCK_DEPTH == 0:
            lock_path = data_dir() / "menus.lock"
            fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
            except BaseException:
                os.close(fd)
                raise
            _LOCK_FD = fd
        _LOCK_DEPTH += 1
    try:
        yield
    finally:
        with _PROC_LOCK:
            _LOCK_DEPTH -= 1
            if _LOCK_DEPTH == 0 and _LOCK_FD is not None:
                try:
                    fcntl.flock(_LOCK_FD, fcntl.LOCK_UN)
                finally:
                    os.close(_LOCK_FD)
                    _LOCK_FD = None


def data_dir() -> Path:
    """MENUSCAN_DATA if set; else <checkout>/data when it already exists (development); else ~/.menuscan, so an
    installed copy (plugin, skill folder) never keeps the database inside its own, replaceable, directory."""
    env = os.environ.get("MENUSCAN_DATA")
    d = Path(env).expanduser() if env else ROOT / "data" if (ROOT / "data").is_dir() else Path.home() / ".menuscan"
    d.mkdir(parents=True, exist_ok=True)
    return d


def db_path() -> Path:
    return Path(os.environ.get("MENUSCAN_DB", data_dir() / "menus.db"))


def connect(path: str | Path | None = None, *, init: bool = True) -> sqlite3.Connection:
    p = str(path or db_path())
    con = sqlite3.connect(p, timeout=30, isolation_level=None)  # autocommit; use tx() for transactions
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    if p != ":memory:":
        con.execute("PRAGMA journal_mode = WAL")
        con.execute("PRAGMA synchronous = NORMAL")
    if init:
        init_db(con)
    return con


MIGRATIONS = [  # (table, column, DDL) added after a DB may already exist
    ("page_extract", "version", "TEXT"),
    ("observation", "extract", "TEXT CHECK (extract IS NULL OR json_valid(extract))"),
    ("capture", "ref", "TEXT"),
    ("visit", "venue_evidence", "TEXT CHECK (venue_evidence IS NULL OR json_valid(venue_evidence))"),
    ("visit", "suggest", "TEXT CHECK (suggest IS NULL OR json_valid(suggest))"),
    ("capture", "coverage_via", "TEXT CHECK (coverage_via IN ('user'))"),
    ("venue", "admin_area", "TEXT"),
    ("venue", "locality_via", "TEXT CHECK (locality_via IN ('print','apple','user'))"),
]
# Run once, right after the column is added to an existing database.
BACKFILL = {
    ("venue", "locality_via"): "UPDATE venue SET locality_via = 'print' WHERE city IS NOT NULL AND locality_via IS NULL",
}
INDEXES_AFTER = [
    "CREATE UNIQUE INDEX IF NOT EXISTS capture_visit_ref ON capture(visit_id, ref) WHERE ref IS NOT NULL",
]


def migrate(con: sqlite3.Connection) -> None:
    for table, col, ddl in MIGRATIONS:
        cols = {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
        if col not in cols:
            con.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
            if (table, col) in BACKFILL:
                con.execute(BACKFILL[(table, col)])
    for sql in INDEXES_AFTER:
        con.execute(sql)


def _schema_hash() -> str:
    return hashlib.sha256(SCHEMA.read_bytes()).hexdigest()[:16]


def _kv_get(con: sqlite3.Connection, key: str) -> str | None:
    try:
        r = con.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
        return r[0] if r else None
    except sqlite3.OperationalError:
        return None


def init_db(con: sqlite3.Connection) -> None:
    from . import kb
    sh = _schema_hash()
    kh = hashlib.sha256(kb.SEED.read_bytes()).hexdigest()[:16]
    # Fast read-only check: when schema and seed hashes match, acquire zero write locks (reads never wait).
    if _kv_get(con, "schema_hash") == sh and _kv_get(con, "kb_seed") == kh:
        return
    if _kv_get(con, "schema_hash") != sh:
        con.executescript(SCHEMA.read_text())
        migrate(con)
        with tx(con):
            con.execute("INSERT OR REPLACE INTO kv(key, value) VALUES ('schema_hash', ?)", (sh,))
    if not con.execute("SELECT 1 FROM item_type LIMIT 1").fetchone():
        from .seed import registry
        with tx(con):
            registry.load(con)
    if _kv_get(con, "kb_seed") != kh:
        with tx(con):
            if _kv_get(con, "kb_seed") != kh:
                kb.load_seed(con)  # idempotent: adds new seed rows, never removes learned ones
                con.execute("INSERT OR REPLACE INTO kv(key, value) VALUES ('kb_seed', ?)", (kh,))


class tx:
    """with tx(con): ...  -> BEGIN IMMEDIATE / COMMIT or ROLLBACK."""

    def __init__(self, con: sqlite3.Connection):
        self.con = con

    def __enter__(self):
        self.con.execute("BEGIN IMMEDIATE")
        return self.con

    def __exit__(self, exc_type, exc, tb):
        self.con.execute("ROLLBACK" if exc_type else "COMMIT")
        return False


def one(con, sql, *args):
    r = con.execute(sql, args).fetchone()
    return r


def val(con, sql, *args):
    r = con.execute(sql, args).fetchone()
    return None if r is None else r[0]


def rows(con, sql, *args):
    return con.execute(sql, args).fetchall()


def insert(con, table: str, **cols) -> int:
    cols = {k: (json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v) for k, v in cols.items()}
    keys = ", ".join(cols)
    marks = ", ".join("?" for _ in cols)
    cur = con.execute(f"INSERT INTO {table} ({keys}) VALUES ({marks})", tuple(cols.values()))
    return cur.lastrowid


def update(con, table: str, id_: int, **cols) -> None:
    if not cols:
        return
    cols = {k: (json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v) for k, v in cols.items()}
    sets = ", ".join(f"{k} = ?" for k in cols)
    con.execute(f"UPDATE {table} SET {sets} WHERE id = ?", (*cols.values(), id_))


def rel(path: str | Path) -> str:
    """Store paths relative to the data dir when inside it."""
    p = Path(path).resolve()
    try:
        return str(p.relative_to(data_dir().resolve()))
    except ValueError:
        return str(p)


def abspath(stored: str | None) -> Path | None:
    if not stored:
        return None
    p = Path(stored)
    return p if p.is_absolute() else data_dir() / p
