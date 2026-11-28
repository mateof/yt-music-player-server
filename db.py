"""Persistencia en SQLite (USERDATA_DIR/app.db).

Una conexión por hilo; las migraciones son idempotentes y se aplican al importar
por primera vez `get_conn()`.
"""

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone

import config

_local = threading.local()
_init_lock = threading.Lock()
_initialized_for: str | None = None

SCHEMA = [
    """
    CREATE TABLE IF NOT EXISTS users (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL UNIQUE COLLATE NOCASE,
        token_hash TEXT,
        is_admin INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        last_seen TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS settings (
        scope TEXT NOT NULL,          -- 'global' o id de usuario
        key TEXT NOT NULL,
        value TEXT NOT NULL,          -- JSON
        PRIMARY KEY (scope, key)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS jobs (
        id TEXT PRIMARY KEY,
        data TEXT NOT NULL,           -- JSON del Job
        tracks TEXT NOT NULL,         -- JSON de las pistas
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS schedules (
        id TEXT PRIMARY KEY,
        type TEXT NOT NULL,
        source_id TEXT NOT NULL,
        name TEXT NOT NULL,
        interval_hours INTEGER NOT NULL,
        enabled INTEGER NOT NULL DEFAULT 1,
        max_episodes INTEGER NOT NULL DEFAULT 5,
        owner TEXT,
        last_run TEXT,
        last_job_id TEXT,
        last_result TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS positions (
        user_id TEXT NOT NULL,
        video_id TEXT NOT NULL,
        position REAL NOT NULL,
        duration REAL,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (user_id, video_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS history (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id TEXT NOT NULL,
        video_id TEXT,
        title TEXT,
        artist TEXT,
        album TEXT,
        thumbnail TEXT,
        duration REAL,
        source TEXT,
        played_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS history_user ON history(user_id, played_at DESC)",
    """
    CREATE TABLE IF NOT EXISTS user_state (
        user_id TEXT PRIMARY KEY,
        data TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS auth_status (
        user_id TEXT PRIMARY KEY,
        expired INTEGER NOT NULL DEFAULT 0,
        last_check TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS track_meta (
        video_id TEXT PRIMARY KEY,
        loudness_db REAL,
        lkfs REAL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS local_tags (
        path TEXT PRIMARY KEY,        -- relativo a DATA_DIR
        mtime REAL NOT NULL,
        size INTEGER NOT NULL,
        title TEXT,
        artist TEXT,
        album TEXT,
        album_artist TEXT,
        year INTEGER,
        track_no INTEGER,
        genre TEXT,
        duration REAL,
        bitrate INTEGER,
        has_cover INTEGER NOT NULL DEFAULT 0
    )
    """,
]


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _db_path() -> str:
    return str(config.USERDATA_DIR / "app.db")


def get_conn() -> sqlite3.Connection:
    global _initialized_for
    path = _db_path()
    conn = getattr(_local, "conn", None)
    if conn is not None and getattr(_local, "path", None) == path:
        return conn
    config.USERDATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    with _init_lock:
        if _initialized_for != path:
            for stmt in SCHEMA:
                conn.execute(stmt)
            _initialized_for = path
    _local.conn = conn
    _local.path = path
    return conn


@contextmanager
def transaction():
    conn = get_conn()
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def query(sql: str, params: tuple | dict = ()) -> list[sqlite3.Row]:
    return get_conn().execute(sql, params).fetchall()


def query_one(sql: str, params: tuple | dict = ()) -> sqlite3.Row | None:
    return get_conn().execute(sql, params).fetchone()


def execute(sql: str, params: tuple | dict = ()) -> sqlite3.Cursor:
    return get_conn().execute(sql, params)


# ---------- ajustes clave/valor ----------


def get_setting(key: str, default=None, scope: str = "global"):
    row = query_one("SELECT value FROM settings WHERE scope=? AND key=?", (scope, key))
    if row is None:
        return default
    try:
        return json.loads(row["value"])
    except ValueError:
        return default


def set_setting(key: str, value, scope: str = "global") -> None:
    execute(
        "INSERT INTO settings(scope, key, value) VALUES(?,?,?) "
        "ON CONFLICT(scope, key) DO UPDATE SET value=excluded.value",
        (scope, key, json.dumps(value, ensure_ascii=False)),
    )


def delete_setting(key: str, scope: str = "global") -> None:
    execute("DELETE FROM settings WHERE scope=? AND key=?", (scope, key))
