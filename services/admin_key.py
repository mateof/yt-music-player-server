"""Clave del administrador generada desde la app.

Sustituye en caliente a API_TOKEN sin tocar el docker-compose: se guarda en
USERDATA_DIR/admin-key.json (fuera de las copias de seguridad) y al arrancar se aplica sobre
`config.API_TOKEN`, de modo que el resto del código no cambia.

Recuperación si se pierde: cambiar API_TOKEN en el entorno y reiniciar. La clave generada
recuerda qué API_TOKEN había al crearla; si el del entorno es otro, gana el del entorno y el
fichero se borra.
"""

import hashlib
import json
import logging
import os
import secrets
import threading

import config

logger = logging.getLogger(__name__)

_lock = threading.Lock()
_env_token: str | None = None  # API_TOKEN del entorno (antes de aplicar la clave generada)
_source = "env"


def _file():
    return config.USERDATA_DIR / "admin-key.json"


def _fp(token: str) -> str:
    return hashlib.sha256(("env:" + token).encode()).hexdigest()[:16]


def env_token() -> str:
    return config.API_TOKEN if _env_token is None else _env_token


def source() -> str:
    """'app' si la clave del admin se generó desde la app; 'env' si es API_TOKEN; '' si no hay."""
    if not config.API_TOKEN:
        return ""
    return _source


def load() -> None:
    """Al arrancar: aplica la clave generada salvo que API_TOKEN del entorno haya cambiado."""
    global _env_token, _source
    with _lock:
        _env_token = config.API_TOKEN
        _source = "env"
        path = _file()
        if not path.is_file():
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            token, env_fp = str(data["token"]), str(data["env_fp"])
        except (OSError, ValueError, KeyError, TypeError):
            logger.exception("Seguridad: %s no es válido; se ignora", path.name)
            return
        if env_fp != _fp(config.API_TOKEN):
            path.unlink(missing_ok=True)
            logger.warning("Seguridad: API_TOKEN del entorno ha cambiado; se descarta la clave generada desde la app")
            return
        config.API_TOKEN = token
        _source = "app"


def _write(token: str) -> None:
    path = _file()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"token": token, "env_fp": _fp(env_token())}), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)


def _adopt_open_mode_data() -> None:
    """Al pasar de modo abierto a clave: los datos del usuario `default` pasan al `admin`."""
    import db

    for (table,) in db.query("SELECT name FROM sqlite_master WHERE type='table'"):
        cols = {r["name"] for r in db.query(f"PRAGMA table_info({table})")}
        if "user_id" in cols:
            db.execute(f"UPDATE OR IGNORE {table} SET user_id='admin' WHERE user_id='default'")
    db.execute("UPDATE OR IGNORE settings SET scope='admin' WHERE scope='default'")
    if "user" in {r["name"] for r in db.query("PRAGMA table_info(jobs)")}:
        db.execute("UPDATE jobs SET user='admin' WHERE user='default'")


def rotate() -> str:
    """Genera una clave nueva del admin, la aplica ya y cierra las sesiones del admin."""
    global _source, _env_token
    import db
    from services import hardening

    with _lock:
        if _env_token is None:
            _env_token = config.API_TOKEN
        was_open = not config.API_TOKEN
        token = secrets.token_urlsafe(32)
        _write(token)
        config.API_TOKEN = token
        _source = "app"
        if was_open:
            _adopt_open_mode_data()
        db.execute("DELETE FROM sessions WHERE user_id IN ('admin', 'default')")
        db.set_setting("admin_token_fp", hardening.admin_token_fingerprint(), scope="server")
    logger.warning("Seguridad: generada una clave de administrador nueva desde la app")
    return token


def restore_env() -> bool:
    """Vuelve a usar API_TOKEN del entorno (solo si lo hay; si no, se quedaría abierta)."""
    global _source
    import db
    from services import hardening

    with _lock:
        if not env_token():
            return False
        _file().unlink(missing_ok=True)
        config.API_TOKEN = env_token()
        _source = "env"
        db.execute("DELETE FROM sessions WHERE user_id='admin'")
        db.set_setting("admin_token_fp", hardening.admin_token_fingerprint(), scope="server")
    logger.warning("Seguridad: se vuelve a usar API_TOKEN del entorno")
    return True
