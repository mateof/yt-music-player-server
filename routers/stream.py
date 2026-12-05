"""Streaming y descarga de audio."""

import asyncio
import logging
import threading
import time
from pathlib import Path

import httpx
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, StreamingResponse
from starlette.background import BackgroundTask

from config import content_type_for
from security import content_disposition, per_user_limit, validate_video_id
from services import activity
from services.cache import ensure_cached, get_cache_settings, get_cached_path, is_filling
from services.downloader import (
    cleanup_temp,
    download_audio_to,
    download_progress_file,
    download_track,
    get_audio_stream_url,
    get_video_stream_url,
    invalidate_stream_url,
    stream_format,
)
from services.ratelimit import RateLimiter
from services.video_cache import cached_video, ensure_video

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["stream"])

_UPSTREAM_ATTEMPTS = 3
_UPSTREAM_RETRY_DELAY = 1.0
_MAX_AVAILABLE_WAIT = 60
_PASSTHROUGH_HEADERS = ("content-length", "content-range", "accept-ranges", "last-modified", "etag")
_http = httpx.AsyncClient(timeout=httpx.Timeout(30.0, read=60.0), follow_redirects=True)


# Descargas a la caché en paralelo (precargas incluidas): más saturan la CPU y YouTube nos limita
MAX_PARALLEL_FILLS = 6
_prefetch_limit = [Depends(per_user_limit(RateLimiter(120, 60)))]
_heavy_limit = [Depends(per_user_limit(RateLimiter(20, 60)))]


def _fill_cache_background(video_id: str) -> None:
    if not get_cache_settings()["enabled"] or is_filling(video_id):
        return
    if sum(1 for t in threading.enumerate() if t.name.startswith("cache-")) >= MAX_PARALLEL_FILLS:
        logger.info("Caché: %s no se precarga (ya hay %d descargas en curso)", video_id, MAX_PARALLEL_FILLS)
        return
    threading.Thread(
        target=ensure_cached, args=(video_id, download_audio_to), daemon=True, name=f"cache-{video_id}"
    ).start()


_TAIL_CHUNK = 256 * 1024
_TAIL_POLL = 0.25
_TAIL_START_TIMEOUT = 120


def _read_chunk(path: Path, offset: int) -> bytes:
    try:
        with open(path, "rb") as f:
            f.seek(offset)
            return f.read(_TAIL_CHUNK)
    except OSError:
        return b""


def _range_start(range_header: str | None) -> int:
    if not range_header or not range_header.startswith("bytes="):
        return 0
    try:
        return int(range_header[6:].split("-", 1)[0] or 0)
    except ValueError:
        return 0


async def _tail_download(video_id: str):
    """Envía el audio según lo va escribiendo yt-dlp y termina cuando la descarga acaba."""
    offset = 0
    while True:
        done = not is_filling(video_id)
        path = get_cached_path(video_id) if done else download_progress_file(video_id)
        if path is not None:
            chunk = await run_in_threadpool(_read_chunk, path, offset)
            if chunk:
                offset += len(chunk)
                yield chunk
                continue
        if done:
            return
        await asyncio.sleep(_TAIL_POLL)


async def _progressive_response(video_id: str):
    """Plan B progresivo: arranca la descarga a la caché y la sirve mientras baja.

    Devuelve None si la descarga no llega a empezar. Sin Content-Length ni Range
    (el tamaño final aún no se conoce): el navegador reproduce según llega y puede
    moverse por lo ya descargado; al terminar, la canción queda en caché con Range.
    """
    _fill_cache_background(video_id)
    started_at = time.monotonic()
    deadline = started_at + _TAIL_START_TIMEOUT
    while time.monotonic() < deadline:
        cached = get_cached_path(video_id)
        if cached:
            return _file_response(cached)
        part = download_progress_file(video_id)
        if part is not None:
            try:
                started = part.stat().st_size > 0
            except OSError:
                started = False
            if started:
                ext = Path(part.name.removesuffix(".part")).suffix
                return StreamingResponse(
                    _tail_download(video_id),
                    media_type=content_type_for(ext),
                    headers={"Cache-Control": "no-store", "Accept-Ranges": "none"},
                )
        elif not is_filling(video_id) and time.monotonic() - started_at > 2:
            # el hilo de descarga terminó (o falló) sin llegar a escribir nada
            return None
        await asyncio.sleep(_TAIL_POLL)
    return None


def _file_response(path) -> FileResponse:
    # FileResponse de Starlette gestiona Range/206 por sí mismo
    return FileResponse(path, media_type=content_type_for(path.suffix), headers={"Cache-Control": "private, max-age=3600"})


async def _open_upstream(video_id: str, range_header: str | None, compat: str | None = None) -> tuple[httpx.Response, dict]:
    info = await run_in_threadpool(get_audio_stream_url, video_id, compat)
    wait = info.get("availableAt", 0) - time.time()
    if wait > 0:
        await asyncio.sleep(min(wait + 0.2, _MAX_AVAILABLE_WAIT))
    headers = {k: v for k, v in info["httpHeaders"].items() if k.lower() not in ("range", "accept-encoding")}
    if range_header:
        headers["Range"] = range_header
    request = _http.build_request("GET", info["url"], headers=headers)
    response = await _http.send(request, stream=True)
    return response, info


def _compatible_cache(video_id: str, compat: str | None) -> Path | None:
    """Fichero de la caché, si el cliente lo puede reproducir (con `compat=m4a`, solo m4a)."""
    cached = get_cached_path(video_id)
    if cached and compat == "m4a" and cached.suffix.lower() not in (".m4a", ".mp4"):
        return None
    return cached


@router.get("/preview/{video_id}", dependencies=_heavy_limit)
async def preview_audio(
    video_id: str,
    title: str = Query("", max_length=300),
    artist: str = Query("", max_length=300),
    duration: float | None = Query(None, ge=0, le=36000),
    sources: str = Query("", max_length=40, description="deezer,itunes,youtube (vacío: todas)"),
):
    """Muestra corta de la canción, de la primera fuente elegida que la tenga. Ver services/party_preview."""
    validate_video_id(video_id)
    from services import party_preview

    try:
        path = await run_in_threadpool(party_preview.get_preview, video_id, title, artist, duration,
                                       party_preview.parse_sources(sources))
    except party_preview.PreviewNotFound:
        raise HTTPException(status_code=404, detail="No hay muestra de esta canción")
    except RuntimeError:
        raise HTTPException(status_code=502, detail="No se pudo preparar la muestra")
    return FileResponse(path, media_type=content_type_for(path.suffix), headers={"Cache-Control": "private, max-age=86400"})


@router.get("/stream/{video_id}")
async def stream_audio(video_id: str, request: Request, compat: str | None = Query(None, pattern="^m4a$")):
    """Audio con soporte de Range, en el formato de reproducción del servidor.

    `compat=m4a`: el cliente no reproduce Opus (Safari antiguo, clientes Subsonic): siempre AAC.

    - Si está en caché: se sirve el fichero (Range nativo).
    - Si no: se hace de proxy del stream de YouTube (arranque inmediato, seek
      mediante Range) mientras se rellena la caché en segundo plano.
    - Si YouTube rechaza el proxy: se espera a la descarga completa.
    """
    validate_video_id(video_id)

    cached = _compatible_cache(video_id, compat)
    if cached:
        return _file_response(cached)
    # La caché guarda el formato del servidor: si el cliente necesita otro, el plan B no pasa por ella
    own_format = compat is not None and stream_format(compat) != stream_format()

    range_header = request.headers.get("range")
    upstream = None
    upstream_error = None
    info = None
    try:
        # Tras esperar a available_at, un 403 puntual se reintenta con la misma URL
        # y, si persiste, con una URL nueva.
        for attempt in range(_UPSTREAM_ATTEMPTS):
            upstream, info = await _open_upstream(video_id, range_header, compat)
            if upstream.status_code != 403 or attempt == _UPSTREAM_ATTEMPTS - 1:
                break
            await upstream.aclose()
            if attempt == _UPSTREAM_ATTEMPTS - 2:
                invalidate_stream_url(video_id)
            await asyncio.sleep(_UPSTREAM_RETRY_DELAY)
    except Exception as e:
        logger.warning("Stream %s: no se pudo abrir el origen (%s)", video_id, e)
        upstream = None
        upstream_error = e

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

    # Plan B: descargar a la caché sirviendo el audio mientras baja (si se pide desde el
    # principio); un salto (Range > 0) espera a la descarga completa para servir con Range.
    if get_cache_settings()["enabled"] and not own_format and _range_start(range_header) == 0:
        response = await _progressive_response(video_id)
        if response is not None:
            return response
        cached = get_cached_path(video_id)
        if cached:
            return _file_response(cached)
        raise _stream_failed(video_id, upstream_error)

    if get_cache_settings()["enabled"] and not own_format:
        path = await run_in_threadpool(ensure_cached, video_id, download_audio_to)
        if path:
            return _file_response(path)
        raise _stream_failed(video_id, upstream_error)

    import tempfile

    from services.downloader import TMP_DIR

    TMP_DIR.mkdir(parents=True, exist_ok=True)
    temp_dir = tempfile.mkdtemp(dir=TMP_DIR)
    try:
        path = await run_in_threadpool(download_audio_to, video_id, Path(temp_dir), compat)
    except Exception as e:
        cleanup_temp(str(Path(temp_dir) / "x"))
        logger.warning("Stream %s: descarga fallida: %s", video_id, e)
        raise _stream_failed(video_id, e)
    response = _file_response(path)
    response.background = BackgroundTask(cleanup_temp, str(path))
    return response


def _stream_failed(video_id: str, error: BaseException | None) -> HTTPException:
    """502 con el motivo (el último fallo de yt-dlp de ese vídeo, si lo hay)."""
    failure = activity.for_video(video_id)["lastFailure"]
    if failure is None:
        activity.record_failure("stream", video_id, error or "No se pudo obtener el audio de YouTube")
        failure = activity.for_video(video_id)["lastFailure"] or {}
    return HTTPException(status_code=502, detail={
        "message": "No se pudo obtener el audio de YouTube",
        "reason": failure.get("reason") or "other",
        "error": failure.get("error"),
    })


@router.get("/activity/{video_id}")
def video_activity(video_id: str):
    """Si se está descargando y por qué falló la última vez (para explicarlo en la app)."""
    validate_video_id(video_id)
    out = activity.for_video(video_id)
    out["cached"] = bool(get_cached_path(video_id))
    return out


@router.post("/activity/{video_id}/check", dependencies=_heavy_limit)
def check_video(video_id: str):
    """Prueba la extracción ahora (sin usar la URL guardada) y devuelve el resultado."""
    validate_video_id(video_id)
    invalidate_stream_url(video_id)
    try:
        info = get_audio_stream_url(video_id)
    except Exception:
        failure = activity.for_video(video_id)["lastFailure"] or {}
        return {"ok": False, "videoId": video_id, "reason": failure.get("reason") or "other",
                "error": failure.get("error")}
    return {"ok": True, "videoId": video_id, "title": info.get("title"), "contentType": info.get("contentType"),
            "duration": info.get("duration"), "cached": bool(get_cached_path(video_id))}


@router.post("/prefetch/{video_id}", status_code=202, dependencies=_prefetch_limit)
def prefetch(video_id: str):
    """Prepara una canción (p. ej. la siguiente de la cola): extrae la URL y la descarga a la caché.

    YouTube impone una espera de hasta ~30 s antes de servir el audio, así que
    precargar evita esa espera al pasar de canción.
    """
    validate_video_id(video_id)
    if get_cached_path(video_id):
        return {"status": "cached"}
    if not get_cache_settings()["enabled"]:
        if sum(1 for t in threading.enumerate() if t.name.startswith("extract-")) >= MAX_PARALLEL_FILLS:
            return {"status": "busy"}
        threading.Thread(target=_safe_extract, args=(video_id,), daemon=True, name=f"extract-{video_id}").start()
        return {"status": "extracting"}
    _fill_cache_background(video_id)
    return {"status": "queued"}


def _safe_extract(video_id: str) -> None:
    try:
        get_audio_stream_url(video_id)
    except Exception as e:
        logger.debug("Prefetch %s: %s", video_id, e)


@router.get("/stream/{video_id}/quality")
async def stream_quality(video_id: str, compat: str | None = Query(None, pattern="^m4a$")):
    """Formato y calidad del audio de la canción tal como se sirve: desde la caché del servidor
    (se lee el fichero) o reenviado desde YouTube (el formato que eligió yt-dlp)."""
    from services import audio_quality
    from services.downloader import peek_stream_info

    validate_video_id(video_id)
    cached = _compatible_cache(video_id, compat)
    if cached:
        data = await run_in_threadpool(audio_quality.file_info, cached)
        known = peek_stream_info(video_id, compat)
        data = audio_quality.merge(data, audio_quality.stream_format(known) if known else audio_quality.remembered(video_id))
        data["sizeBytes"] = cached.stat().st_size if cached.exists() else data.get("sizeBytes")
        return {"source": "cache", **data}
    try:
        info = peek_stream_info(video_id, compat) or await run_in_threadpool(get_audio_stream_url, video_id, compat)
    except Exception as e:
        logger.info("Calidad de %s no disponible: %s", video_id, e)
        raise HTTPException(status_code=404, detail="Formato no disponible") from e
    return {"source": "youtube", **audio_quality.stream_format(info)}


@router.get("/stream-info/{video_id}")
def get_stream_info(video_id: str):
    validate_video_id(video_id)
    info = get_audio_stream_url(video_id)
    return {k: info[k] for k in ("url", "contentType", "duration", "title")}


@router.get("/video/{video_id}")
async def stream_video(video_id: str, request: Request):
    """Pista de vídeo (sin audio) para verla mientras suena el audio, con Range.

    Se reenvía desde YouTube sin guardarla. Si YouTube no lo permite, se descarga a disco
    (data/_video, se borra a las pocas horas) y se sirve desde ahí.
    """
    validate_video_id(video_id)
    cached = cached_video(video_id)
    if cached:
        return _file_response(cached)
    try:
        info = await run_in_threadpool(get_video_stream_url, video_id)
    except Exception as e:
        raise _stream_failed(video_id, e)
    if not info:
        raise HTTPException(status_code=404, detail="Este elemento no tiene vídeo")

    range_header = request.headers.get("range")
    upstream = None
    for attempt in range(_UPSTREAM_ATTEMPTS):
        try:
            wait = info.get("availableAt", 0) - time.time()
            if wait > 0:
                await asyncio.sleep(min(wait + 0.2, _MAX_AVAILABLE_WAIT))
            headers = {k: v for k, v in info["httpHeaders"].items() if k.lower() not in ("range", "accept-encoding")}
            if range_header:
                headers["Range"] = range_header
            upstream = await _http.send(_http.build_request("GET", info["url"], headers=headers), stream=True)
        except Exception as e:
            logger.warning("Vídeo %s: no se pudo abrir el origen (%s)", video_id, e)
            upstream = None
            break
        if upstream.status_code in (200, 206) or attempt == _UPSTREAM_ATTEMPTS - 1:
            break
        await upstream.aclose()
        upstream = None
        await asyncio.sleep(_UPSTREAM_RETRY_DELAY)

    if upstream is not None and upstream.status_code in (200, 206):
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
        logger.warning("Vídeo %s: origen respondió %s, descargando a disco", video_id, upstream.status_code)
        await upstream.aclose()
    try:
        path = await run_in_threadpool(ensure_video, video_id)
    except Exception as e:
        raise _stream_failed(video_id, e)
    return _file_response(path)


@router.get("/video/{video_id}/info")
def video_info(video_id: str):
    """¿Tiene vídeo de verdad? Y su tamaño (para reservar el hueco en la app)."""
    validate_video_id(video_id)
    try:
        info = get_video_stream_url(video_id)
    except Exception:
        info = None
    # Las canciones sin videoclip (art tracks) traen un «vídeo» cuadrado con la carátula fija
    if not info or (info.get("width") and info.get("width") == info.get("height")):
        return {"hasVideo": False}
    return {"hasVideo": True, "width": info.get("width"), "height": info.get("height")}


@router.get("/download/{video_id}", dependencies=_heavy_limit)
def download_audio(video_id: str, background_tasks: BackgroundTasks,
                   media: str = Query("audio", pattern="^(audio|video)$")):
    """Audio en el formato de descarga del servidor (MP3 320 kbps por defecto) con etiquetas y
    carátula, o con `media=video` el vídeo con su audio (mp4). Requiere ffmpeg."""
    validate_video_id(video_id)
    path, filename = download_track(video_id, media=media)
    background_tasks.add_task(cleanup_temp, path)
    return FileResponse(
        path=path,
        media_type=content_type_for(Path(path).suffix),
        headers={"Content-Disposition": content_disposition(filename)},
    )


@router.get("/download-info/{video_id}")
def get_download_info(video_id: str):
    validate_video_id(video_id)
    info = get_audio_stream_url(video_id)
    return {"url": info["url"], "title": info["title"], "contentType": info["contentType"]}
