"""Servicio de autenticación para YouTube Music.

Nunca se registran en logs cookies, cabeceras ni el contenido de browser.json.
"""

import hashlib
import json
import logging
import threading
import time

from ytmusicapi import YTMusic

from config import AUTH_FILE

logger = logging.getLogger(__name__)

_lock = threading.Lock()
_cached: tuple[float, YTMusic] | None = None  # (mtime, instancia)


def _read_auth() -> dict | None:
    try:
        with open(AUTH_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def is_authenticated() -> bool:
    """Hay credenciales sólo si browser.json existe y contiene una cookie."""
    data = _read_auth()
    return bool(data and str(data.get("cookie", "")).strip())


def get_authenticated_ytmusic() -> YTMusic | None:
    """Instancia autenticada, cacheada mientras browser.json no cambie."""
    global _cached
    if not is_authenticated():
        return None
    try:
        mtime = AUTH_FILE.stat().st_mtime
    except OSError:
        return None
    with _lock:
        if _cached and _cached[0] == mtime:
            return _cached[1]
        try:
            with open(AUTH_FILE, "r", encoding="utf-8") as f:
                instance = YTMusic(f.read())
        except Exception as e:  # credenciales corruptas
            logger.warning("No se pudo crear YTMusic autenticado: %s", type(e).__name__)
            _cached = None
            return None
        _cached = (mtime, instance)
        return instance


def _invalidate() -> None:
    global _cached
    with _lock:
        _cached = None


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


def save_credentials(headers_raw: str) -> dict:
    """Guardar credenciales a partir de headers, cookies string o JSON de EditThisCookie."""
    from ytmusicapi import setup

    AUTH_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp_file = AUTH_FILE.with_suffix(".json.tmp")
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

        tmp_file.replace(AUTH_FILE)
        _invalidate()
        logger.info("Credenciales guardadas correctamente")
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


def logout() -> dict:
    try:
        AUTH_FILE.unlink(missing_ok=True)
        _invalidate()
        return {"success": True, "message": "Sesión cerrada correctamente"}
    except OSError as e:
        logger.error("Error al cerrar sesión: %s", e)
        return {"success": False, "message": "Error al cerrar sesión"}


def get_auth_status() -> dict:
    if not is_authenticated():
        return {"authenticated": False, "message": "No autenticado"}
    if get_authenticated_ytmusic() is None:
        return {"authenticated": False, "message": "Credenciales inválidas o expiradas"}
    return {"authenticated": True, "message": "Autenticado"}
