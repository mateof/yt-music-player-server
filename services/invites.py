"""Registro de usuarios: con invitación (por defecto) o abierto.

- El administrador crea enlaces de invitación: caducan (días) y admiten un número de usos (0 = sin
  límite). El código solo se muestra al crearlo; se guarda su hash, como los tokens.
- Modo «invite»: solo se registra quien tiene un código válido. Modo «open»: cualquiera que llegue
  al servidor (el código es opcional).
- Los usuarios registrados así nunca son administradores. Hace falta API_TOKEN (multiusuario).
"""

from __future__ import annotations

import hashlib
import secrets
import uuid
from datetime import datetime, timedelta, timezone

import config
import db
from services import users

MODE_KEY = "registration_mode"
MODES = ("invite", "open")
MAX_DAYS = 365


def _hash(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def mode() -> str:
    m = db.get_setting(MODE_KEY, "invite")
    return m if m in MODES else "invite"


def set_mode(value: str) -> str:
    if value not in MODES:
        raise ValueError("Modo de registro: " + " o ".join(MODES))
    db.set_setting(MODE_KEY, value)
    return value


def available() -> bool:
    """Sin API_TOKEN el servidor es de un solo usuario: no hay registro."""
    return bool(config.API_TOKEN)


def _public(row) -> dict:
    expires = row["expires_at"]
    return {
        "id": row["id"], "note": row["note"], "createdAt": row["created_at"], "expiresAt": expires,
        "maxUses": row["max_uses"], "uses": row["uses"], "revoked": bool(row["revoked"]),
        "valid": not row["revoked"] and expires > _now().isoformat() and (not row["max_uses"] or row["uses"] < row["max_uses"]),
        "users": [r["name"] for r in db.query("SELECT name FROM users WHERE invite_id=? ORDER BY created_at", (row["id"],))],
    }


def create(note: str = "", days: int = 7, max_uses: int = 1, created_by: str | None = None) -> tuple[dict, str]:
    if not available():
        raise ValueError("Define API_TOKEN (token del admin) para activar el multiusuario")
    days = max(1, min(MAX_DAYS, int(days)))
    max_uses = max(0, min(1000, int(max_uses)))
    code = secrets.token_urlsafe(18)
    invite_id = uuid.uuid4().hex[:12]
    db.execute(
        "INSERT INTO invites(id, code_hash, note, created_by, created_at, expires_at, max_uses) VALUES(?,?,?,?,?,?,?)",
        (invite_id, _hash(code), (note or "").strip()[:80], created_by, db.now_iso(),
         (_now() + timedelta(days=days)).isoformat(timespec="seconds"), max_uses),
    )
    return _public(db.query_one("SELECT * FROM invites WHERE id=?", (invite_id,))), code


def list_all() -> list[dict]:
    return [_public(r) for r in db.query("SELECT * FROM invites ORDER BY created_at DESC")]


def revoke(invite_id: str) -> None:
    if not db.query_one("SELECT 1 FROM invites WHERE id=?", (invite_id,)):
        raise KeyError(invite_id)
    db.execute("UPDATE invites SET revoked=1 WHERE id=?", (invite_id,))


def delete(invite_id: str) -> None:
    if not db.query_one("SELECT 1 FROM invites WHERE id=?", (invite_id,)):
        raise KeyError(invite_id)
    db.execute("DELETE FROM invites WHERE id=?", (invite_id,))


def find(code: str | None) -> dict | None:
    """Invitación válida con ese código (para la pantalla de registro), o None."""
    if not code:
        return None
    row = db.query_one("SELECT * FROM invites WHERE code_hash=?", (_hash(code),))
    if not row:
        return None
    inv = _public(row)
    return inv if inv["valid"] else None


def _consume(code: str) -> str | None:
    """Gasta un uso de la invitación (a la vez que otros, sin pasarse). Devuelve su id o None."""
    with db.transaction() as conn:
        cur = conn.execute(
            "UPDATE invites SET uses=uses+1 WHERE code_hash=? AND revoked=0 AND expires_at>? "
            "AND (max_uses=0 OR uses<max_uses)",
            (_hash(code), _now().isoformat()),
        )
        if cur.rowcount != 1:
            return None
        return conn.execute("SELECT id FROM invites WHERE code_hash=?", (_hash(code),)).fetchone()["id"]


def info(code: str | None) -> dict:
    """Lo que necesita la pantalla de registro."""
    inv = find(code)
    return {
        "available": available(),
        "mode": mode(),
        "invite": {"note": inv["note"], "expiresAt": inv["expiresAt"]} if inv else None,
        "inviteValid": inv is not None,
    }


def register(name: str, code: str | None) -> tuple[dict, str]:
    """Crea el usuario (no administrador) y devuelve (usuario, token). ValueError si no se puede."""
    if not available():
        raise ValueError("Este servidor no admite registro")
    invite_id = None
    if code:
        invite_id = _consume(code)
        if invite_id is None:
            raise ValueError("La invitación no es válida o ya se ha usado")
    elif mode() != "open":
        raise ValueError("Este servidor solo admite registro con invitación")
    try:
        user, token = users.create_user(name, False)
    except ValueError:
        if invite_id:  # devolver el uso
            db.execute("UPDATE invites SET uses=MAX(0, uses-1) WHERE id=?", (invite_id,))
        raise
    if invite_id:
        db.execute("UPDATE users SET invite_id=? WHERE id=?", (invite_id, user["id"]))
    return user, token
