"""Utilidades de seguridad: token de API, rutas seguras y cabeceras de descarga."""

import hmac
import re
from pathlib import Path
from urllib.parse import quote

from fastapi import HTTPException, Request

import config

VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")


def require_api_key(request: Request) -> None:
    """Dependencia global: exige X-API-Key o ?api_key= si API_TOKEN está definido."""
    token = config.API_TOKEN
    if not token:
        return
    provided = request.headers.get("x-api-key") or request.query_params.get("api_key") or ""
    if not hmac.compare_digest(provided.encode(), token.encode()):
        raise HTTPException(status_code=401, detail="API key inválida o ausente")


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
