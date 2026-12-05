"""Persistencia en SQLite (USERDATA_DIR/app.db).

Una conexión por hilo; las migraciones son idempotentes y se aplican al importar
por primera vez `get_conn()`.
"""

import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone

import config

_local = threading.local()
_init_lock = threading.Lock()
_initialized_for: str | None = None
_generation = 0
_all_conns: list[sqlite3.Connection] = []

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
    # ---------- v1.3.0 ----------
    """
    CREATE TABLE IF NOT EXISTS party (
        code TEXT PRIMARY KEY,
        owner TEXT NOT NULL,
        name TEXT NOT NULL,
        allow_guests_search INTEGER NOT NULL DEFAULT 1,
        max_per_guest INTEGER NOT NULL DEFAULT 10,
        now_playing TEXT,             -- JSON
        created_at TEXT NOT NULL,
        last_activity TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS party_guests (
        id TEXT PRIMARY KEY,
        code TEXT NOT NULL,
        name TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS party_items (
        id TEXT PRIMARY KEY,
        code TEXT NOT NULL,
        video_id TEXT NOT NULL,
        title TEXT,
        artist TEXT,
        thumbnail TEXT,
        duration REAL,
        added_by TEXT,
        guest_id TEXT,
        created_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS party_items_code ON party_items(code)",
    """
    CREATE TABLE IF NOT EXISTS party_votes (
        item_id TEXT NOT NULL,
        guest_id TEXT NOT NULL,
        value INTEGER NOT NULL,
        PRIMARY KEY (item_id, guest_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS passkeys (
        id TEXT PRIMARY KEY,
        user_id TEXT NOT NULL,
        credential_id TEXT NOT NULL UNIQUE,   -- base64url
        public_key BLOB NOT NULL,
        sign_count INTEGER NOT NULL DEFAULT 0,
        name TEXT NOT NULL,
        transports TEXT,
        created_at TEXT NOT NULL,
        last_used TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS sessions (
        token_hash TEXT PRIMARY KEY,
        user_id TEXT NOT NULL,
        passkey_id TEXT,
        created_at TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        last_used TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS webauthn_challenges (
        id TEXT PRIMARY KEY,
        kind TEXT NOT NULL,           -- 'register' | 'login'
        user_id TEXT,
        challenge TEXT NOT NULL,      -- base64url
        rp_id TEXT NOT NULL,
        origin TEXT NOT NULL,
        name TEXT,
        expires_at REAL NOT NULL
    )
    """,
    # 1.4.22: invitaciones de registro (ver services/invites.py)
    """
    CREATE TABLE IF NOT EXISTS invites (
        id TEXT PRIMARY KEY,
        code_hash TEXT NOT NULL UNIQUE,
        note TEXT,
        created_by TEXT,
        created_at TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        max_uses INTEGER NOT NULL DEFAULT 1,  -- 0 = sin límite
        uses INTEGER NOT NULL DEFAULT 0,
        revoked INTEGER NOT NULL DEFAULT 0
    )
    """,
    # 1.4.22: lo descargado al servidor por usuario, por día (d:AAAA-MM-DD) y mes (m:AAAA-MM)
    """
    CREATE TABLE IF NOT EXISTS usage (
        user_id TEXT NOT NULL,
        period TEXT NOT NULL,
        tracks INTEGER NOT NULL DEFAULT 0,
        bytes INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (user_id, period)
    )
    """,
    # 1.4.23: registro de seguridad (ver services/audit.py)
    """
    CREATE TABLE IF NOT EXISTS audit_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        at TEXT NOT NULL,
        action TEXT NOT NULL,
        ok INTEGER NOT NULL DEFAULT 1,
        user_id TEXT,
        user_name TEXT,
        ip TEXT,
        detail TEXT
    )
    """,
]


# Columnas añadidas después de crear la tabla (se añaden si faltan al abrir la base de datos)
COLUMNS = [
    ("schedules", "media", "TEXT NOT NULL DEFAULT 'audio'"),  # 1.4.9: «audio» o «video»
    ("users", "invite_id", "TEXT"),  # 1.4.22: invitación con la que se registró
]


def _add_columns(conn: sqlite3.Connection) -> None:
    for table, column, decl in COLUMNS:
        existing = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        if column not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")


def close_conn() -> None:
    """Cierra todas las conexiones (de todos los hilos), p. ej. antes de sustituir app.db.

    Cada hilo abre una nueva en su siguiente `get_conn()`.
    """
    global _initialized_for, _generation
    with _init_lock:
        for conn in _all_conns:
            try:
                conn.close()
            except sqlite3.Error:
                pass
        _all_conns.clear()
        _generation += 1
        _initialized_for = None


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _db_path() -> str:
    return str(config.USERDATA_DIR / "app.db")


def get_conn() -> sqlite3.Connection:
    global _initialized_for
    path = _db_path()
    conn = getattr(_local, "conn", None)
    if conn is not None and getattr(_local, "path", None) == path and getattr(_local, "gen", -1) == _generation:
        return conn
    config.USERDATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    # Cambiar el modo de diario no espera a que otra conexión termine de escribir (da «database is
    # locked» al momento): solo si hace falta y reintentando un poco
    for attempt in range(50):
        try:
            if str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() != "wal":
                conn.execute("PRAGMA journal_mode=WAL")
            break
        except sqlite3.OperationalError:
            if attempt == 49:
                raise
            time.sleep(0.1)
    with _init_lock:
        if _initialized_for != path:
            for stmt in SCHEMA:
                conn.execute(stmt)
            _add_columns(conn)
            _initialized_for = path
    _local.conn = conn
    _local.path = path
    _local.gen = _generation
    with _init_lock:
        _all_conns.append(conn)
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
