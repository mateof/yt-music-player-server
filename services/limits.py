"""Límites por usuario para lo que se descarga a la biblioteca del servidor (disco compartido).

- Valores por defecto (ajustes del administrador) y, para cada usuario, los que se quieran cambiar.
- Solo afectan a usuarios que no son administradores. 0 = sin límite.
- Se cuenta lo que se guarda de verdad (canciones nuevas y su tamaño), por día y por mes (UTC).
"""

from __future__ import annotations

from datetime import datetime, timezone

import db
from services.users import User, user_by_id

KEY = "user_limits"
DEFAULTS = {
    "active_jobs": 10,   # descargas en cola o en curso a la vez
    "tracks_day": 300,   # canciones nuevas por día
    "gb_month": 20,      # GB nuevos por mes
}
MAX = {"active_jobs": 100, "tracks_day": 100_000, "gb_month": 10_000}


class LimitReached(Exception):
    """El usuario ha llegado a uno de sus límites (el mensaje se muestra tal cual)."""


def _clean(changes: dict, allow_none: bool) -> dict:
    out = {}
    for k in DEFAULTS:
        if k not in changes:
            continue
        v = changes[k]
        if v is None and allow_none:
            out[k] = None
            continue
        try:
            out[k] = max(0, min(MAX[k], int(v)))
        except (TypeError, ValueError):
            raise ValueError(f"{k} debe ser un número")
    return out


def defaults() -> dict:
    stored = db.get_setting(KEY, {}) or {}
    return {**DEFAULTS, **{k: v for k, v in stored.items() if k in DEFAULTS}}


def save_defaults(changes: dict) -> dict:
    db.set_setting(KEY, {**defaults(), **_clean(changes, allow_none=False)})
    return defaults()


def overrides(user_id: str) -> dict:
    stored = db.get_setting(KEY, {}, scope=user_id) or {}
    return {k: v for k, v in stored.items() if k in DEFAULTS and v is not None}


def save_overrides(user_id: str, changes: dict) -> dict:
    """`None` en un campo: vuelve al valor por defecto."""
    current = overrides(user_id)
    for k, v in _clean(changes, allow_none=True).items():
        if v is None:
            current.pop(k, None)
        else:
            current[k] = v
    db.set_setting(KEY, current, scope=user_id)
    return current


def effective(user: User) -> dict | None:
    """Límites de este usuario, o None si no tiene (administradores)."""
    if user.is_admin:
        return None
    return {**defaults(), **overrides(user.id)}


def _periods() -> tuple[str, str]:
    now = datetime.now(timezone.utc)
    return f"d:{now:%Y-%m-%d}", f"m:{now:%Y-%m}"


def usage(user_id: str) -> dict:
    day, month = _periods()
    rows = {r["period"]: r for r in db.query("SELECT period, tracks, bytes FROM usage WHERE user_id=? AND period IN (?,?)",
                                             (user_id, day, month))}
    return {
        "tracks_day": rows[day]["tracks"] if day in rows else 0,
        "bytes_month": rows[month]["bytes"] if month in rows else 0,
    }


def record(user_id: str | None, size: int) -> None:
    """Se ha guardado una canción nueva de este usuario."""
    if not user_id:
        return
    for period in _periods():
        db.execute(
            "INSERT INTO usage(user_id, period, tracks, bytes) VALUES(?,?,1,?) "
            "ON CONFLICT(user_id, period) DO UPDATE SET tracks=tracks+1, bytes=bytes+excluded.bytes",
            (user_id, period, max(0, int(size))),
        )
    # Lo de hace más de un año ya no sirve para nada
    db.execute("DELETE FROM usage WHERE user_id=? AND period < ?", (user_id, f"d:{datetime.now(timezone.utc).year - 1}"))


def _over(user: User, lim: dict, in_progress: int = 0) -> str | None:
    used = usage(user.id)
    if lim["tracks_day"] and used["tracks_day"] + in_progress >= lim["tracks_day"]:
        return f"Has llegado a tu límite de {lim['tracks_day']} canciones descargadas al servidor por día"
    if lim["gb_month"] and used["bytes_month"] >= lim["gb_month"] * 1024**3:
        return f"Has llegado a tu límite de {lim['gb_month']} GB descargados al servidor este mes"
    return None


def check_submit(user: User, active_jobs: int) -> None:
    """Antes de crear una descarga. Lanza LimitReached si no se puede."""
    lim = effective(user)
    if lim is None:
        return
    if lim["active_jobs"] and active_jobs >= lim["active_jobs"]:
        raise LimitReached("Tienes demasiadas descargas en cola; espera a que terminen")
    msg = _over(user, lim)
    if msg:
        raise LimitReached(msg)


def blocked(user_id: str | None, in_progress: int = 0) -> str | None:
    """Durante una descarga, antes de cada canción: motivo para no seguir, o None.

    `in_progress`: canciones de esa descarga que se están bajando a la vez (aún sin contar).
    """
    user = user_by_id(user_id) if user_id else None
    lim = effective(user) if user else None
    return _over(user, lim, in_progress) if user and lim else None
