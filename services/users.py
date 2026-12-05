"""Usuarios de la app y usuario de la petición en curso.

Modos:
- abierto: sin API_TOKEN y sin usuarios -> usuario implícito `default` (admin).
- token: API_TOKEN es el token del admin `admin`; los usuarios creados tienen el suyo.
"""

import contextvars
import functools
import hashlib
import hmac
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import config
import db

DEFAULT_ID = "default"
ADMIN_ID = "admin"
SESSION_DAYS = 90


@dataclass(frozen=True)
class User:
    id: str
    name: str
    is_admin: bool

    @property
    def auth_file(self) -> Path:
        """browser.json de YouTube Music de este usuario."""
        if self.id in (DEFAULT_ID, ADMIN_ID):
            return config.AUTH_FILE
        return config.USERDATA_DIR / "users" / self.id / "browser.json"

    def to_dict(self) -> dict:
        return {"id": self.id, "name": self.name, "is_admin": self.is_admin}


DEFAULT_USER = User(DEFAULT_ID, "default", True)
ADMIN_USER = User(ADMIN_ID, "admin", True)

_current: contextvars.ContextVar[User | None] = contextvars.ContextVar("current_user", default=None)


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def has_users() -> bool:
    return db.query_one("SELECT 1 FROM users LIMIT 1") is not None


def auth_mode() -> str:
    return "token" if (config.API_TOKEN or has_users()) else "open"


def current_user() -> User:
    return _current.get() or (ADMIN_USER if config.API_TOKEN else DEFAULT_USER)


def set_current_user(user: User) -> contextvars.Token:
    return _current.set(user)


def reset_current_user(token: contextvars.Token) -> None:
    _current.reset(token)


def with_current_user(fn):
    """`fn` para ejecutar en otro hilo como el usuario de ahora.

    Los hilos (Thread, ThreadPoolExecutor) no heredan el usuario de la petición: sin esto, lo que
    hagan con YouTube iría con la cuenta del administrador (el usuario por defecto).
    """
    user = _current.get()

    @functools.wraps(fn)
    def run(*args, **kwargs):
        if user is None:
            return fn(*args, **kwargs)
        token = _current.set(user)
        try:
            return fn(*args, **kwargs)
        finally:
            _current.reset(token)

    return run


def _row_to_user(row) -> User:
    return User(row["id"], row["name"], bool(row["is_admin"]))


def resolve_token(token: str) -> User | None:
    """Usuario al que pertenece `token`, o None. En modo abierto devuelve `default`."""
    if config.API_TOKEN and token and hmac.compare_digest(token.encode(), config.API_TOKEN.encode()):
        return ADMIN_USER
    if token:
        row = db.query_one("SELECT * FROM users WHERE token_hash=?", (_hash(token),))
        if row:
            db.execute("UPDATE users SET last_seen=? WHERE id=?", (db.now_iso(), row["id"]))
            return _row_to_user(row)
        session_user = _resolve_session(token)
        if session_user:
            return session_user
    if auth_mode() == "open":
        return DEFAULT_USER
    return None


def user_by_id(user_id: str | None) -> User | None:
    """Usuario por id (incluye los implícitos si están activos en el modo actual)."""
    if not user_id:
        return None
    if user_id == ADMIN_ID:
        return ADMIN_USER if config.API_TOKEN else None
    if user_id == DEFAULT_ID:
        return DEFAULT_USER if auth_mode() == "open" else None
    row = db.query_one("SELECT * FROM users WHERE id=?", (user_id,))
    return _row_to_user(row) if row else None


# ---------- sesiones (login con passkey) ----------


def _resolve_session(token: str) -> User | None:
    row = db.query_one("SELECT user_id, expires_at FROM sessions WHERE token_hash=?", (_hash(token),))
    if not row:
        return None
    try:
        expired = datetime.fromisoformat(row["expires_at"]) <= datetime.now(timezone.utc)
    except ValueError:
        expired = True
    user = None if expired else user_by_id(row["user_id"])
    if user is None:
        db.execute("DELETE FROM sessions WHERE token_hash=?", (_hash(token),))
        return None
    db.execute("UPDATE sessions SET last_used=? WHERE token_hash=?", (db.now_iso(), _hash(token)))
    if row["user_id"] not in (ADMIN_ID, DEFAULT_ID):
        db.execute("UPDATE users SET last_seen=? WHERE id=?", (db.now_iso(), row["user_id"]))
    return user


def create_session(user: User, passkey_id: str | None = None) -> tuple[str, str]:
    """Crea un token de sesión (se guarda hasheado). Devuelve (token, expires_at)."""
    token = secrets.token_urlsafe(32)
    now = datetime.now(timezone.utc)
    expires = (now + timedelta(days=SESSION_DAYS)).isoformat(timespec="seconds")
    db.execute(
        "INSERT INTO sessions(token_hash, user_id, passkey_id, created_at, expires_at) VALUES(?,?,?,?,?)",
        (_hash(token), user.id, passkey_id, now.isoformat(timespec="seconds"), expires),
    )
    db.execute("DELETE FROM sessions WHERE expires_at < ?", (now.isoformat(timespec="seconds"),))
    return token, expires


def revoke_session(token: str) -> bool:
    if not token:
        return False
    return db.execute("DELETE FROM sessions WHERE token_hash=?", (_hash(token),)).rowcount > 0


def get_user_by_name(name: str) -> tuple[User, str | None] | None:
    """(usuario, hash del token) por nombre; incluye los implícitos."""
    lowered = name.lower()
    if lowered == ADMIN_ID and config.API_TOKEN:
        return ADMIN_USER, _hash(config.API_TOKEN)
    if lowered == DEFAULT_ID and auth_mode() == "open":
        return DEFAULT_USER, None
    row = db.query_one("SELECT * FROM users WHERE name=?", (name,))
    return (_row_to_user(row), row["token_hash"]) if row else None


def token_matches(name: str, candidate: str) -> bool:
    found = get_user_by_name(name)
    if not found:
        return False
    _, token_hash = found
    return token_hash is not None and hmac.compare_digest(_hash(candidate), token_hash)


def list_users() -> list[dict]:
    users = [
        {"id": r["id"], "name": r["name"], "is_admin": bool(r["is_admin"]),
         "created_at": r["created_at"], "last_seen": r["last_seen"], "builtin": False,
         "invite_id": r["invite_id"] if "invite_id" in r.keys() else None}
        for r in db.query("SELECT * FROM users ORDER BY created_at")
    ]
    if config.API_TOKEN:
        users.insert(0, {**ADMIN_USER.to_dict(), "created_at": None, "last_seen": None, "builtin": True})
    return users


def all_known_users() -> list[User]:
    """Usuarios que pueden tener credenciales de YouTube Music."""
    base = [ADMIN_USER] if config.API_TOKEN else [DEFAULT_USER]
    return base + [_row_to_user(r) for r in db.query("SELECT * FROM users")]


def create_user(name: str, is_admin: bool = False) -> tuple[dict, str]:
    if not config.API_TOKEN:
        # En modo abierto, crear un usuario activaría el modo token y dejaría fuera al admin
        raise ValueError("Define API_TOKEN (token del admin) para activar el multiusuario")
    name = name.strip()
    if not name or len(name) > 50 or not all(c.isalnum() or c in "-_." for c in name):
        raise ValueError("Nombre inválido (letras, números, '-', '_' o '.')")
    if name.lower() in (ADMIN_ID, DEFAULT_ID):
        raise ValueError("Nombre reservado")
    if db.query_one("SELECT 1 FROM users WHERE name=?", (name,)):
        raise ValueError("Ya existe un usuario con ese nombre")
    token = secrets.token_urlsafe(32)
    user_id = uuid.uuid4().hex[:12]
    db.execute(
        "INSERT INTO users(id, name, token_hash, is_admin, created_at) VALUES(?,?,?,?,?)",
        (user_id, name, _hash(token), int(is_admin), db.now_iso()),
    )
    return {"id": user_id, "name": name, "is_admin": is_admin, "created_at": db.now_iso(), "last_seen": None}, token


def regenerate_token(user_id: str) -> str:
    if not db.query_one("SELECT 1 FROM users WHERE id=?", (user_id,)):
        raise KeyError(user_id)
    token = secrets.token_urlsafe(32)
    db.execute("UPDATE users SET token_hash=? WHERE id=?", (_hash(token), user_id))
    # Regenerar el token es una medida de seguridad: cierra también las sesiones de passkey
    db.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))
    return token


def delete_user(user_id: str) -> None:
    if not db.query_one("SELECT 1 FROM users WHERE id=?", (user_id,)):
        raise KeyError(user_id)
    with db.transaction() as conn:
        conn.execute("DELETE FROM users WHERE id=?", (user_id,))
        for table in ("positions", "history", "user_state", "auth_status", "passkeys", "sessions", "usage"):
            conn.execute(f"DELETE FROM {table} WHERE user_id=?", (user_id,))
        conn.execute("DELETE FROM settings WHERE scope=?", (user_id,))
    import shutil

    shutil.rmtree(config.USERDATA_DIR / "users" / user_id, ignore_errors=True)
