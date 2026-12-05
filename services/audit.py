"""Registro de seguridad (auditoría): accesos fallidos, bloqueos, registro de cuentas y acciones
del administrador. Se guarda en la base de datos (los últimos MAX_ROWS) y también va al log
(`audit`), para poder llevarlo a un sistema de monitorización.

Nunca se guardan secretos: solo quién, desde dónde, qué y si salió bien.
"""

from __future__ import annotations

import json
import logging

from fastapi import Request

import db

logger = logging.getLogger("audit")
MAX_ROWS = 5000
_SECRET_KEYS = {"token", "api_key", "password", "code", "cookie", "secret", "invite"}


def _who() -> tuple[str | None, str | None]:
    from services.users import _current

    user = _current.get()
    return (user.id, user.name) if user else (None, None)


def _clean(detail: dict | None) -> dict:
    return {k: v for k, v in (detail or {}).items() if k.lower() not in _SECRET_KEYS}


def log(action: str, *, ip: str | None = None, detail: dict | None = None, ok: bool = True,
        user_id: str | None = None, user_name: str | None = None) -> None:
    """Apunta una acción. Nunca falla (la auditoría no puede tumbar una petición)."""
    try:
        if user_id is None and user_name is None:
            user_id, user_name = _who()
        info = _clean(detail)
        logger.info("%s %s user=%s ip=%s %s", action, "ok" if ok else "FAIL", user_name or "-", ip or "-",
                    json.dumps(info, ensure_ascii=False) if info else "")
        db.execute(
            "INSERT INTO audit_log(at, action, ok, user_id, user_name, ip, detail) VALUES(?,?,?,?,?,?,?)",
            (db.now_iso(), action, int(ok), user_id, user_name, ip, json.dumps(info, ensure_ascii=False) if info else None),
        )
        db.execute("DELETE FROM audit_log WHERE id <= (SELECT MAX(id) FROM audit_log) - ?", (MAX_ROWS,))
    except Exception:  # pragma: no cover - p. ej. base de datos bloqueada
        logger.exception("No se pudo guardar el registro de auditoría (%s)", action)


def request_ip(request) -> str | None:
    from services.ratelimit import client_ip

    try:
        return client_ip(request)
    except Exception:
        return None


def recent(limit: int = 200, failures_only: bool = False) -> list[dict]:
    rows = db.query(
        "SELECT * FROM audit_log " + ("WHERE ok=0 " if failures_only else "") + "ORDER BY id DESC LIMIT ?",
        (max(1, min(1000, limit)),),
    )
    return [
        {"id": r["id"], "at": r["at"], "action": r["action"], "ok": bool(r["ok"]), "user": r["user_name"],
         "ip": r["ip"], "detail": json.loads(r["detail"]) if r["detail"] else None}
        for r in rows
    ]


_MUTATING = ("POST", "PUT", "PATCH", "DELETE")


async def admin_actions(request: Request):
    """Dependencia (con yield) de los routers de administración: apunta cada cambio (y las descargas
    de copias de seguridad) con su resultado."""
    path = request.url.path
    watched = request.method in _MUTATING or (request.method == "GET" and path.startswith("/api/admin/backups/"))
    try:
        yield
    except Exception as e:
        if watched:
            status = getattr(e, "status_code", 500)
            log(f"{request.method} {_route(request)}", ip=request_ip(request), detail={**_params(request), "status": status}, ok=False)
        raise
    else:
        if watched:
            log(f"{request.method} {_route(request)}", ip=request_ip(request), detail=_params(request))


def _route(request) -> str:
    route = request.scope.get("route")
    return getattr(route, "path", None) or request.url.path


def _params(request) -> dict:
    return {k: v for k, v in (request.path_params or {}).items()}
