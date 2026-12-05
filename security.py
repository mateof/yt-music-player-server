"""Utilidades de seguridad: token de API, rutas seguras y cabeceras de descarga."""

import re
from pathlib import Path
from urllib.parse import quote, urlparse

from fastapi import HTTPException, Request

VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")


async def require_api_key(request: Request):
    """Dependencia global: identifica al usuario por X-API-Key (o ?api_key= solo para medios).

    - En la URL (`?api_key=`) solo valen tokens de medios (caducan y solo sirven para audio, carátulas
      y descargas) o, para clientes antiguos, el token de verdad en esas mismas rutas de medios (GET).
      Las URLs acaban en logs de proxies e historiales: el token de verdad no debe ir en ellas.
    - Un API_TOKEN corto (< 24 caracteres) solo vale desde la red local.

    Es async para que el usuario (contextvar) se propague a los endpoints
    síncronos que FastAPI ejecuta en el threadpool.
    """
    import config
    from services import hardening, media_tokens, users
    from services.ratelimit import client_ip

    ip = client_ip(request)
    header = request.headers.get("x-api-key") or ""
    query = request.query_params.get("api_key") or ""
    provided = header or query
    if not header and query and media_tokens.is_media_token(query):
        # Token de medios: solo audio/carátulas/descargas, caduca y no sirve para nada más
        user = media_tokens.verify(query, request.method, request.url.path)
    elif not header and query and not (request.method in ("GET", "HEAD") and media_tokens.is_media_path(request.url.path)):
        raise HTTPException(status_code=401, detail="El token va en la cabecera X-API-Key, no en la URL")
    else:
        user = users.resolve_token(provided)
    if user is None:
        if provided:
            hardening.record_auth_failure(ip, "api")
        raise HTTPException(status_code=401, detail="API key inválida o ausente")
    if user.id == users.ADMIN_ID and provided == config.API_TOKEN and hardening.weak_secret_outside_lan(request.client.host if request.client else None, provided):
        raise HTTPException(status_code=401, detail="API_TOKEN demasiado corto: solo se acepta desde la red local")
    request.state.user = user
    users.set_current_user(user)
    return user


def require_admin(request: Request) -> None:
    user = getattr(request.state, "user", None)
    if user is None:  # nunca se debe llegar aquí sin require_api_key
        raise HTTPException(status_code=401, detail="API key inválida o ausente")
    if not user.is_admin:
        raise HTTPException(status_code=403, detail="Se requieren permisos de administrador")


def per_user_limit(limiter):
    """Dependencia: límite de peticiones por usuario (para lo que lanza yt-dlp o ffmpeg)."""

    def _dep(request: Request) -> None:
        user = getattr(request.state, "user", None)
        if not limiter.hit(user.id if user else "anon"):
            raise HTTPException(status_code=429, detail="Demasiadas peticiones, espera un momento")

    return _dep


_IMAGE_HOSTS = re.compile(r"(^|\.)(ytimg\.com|googleusercontent\.com|ggpht\.com|youtube\.com)$")


def safe_image_url(url: str | None) -> str | None:
    """Miniatura solo si es https de YouTube/Google (evita que un invitado meta URLs de rastreo)."""
    if not url:
        return None
    try:
        parsed = urlparse(url)
    except ValueError:
        return None
    if parsed.scheme != "https" or not _IMAGE_HOSTS.search(parsed.hostname or ""):
        return None
    return url


def validate_video_id(video_id: str) -> str:
    if not VIDEO_ID_RE.match(video_id):
        raise HTTPException(status_code=400, detail="videoId inválido")
    return video_id


def safe_path(base: Path, *parts: str) -> Path:
    """Unir partes a `base` garantizando que el resultado queda dentro de `base`.

    Lanza 400 si alguna parte es vacía, contiene separadores o sale del directorio.
    """
    base_resolved = base.resolve()
    for part in parts:
        if not part or part in (".", "..") or "/" in part or "\\" in part or "\x00" in part:
            raise HTTPException(status_code=400, detail="Nombre de archivo o carpeta inválido")
    target = base_resolved.joinpath(*parts).resolve()
    if target == base_resolved or base_resolved not in target.parents:
        raise HTTPException(status_code=400, detail="Ruta fuera del directorio permitido")
    return target


def content_disposition(filename: str, disposition: str = "attachment") -> str:
    """Cabecera Content-Disposition válida para cualquier nombre (RFC 6266 / 5987)."""
    ascii_name = filename.encode("ascii", "ignore").decode("ascii")
    ascii_name = re.sub(r'["\\\r\n]', "_", ascii_name).strip() or "download"
    return f"{disposition}; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(filename, safe='')}"
