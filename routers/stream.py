"""Streaming y descarga de audio."""

import asyncio
import logging
import threading
import time
from pathlib import Path

import httpx
from fastapi import APIRouter, BackgroundTasks, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, StreamingResponse
from starlette.background import BackgroundTask

from config import content_type_for
from security import content_disposition, validate_video_id
from services.cache import ensure_cached, get_cache_settings, get_cached_path, is_filling
from services.downloader import (
    cleanup_temp,
    download_as_mp3,
    download_audio_to,
    get_audio_stream_url,
    invalidate_stream_url,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["stream"])

_UPSTREAM_ATTEMPTS = 3
_UPSTREAM_RETRY_DELAY = 1.0
_MAX_AVAILABLE_WAIT = 60
_PASSTHROUGH_HEADERS = ("content-length", "content-range", "accept-ranges", "last-modified", "etag")
_http = httpx.AsyncClient(timeout=httpx.Timeout(30.0, read=60.0), follow_redirects=True)


def _fill_cache_background(video_id: str) -> None:
    if not get_cache_settings()["enabled"] or is_filling(video_id):
        return
    threading.Thread(
        target=ensure_cached, args=(video_id, download_audio_to), daemon=True, name=f"cache-{video_id}"
    ).start()


def _file_response(path) -> FileResponse:
    # FileResponse de Starlette gestiona Range/206 por sí mismo
    return FileResponse(path, media_type=content_type_for(path.suffix), headers={"Cache-Control": "private, max-age=3600"})


async def _open_upstream(video_id: str, range_header: str | None) -> tuple[httpx.Response, dict]:
    info = await run_in_threadpool(get_audio_stream_url, video_id)
    wait = info.get("availableAt", 0) - time.time()
    if wait > 0:
        await asyncio.sleep(min(wait + 0.2, _MAX_AVAILABLE_WAIT))
    headers = {k: v for k, v in info["httpHeaders"].items() if k.lower() not in ("range", "accept-encoding")}
    if range_header:
        headers["Range"] = range_header
    request = _http.build_request("GET", info["url"], headers=headers)
    response = await _http.send(request, stream=True)
    return response, info


@router.get("/stream/{video_id}")
async def stream_audio(video_id: str, request: Request):
    """Audio con soporte de Range.

    - Si está en caché: se sirve el fichero (Range nativo).
    - Si no: se hace de proxy del stream de YouTube (arranque inmediato, seek
      mediante Range) mientras se rellena la caché en segundo plano.
    - Si YouTube rechaza el proxy: se espera a la descarga completa.
    """
    validate_video_id(video_id)

    cached = get_cached_path(video_id)
    if cached:
        return _file_response(cached)

    range_header = request.headers.get("range")
    upstream = None
    info = None
    try:
        # Tras esperar a available_at, un 403 puntual se reintenta con la misma URL
        # y, si persiste, con una URL nueva.
        for attempt in range(_UPSTREAM_ATTEMPTS):
            upstream, info = await _open_upstream(video_id, range_header)
            if upstream.status_code != 403 or attempt == _UPSTREAM_ATTEMPTS - 1:
                break
            await upstream.aclose()
            if attempt == _UPSTREAM_ATTEMPTS - 2:
                invalidate_stream_url(video_id)
            await asyncio.sleep(_UPSTREAM_RETRY_DELAY)
    except Exception as e:
        logger.warning("Stream %s: no se pudo abrir el origen (%s)", video_id, e)
        upstream = None

    if upstream is not None and upstream.status_code in (200, 206):
        _fill_cache_background(video_id)
        headers = {k: upstream.headers[k] for k in _PASSTHROUGH_HEADERS if k in upstream.headers}
        headers.setdefault("accept-ranges", "bytes")
        headers["Cache-Control"] = "no-store"
        return StreamingResponse(
            upstream.aiter_raw(),
            status_code=upstream.status_code,
            media_type=info["contentType"],
            headers=headers,
            background=BackgroundTask(upstream.aclose),
        )

    if upstream is not None:
        logger.warning("Stream %s: origen respondió %s, descargando completo", video_id, upstream.status_code)
        await upstream.aclose()

    # Plan B: descarga completa a la caché (o a temporal si la caché está desactivada)
    if get_cache_settings()["enabled"]:
        path = await run_in_threadpool(ensure_cached, video_id, download_audio_to)
        if path:
            return _file_response(path)
        raise HTTPException(status_code=502, detail="No se pudo obtener el audio de YouTube")

    import tempfile

    from services.downloader import TMP_DIR

    TMP_DIR.mkdir(parents=True, exist_ok=True)
    temp_dir = tempfile.mkdtemp(dir=TMP_DIR)
    try:
        path = await run_in_threadpool(download_audio_to, video_id, Path(temp_dir))
    except Exception as e:
        cleanup_temp(str(Path(temp_dir) / "x"))
        logger.warning("Stream %s: descarga fallida: %s", video_id, e)
        raise HTTPException(status_code=502, detail="No se pudo obtener el audio de YouTube")
    response = _file_response(path)
    response.background = BackgroundTask(cleanup_temp, str(path))
    return response


@router.post("/prefetch/{video_id}", status_code=202)
def prefetch(video_id: str):
    """Prepara una canción (p. ej. la siguiente de la cola): extrae la URL y la descarga a la caché.

    YouTube impone una espera de hasta ~30 s antes de servir el audio, así que
    precargar evita esa espera al pasar de canción.
    """
    validate_video_id(video_id)
    if get_cached_path(video_id):
        return {"status": "cached"}
    if not get_cache_settings()["enabled"]:
        threading.Thread(target=_safe_extract, args=(video_id,), daemon=True).start()
        return {"status": "extracting"}
    _fill_cache_background(video_id)
    return {"status": "queued"}


def _safe_extract(video_id: str) -> None:
    try:
        get_audio_stream_url(video_id)
    except Exception as e:
        logger.debug("Prefetch %s: %s", video_id, e)


@router.get("/stream-info/{video_id}")
def get_stream_info(video_id: str):
    validate_video_id(video_id)
    info = get_audio_stream_url(video_id)
    return {k: info[k] for k in ("url", "contentType", "duration", "title")}


@router.get("/download/{video_id}")
def download_audio(video_id: str, background_tasks: BackgroundTasks):
    """MP3 320 kbps con etiquetas ID3 y carátula. Requiere ffmpeg."""
    validate_video_id(video_id)
    mp3_path, filename = download_as_mp3(video_id)
    background_tasks.add_task(cleanup_temp, mp3_path)
    return FileResponse(
        path=mp3_path,
        media_type="audio/mpeg",
        headers={"Content-Disposition": content_disposition(filename)},
    )


@router.get("/download-info/{video_id}")
def get_download_info(video_id: str):
    validate_video_id(video_id)
    info = get_audio_stream_url(video_id)
    return {"url": info["url"], "title": info["title"], "contentType": info["contentType"]}
