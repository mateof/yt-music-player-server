"""Tokens de medios: credenciales de corta duración para las URL de audio.

El <audio> del navegador no puede mandar cabeceras, así que la clave tiene que ir en la URL
(?api_key=), y las URL acaban en logs de proxies, historial y herramientas de depuración.
En lugar de la clave de verdad, la app pone en esas URL un token firmado que:
- caduca a las 24 h,
- solo vale para GET/HEAD de audio, carátulas y descargas,
- deja de valer si se regenera la clave del usuario (va ligado a ella).
"""

import base64
import hashlib
import hmac
import secrets
import time

import db

PREFIX = "m1."
TTL = 24 * 3600
# Solo lectura de medios (lo que la app pone en <audio>, <img> y enlaces de descarga)
MEDIA_PATHS = (
    "/api/stream/",
    "/api/preview/",
    "/api/video/",
    "/api/download/",
    "/api/local/stream/",
    "/api/local/download/",
    "/api/local/download-zip/",
    "/api/local/cover/",
    # 1.4.23: descargas por enlace (lista M3U y copias de seguridad; estas, solo para admins)
    "/api/local/playlists/",
    "/api/admin/backups/",
)


def is_media_path(path: str) -> bool:
    if path.startswith("/api/local/playlists/"):
        return path.endswith("/m3u")  # solo la lista M3U, no el resto de la API de la biblioteca
    return path.startswith(MEDIA_PATHS)

_secret: bytes | None = None


def _key() -> bytes:
    global _secret
    if _secret is None:
        stored = db.get_setting("media_token_secret", None, scope="server")
        if not stored:
            stored = secrets.token_hex(32)
            db.set_setting("media_token_secret", stored, scope="server")
        _secret = bytes.fromhex(stored)
    return _secret


def _user_binding(user_id: str) -> str:
    """Huella de la credencial actual del usuario: si cambia, sus tokens dejan de valer."""
    import config
    from services.users import ADMIN_ID, DEFAULT_ID

    if user_id == ADMIN_ID:
        secret = config.API_TOKEN
    elif user_id == DEFAULT_ID:
        secret = "open"
    else:
        row = db.query_one("SELECT token_hash FROM users WHERE id=?", (user_id,))
        secret = row["token_hash"] if row else ""
    return hashlib.sha256(("bind:" + secret).encode()).hexdigest()[:16]


def _sign(payload: str) -> str:
    return hmac.new(_key(), payload.encode(), hashlib.sha256).hexdigest()[:32]


def issue(user_id: str, ttl: int = TTL) -> tuple[str, int]:
    exp = int(time.time()) + ttl
    uid = base64.urlsafe_b64encode(user_id.encode()).decode().rstrip("=")
    payload = f"{uid}.{exp}.{_user_binding(user_id)}"
    return f"{PREFIX}{uid}.{exp}.{_sign(payload)}", exp


def is_media_token(token: str) -> bool:
    return token.startswith(PREFIX)


def verify(token: str, method: str, path: str):
    """Usuario del token si es válido para esta petición; si no, None."""
    from services.users import user_by_id

    if method not in ("GET", "HEAD") or not is_media_path(path):
        return None
    try:
        uid, exp_s, sig = token[len(PREFIX):].split(".")
        exp = int(exp_s)
        user_id = base64.urlsafe_b64decode(uid + "=" * (-len(uid) % 4)).decode()
    except (ValueError, UnicodeDecodeError):
        return None
    if exp < time.time():
        return None
    expected = _sign(f"{uid}.{exp}.{_user_binding(user_id)}")
    if not hmac.compare_digest(sig, expected):
        return None
    return user_by_id(user_id)


def reset_state() -> None:
    global _secret
    _secret = None
