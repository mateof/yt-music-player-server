"""Servicio de autenticación para YouTube Music.

Nunca se registran en logs cookies, cabeceras ni el contenido de browser.json.
"""

import hashlib
import json
import logging
import threading
import time

from ytmusicapi import YTMusic

import db
from services.users import User, current_user

logger = logging.getLogger(__name__)

_lock = threading.Lock()
_cached: dict[str, tuple[float, YTMusic]] = {}  # user_id -> (mtime, instancia)


def _user(user: User | None) -> User:
    return user or current_user()


def _read_auth(user: User | None = None) -> dict | None:
    try:
        with open(_user(user).auth_file, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def is_authenticated(user: User | None = None) -> bool:
    """Hay credenciales sólo si browser.json existe y contiene una cookie."""
    data = _read_auth(user)
    return bool(data and str(data.get("cookie", "")).strip())


def get_authenticated_ytmusic(user: User | None = None) -> YTMusic | None:
    """Instancia autenticada del usuario, cacheada mientras su browser.json no cambie."""
    user = _user(user)
    if not is_authenticated(user):
        return None
    try:
        mtime = user.auth_file.stat().st_mtime
    except OSError:
        return None
    with _lock:
        cached = _cached.get(user.id)
        if cached and cached[0] == mtime:
            return cached[1]
        try:
            with open(user.auth_file, "r", encoding="utf-8") as f:
                instance = YTMusic(f.read())
        except Exception as e:  # credenciales corruptas
            logger.warning("No se pudo crear YTMusic autenticado (%s): %s", user.name, type(e).__name__)
            _cached.pop(user.id, None)
            return None
        _cached[user.id] = (mtime, instance)
        return instance


def _invalidate(user: User | None = None) -> None:
    with _lock:
        _cached.pop(_user(user).id, None)


def _generate_sapisid_hash(sapisid: str, origin: str = "https://music.youtube.com") -> str:
    timestamp = str(int(time.time()))
    sha1_hash = hashlib.sha1(f"{timestamp} {sapisid} {origin}".encode()).hexdigest()
    return f"SAPISIDHASH {timestamp}_{sha1_hash}"


def _extract_sapisid_from_cookies(cookie_str: str) -> str | None:
    for cookie in cookie_str.split(";"):
        if "=" in cookie:
            name, value = cookie.strip().split("=", 1)
            if name.strip() in ("SAPISID", "__Secure-1PAPISID", "__Secure-3PAPISID"):
                return value.strip()
    return None


def _cookies_from_json(raw: str) -> str:
    """Formato EditThisCookie: [{"name": ..., "value": ...}]."""
    try:
        items = json.loads(raw)
    except ValueError:
        return raw
    parts = [
        f"{c['name']}={c['value']}"
        for c in items
        if isinstance(c, dict) and "name" in c and "value" in c
    ]
    return "; ".join(parts)


def _build_headers_from_cookies(cookie_string: str) -> str:
    cookie_str = cookie_string.strip()
    if cookie_str.startswith("["):
        cookie_str = _cookies_from_json(cookie_str)
    # Una cookie copiada como "Cookie: ..." en una sola línea
    if cookie_str.lower().startswith("cookie:"):
        cookie_str = cookie_str.split(":", 1)[1].strip()

    sapisid = _extract_sapisid_from_cookies(cookie_str)
    authorization = _generate_sapisid_hash(sapisid) if sapisid else ""
    if not sapisid:
        logger.warning("No se encontró SAPISID en las cookies")

    return "\n".join([
        f"Cookie: {cookie_str}",
        f"Authorization: {authorization}",
        "User-Agent: Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Accept: */*",
        "Accept-Language: es-ES,es;q=0.9,en;q=0.8",
        "X-Goog-AuthUser: 0",
        "x-origin: https://music.youtube.com",
        "Origin: https://music.youtube.com",
        "Referer: https://music.youtube.com/",
    ])


def _detect_input_type(input_str: str) -> str:
    stripped = input_str.strip()
    if stripped.startswith("["):
        return "cookies_json"
    lines = stripped.split("\n")
    if len(lines) > 1:
        colon_lines = sum(1 for line in lines if ":" in line and not line.strip().lower().startswith("cookie"))
        if colon_lines >= 2:
            return "headers"
    if any(c in stripped for c in ("SAPISID", "HSID", "SSID", "__Secure-")):
        return "cookies_string"
    return "headers"


def _parse_headers_to_auth(headers_raw: str) -> dict:
    headers: dict[str, str] = {}
    cookie = ""
    for line in headers_raw.strip().split("\n"):
        if ":" in line:
            key, value = line.split(":", 1)
            key, value = key.strip(), value.strip()
            if key.lower() == "cookie":
                cookie = value
            else:
                headers[key.lower()] = value

    authorization = headers.get("authorization", "")
    if not authorization and cookie:
        sapisid = _extract_sapisid_from_cookies(cookie)
        if sapisid:
            authorization = _generate_sapisid_hash(sapisid)

    return {
        "accept": "*/*",
        "accept-language": headers.get("accept-language", "en-US,en;q=0.9"),
        "authorization": authorization,
        "content-type": "application/json",
        "cookie": cookie,
        "user-agent": headers.get(
            "user-agent",
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36",
        ),
        "x-goog-authuser": headers.get("x-goog-authuser", "0"),
        "x-origin": "https://music.youtube.com",
    }


def save_credentials(headers_raw: str, user: User | None = None) -> dict:
    """Guardar credenciales a partir de headers, cookies string o JSON de EditThisCookie."""
    from ytmusicapi import setup

    user = _user(user)
    auth_file = user.auth_file
    auth_file.parent.mkdir(parents=True, exist_ok=True)
    tmp_file = auth_file.with_suffix(".json.tmp")
    try:
        input_type = _detect_input_type(headers_raw)
        logger.info("Login: tipo de entrada detectado=%s, longitud=%d", input_type, len(headers_raw))
        if input_type in ("cookies_json", "cookies_string"):
            headers_raw = _build_headers_from_cookies(headers_raw)

        try:
            setup(filepath=str(tmp_file), headers_raw=headers_raw)
        except Exception as setup_error:
            logger.info("ytmusicapi.setup falló (%s); usando parser propio", type(setup_error).__name__)
            with open(tmp_file, "w", encoding="utf-8") as f:
                json.dump(_parse_headers_to_auth(headers_raw), f, indent=2)

        with open(tmp_file, "r", encoding="utf-8") as f:
            content = f.read()
        if not json.loads(content).get("cookie"):
            raise ValueError("No se encontró ninguna cookie en los datos pegados")

        ytmusic = YTMusic(content)
        try:
            ytmusic.get_library_playlists(limit=1)
        except Exception as e:
            raise ValueError(
                "Autenticación fallida. Las cookies pueden estar incompletas o expiradas."
            ) from e

        tmp_file.replace(auth_file)
        _backup_file(user).unlink(missing_ok=True)
        _invalidate(user)
        _set_status(user, expired=False)
        logger.info("Credenciales de YouTube Music guardadas (%s)", user.name)
        return {"success": True, "message": "Autenticación guardada correctamente"}
    except Exception as e:
        logger.warning("Login fallido: %s", e)
        error_msg = str(e)
        if isinstance(e, KeyError) or "KeyError" in error_msg:
            error_msg = "Cookies incompletas. Asegúrate de copiar TODAS las cookies de music.youtube.com"
        return {"success": False, "message": f"Error: {error_msg}"}
    finally:
        try:
            tmp_file.unlink(missing_ok=True)
        except OSError:
            pass


def _backup_file(user: User):
    return user.auth_file.with_name(user.auth_file.name + ".bak")


def can_restore(user: User | None = None) -> bool:
    return _backup_file(_user(user)).exists()


def logout(user: User | None = None) -> dict:
    """Desconecta YouTube Music guardando una copia para poder deshacerlo."""
    user = _user(user)
    try:
        if user.auth_file.exists():
            user.auth_file.replace(_backup_file(user))
        _invalidate(user)
        db.execute("DELETE FROM auth_status WHERE user_id=?", (user.id,))
        return {"success": True, "message": "Sesión cerrada correctamente"}
    except OSError as e:
        logger.error("Error al cerrar sesión: %s", e)
        return {"success": False, "message": "Error al cerrar sesión"}


def restore(user: User | None = None) -> dict:
    """Recupera las credenciales guardadas al desconectar."""
    user = _user(user)
    backup = _backup_file(user)
    if not backup.exists():
        return {"success": False, "message": "No hay credenciales anteriores que restaurar"}
    if user.auth_file.exists():
        return {"success": False, "message": "Ya hay una sesión activa"}
    backup.replace(user.auth_file)
    _invalidate(user)
    check_credentials(user)
    return {"success": True, "message": "Sesión anterior restaurada"}


def _set_status(user: User, expired: bool) -> None:
    db.execute(
        "INSERT INTO auth_status(user_id, expired, last_check) VALUES(?,?,?) "
        "ON CONFLICT(user_id) DO UPDATE SET expired=excluded.expired, last_check=excluded.last_check",
        (user.id, int(expired), db.now_iso()),
    )


def _stored_status(user: User) -> tuple[bool, str | None]:
    row = db.query_one("SELECT expired, last_check FROM auth_status WHERE user_id=?", (user.id,))
    return (bool(row["expired"]), row["last_check"]) if row else (False, None)


_NETWORK_HINTS = ("timeout", "timed out", "connection", "temporarily", "name resolution", "max retries")


def check_credentials(user: User | None = None) -> bool | None:
    """Comprueba contra YouTube si las cookies siguen siendo válidas.

    Devuelve True/False, o None si no hay credenciales o el fallo no es concluyente (red).
    Notifica cuando pasan de válidas a caducadas.
    """
    user = _user(user)
    if not is_authenticated(user):
        return None
    yt = get_authenticated_ytmusic(user)
    was_expired, _ = _stored_status(user)
    if yt is None:
        valid = False
    else:
        try:
            yt.get_library_playlists(limit=1)
            valid = True
        except Exception as e:
            text = f"{type(e).__name__}: {e}".lower()
            if any(w in text for w in _NETWORK_HINTS):
                logger.info("Comprobación de cookies no concluyente (%s): %s", user.name, e)
                return None
            valid = False
    _set_status(user, expired=not valid)
    if not valid and not was_expired:
        logger.warning("Las cookies de YouTube Music de %s han caducado", user.name)
        from services import notify

        notify.send_event(
            "cookies_expired",
            "Cookies de YouTube Music caducadas",
            f"Las credenciales de YouTube Music de «{user.name}» ya no son válidas. Vuelve a iniciar sesión.",
        )
    return valid


def check_all_users() -> None:
    from services.users import all_known_users

    for user in all_known_users():
        try:
            check_credentials(user)
        except Exception:
            logger.exception("Error comprobando cookies de %s", user.name)


def get_auth_status(user: User | None = None) -> dict:
    user = _user(user)
    expired, last_check = _stored_status(user)
    base = {"expired": False, "last_check": last_check, "can_restore": can_restore(user)}
    if not is_authenticated(user):
        return {"authenticated": False, "message": "No autenticado", **base}
    if get_authenticated_ytmusic(user) is None:
        return {"authenticated": False, "message": "Credenciales inválidas o expiradas", **base, "expired": True}
    if expired:
        return {"authenticated": True, "message": "Las cookies han caducado; vuelve a iniciar sesión",
                **base, "expired": True}
    return {"authenticated": True, "message": "Autenticado", **base}
