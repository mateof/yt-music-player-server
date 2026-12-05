"""Audio en alta calidad con YouTube Music Premium.

Sin sesión, YouTube da como mucho ~130 kbps (AAC itag 140 / Opus 251). Con una cuenta Premium da
además ~256 kbps (AAC itag 141 / Opus 774). Para eso yt-dlp tiene que pedir el audio con las cookies
de esa cuenta: él mismo detecta la suscripción y usa los clientes que sirven esos formatos.

- `check(user)` comprueba si la cuenta conectada de un usuario tiene Premium: se extrae una canción
  con sus cookies y se mira si aparecen los formatos 141/774. Se guarda el resultado (un día).
- Compartido: si el administrador lo activa (Ajustes → Servidor), el servidor pide el audio con la
  cuenta de ese usuario para todos (reproducción, caché y descargas).
- Propio (1.4.22): si el administrador lo permite, cada usuario puede usar su propia cuenta Premium
  (Ajustes → Reproducción). Tiene prioridad sobre la compartida.
- Si falla (cookies caducadas…), sin sesión.

Nunca se registran las cookies.
"""

import logging
import os
import tempfile
import time
from contextlib import contextmanager

import db
from services.users import User

logger = logging.getLogger(__name__)

SCOPE = "premium"
CHECK_TTL = 24 * 3600
# Una canción cualquiera con formatos Premium (Bohemian Rhapsody, versión canción)
PROBE_VIDEO = "BSTsnWoslP4"
PREMIUM_IDS = {"m4a": "141", "opus": "774"}


def _user_by_id(user_id: str) -> User:
    return User(user_id, "", True)  # solo se usa su browser.json


def cookie_string(user_id: str | None) -> str | None:
    if not user_id:
        return None
    from services.auth import _read_auth

    data = _read_auth(_user_by_id(user_id))
    cookie = str((data or {}).get("cookie", "")).strip()
    return cookie or None


def _netscape(cookie: str) -> str:
    """Cabecera Cookie → fichero de cookies de Netscape (el que lee yt-dlp) para .youtube.com."""
    expires = int(time.time()) + 30 * 24 * 3600
    lines = ["# Netscape HTTP Cookie File"]
    for part in cookie.split(";"):
        name, sep, value = part.strip().partition("=")
        if not sep or not name:
            continue
        secure = "TRUE" if name.startswith("__Secure") or name.startswith("__Host") or name in ("SAPISID", "SSID") else "FALSE"
        lines.append("\t".join((".youtube.com", "TRUE", "/", secure, str(expires), name, value)))
    return "\n".join(lines) + "\n"


@contextmanager
def cookiefile(user_id: str | None):
    """Fichero temporal de cookies para yt-dlp (None si el usuario no tiene sesión). Se borra al salir."""
    cookie = cookie_string(user_id)
    if not cookie:
        yield None
        return
    fd, path = tempfile.mkstemp(prefix="ytc-", suffix=".txt")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(_netscape(cookie))
        yield path
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


USE_KEY = "premium_use"


def wants_own(user: User) -> bool:
    """El usuario ha elegido usar su propia cuenta Premium."""
    return bool(db.get_setting(USE_KEY, False, scope=user.id))


def set_wants_own(user: User, use: bool) -> None:
    db.set_setting(USE_KEY, bool(use), scope=user.id)


def active_user() -> str | None:
    """Usuario cuya cuenta Premium se usa para el audio de esta petición (None = sin sesión).

    Primero la propia (si el admin lo permite, el usuario lo ha elegido y su cuenta tiene Premium);
    si no, la compartida por el administrador.
    """
    from services.sponsorblock import server_settings
    from services.users import current_user

    s = server_settings()
    me = current_user()
    if s.get("premium_own") and wants_own(me) and (cached_status(me) or {}).get("available") and cookie_string(me.id):
        return me.id
    if not s.get("stream_premium") or not s.get("stream_premium_user"):
        return None
    return s["stream_premium_user"] if cookie_string(s["stream_premium_user"]) else None


def cached_status(user: User) -> dict | None:
    return db.get_setting(user.id, None, scope=SCOPE)


def check(user: User, force: bool = False) -> dict:
    """{available, checkedAt, error}: si la cuenta conectada del usuario da los formatos Premium."""
    status = cached_status(user)
    if status and not force and time.time() - status.get("checkedAt", 0) < CHECK_TTL:
        return status
    if not cookie_string(user.id):
        status = {"available": False, "checkedAt": time.time(), "error": "not_connected"}
    else:
        import yt_dlp

        from services.downloader import _BASE_OPTS, _watch_url

        try:
            with cookiefile(user.id) as path, yt_dlp.YoutubeDL({**_BASE_OPTS, "cookiefile": path, "skip_download": True}) as ydl:
                info = ydl.extract_info(_watch_url(PROBE_VIDEO), download=False, process=False)
            ids = {str(f.get("format_id")) for f in info.get("formats") or []}
            status = {"available": bool(ids & set(PREMIUM_IDS.values())), "checkedAt": time.time(), "error": None}
        except Exception as e:
            logger.info("No se pudo comprobar YouTube Premium: %s", type(e).__name__)
            status = {"available": False, "checkedAt": time.time(), "error": "check_failed"}
    db.set_setting(user.id, status, scope=SCOPE)
    return status
