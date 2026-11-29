"""Descarga y extracción de audio con yt-dlp."""

import logging
import os
import re
import shutil
import tempfile
import threading
import time
from pathlib import Path

import yt_dlp
from yt_dlp.postprocessor.metadataparser import MetadataParserPP

from config import DATA_DIR, content_type_for
from services import activity

logger = logging.getLogger(__name__)

TMP_DIR = DATA_DIR / "_tmp"

# m4a primero: compatible con Safari/iOS; si no existe, el mejor audio disponible.
AUDIO_FORMAT = "bestaudio[ext=m4a]/bestaudio/best"

_BASE_OPTS = {
    "quiet": True,
    "no_warnings": True,
    "noprogress": True,  # sin barras de progreso en los logs
    "noplaylist": True,
    "retries": 3,
    "fragment_retries": 3,
    # Runtime JS para los retos de YouTube (yt-dlp-ejs). Se usa el primero disponible.
    "js_runtimes": {"deno": {}, "node": {}},
}

# Caché en memoria de URL directas (caducan a las ~6 h; usamos 1 h).
_STREAM_INFO_TTL = 3600
_stream_info_cache: dict[str, tuple[float, dict]] = {}
_stream_info_lock = threading.Lock()


def _watch_url(video_id: str) -> str:
    return f"https://music.youtube.com/watch?v={video_id}"


def _tmp_dir() -> str:
    TMP_DIR.mkdir(parents=True, exist_ok=True)
    return tempfile.mkdtemp(dir=TMP_DIR)


def ytdlp_version() -> str:
    return yt_dlp.version.__version__


def sanitize_filename(filename: str, max_len: int = 200) -> str:
    """Nombre de archivo válido en Windows/Linux."""
    filename = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", filename).strip(". ")
    return filename[:max_len] or "audio"


def get_audio_stream_url(video_id: str) -> dict:
    """URL directa del mejor audio (cacheada en memoria)."""
    now = time.time()
    with _stream_info_lock:
        cached = _stream_info_cache.get(video_id)
        if cached and now - cached[0] < _STREAM_INFO_TTL:
            return cached[1]

    with activity.track("extract", video_id) as op:
        with yt_dlp.YoutubeDL({**_BASE_OPTS, "format": AUDIO_FORMAT}) as ydl:
            info = ydl.extract_info(_watch_url(video_id), download=False)
        op.title = info.get("title") or op.title

        fmt = info
        if info.get("requested_formats"):
            fmt = info["requested_formats"][0]
        url = fmt.get("url")
        if not url:
            raise RuntimeError("No se encontró ningún formato de audio")
        op.total = fmt.get("filesize") or fmt.get("filesize_approx")
        abr = f"{round(fmt['abr'])} kbps" if fmt.get("abr") else None
        op.detail = " · ".join(str(x) for x in (fmt.get("ext"), fmt.get("acodec"), abr) if x)

    ext = fmt.get("ext") or info.get("ext") or "webm"
    result = {
        "url": url,
        "ext": ext,
        "contentType": content_type_for(ext),
        "httpHeaders": fmt.get("http_headers") or info.get("http_headers") or {},
        "filesize": fmt.get("filesize") or fmt.get("filesize_approx"),
        # YouTube no sirve la URL antes de este instante (epoch, s)
        "availableAt": fmt.get("available_at") or info.get("available_at") or 0,
        "duration": info.get("duration", 0),
        "title": info.get("title", "Unknown"),
    }
    with _stream_info_lock:
        _stream_info_cache[video_id] = (now, result)
        # Evitar crecimiento indefinido
        if len(_stream_info_cache) > 500:
            for key, (ts, _) in list(_stream_info_cache.items()):
                if now - ts >= _STREAM_INFO_TTL:
                    _stream_info_cache.pop(key, None)
    return result


def invalidate_stream_url(video_id: str) -> None:
    with _stream_info_lock:
        _stream_info_cache.pop(video_id, None)


# Descargas de audio en curso (video_id -> carpeta temporal) para poder servirlas
# mientras se descargan (ver routers/stream.py).
_active_downloads: dict[str, str] = {}
_active_lock = threading.Lock()


def download_progress_file(video_id: str) -> Path | None:
    """Fichero que se está escribiendo para `video_id` (``<id>.<ext>.part`` o ya renombrado)."""
    with _active_lock:
        folder = _active_downloads.get(video_id)
    if not folder:
        return None
    try:
        names = os.listdir(folder)
    except OSError:
        return None
    for name in sorted(names, key=lambda n: not n.endswith(".part")):
        if name.startswith(video_id + ".") and "-Frag" not in name and not name.endswith((".ytdl", ".json")):
            return Path(folder) / name
    return None


def download_audio_to(video_id: str, dest_dir: Path) -> Path:
    """Descarga el audio original (sin recodificar) en `dest_dir/<video_id>.<ext>`.

    Sin "fixup": el fichero final es byte a byte lo que se va escribiendo en el ``.part``
    (y lo mismo que sirve el proxy de YouTube), así se puede reproducir mientras baja.
    """
    temp_dir = _tmp_dir()
    with _active_lock:
        _active_downloads[video_id] = temp_dir
    op = activity.start("download", video_id)
    try:
        opts = {
            **_BASE_OPTS,
            "format": AUDIO_FORMAT,
            "outtmpl": os.path.join(temp_dir, "%(id)s.%(ext)s"),
            "fixup": "never",
            "progress_hooks": [activity.progress_hook(op)],
        }
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.extract_info(_watch_url(video_id), download=True)

        downloaded = next((f for f in os.listdir(temp_dir) if f.startswith(video_id)), None)
        if not downloaded:
            raise RuntimeError("No se pudo descargar el audio")

        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / downloaded
        shutil.move(os.path.join(temp_dir, downloaded), dest)
        activity.finish(op, detail=dest.suffix.lstrip("."))
        return dest
    except BaseException as e:
        activity.fail(op, e)
        raise
    finally:
        with _active_lock:
            if _active_downloads.get(video_id) == temp_dir:
                _active_downloads.pop(video_id, None)
        shutil.rmtree(temp_dir, ignore_errors=True)


def _sponsorblock_enabled() -> bool:
    try:
        from services.sponsorblock import server_settings

        return bool(server_settings()["sponsorblock_downloads"])
    except Exception:
        return False


# Formatos de descarga al servidor (Ajustes → Servidor). YouTube sirve AAC ~128 kbps (m4a) y
# Opus ~130-160 kbps: «m4a» y «opus» lo guardan tal cual (sin recodificar, sin pérdida extra);
# «mp3» y «aac» recodifican al bitrate elegido (subirlo no añade calidad, solo tamaño).
DOWNLOAD_FORMATS = {
    "mp3": {"codec": "mp3", "source": "bestaudio/best", "ext": "mp3",
            "bitrates": (128, 160, 192, 256, 320), "default": 320},
    "aac": {"codec": "aac", "source": "bestaudio[acodec=opus]/bestaudio/best", "ext": "m4a",
            "bitrates": (96, 128, 160, 192, 256), "default": 192},
    "m4a": {"codec": "m4a", "source": "bestaudio[ext=m4a]/bestaudio/best", "ext": "m4a",
            "bitrates": (), "default": None},
    "opus": {"codec": "opus", "source": "bestaudio[acodec=opus]/bestaudio/best", "ext": "opus",
             "bitrates": (), "default": None},
}
DEFAULT_FORMAT = "mp3"


def resolve_format(fmt: str | None = None, bitrate: int | None = None) -> tuple[str, int | None]:
    """(formato, bitrate) válidos; por defecto, los del ajuste del servidor."""
    if fmt is None:
        try:
            from services.sponsorblock import server_settings

            settings = server_settings()
            fmt, bitrate = settings["download_format"], settings["download_bitrate"]
        except Exception:
            fmt, bitrate = DEFAULT_FORMAT, None
    spec = DOWNLOAD_FORMATS.get(fmt) or DOWNLOAD_FORMATS[DEFAULT_FORMAT]
    fmt = fmt if fmt in DOWNLOAD_FORMATS else DEFAULT_FORMAT
    if not spec["bitrates"]:
        return fmt, None
    return fmt, bitrate if bitrate in spec["bitrates"] else spec["default"]


def format_label(fmt: str, bitrate: int | None) -> str:
    return f"{fmt} {bitrate} kbps" if bitrate else f"{fmt} (original)"


# Conversiones a la vez (ffmpeg usa mucha CPU): el resto espera su turno
_mp3_slots = threading.BoundedSemaphore(int(os.getenv("MAX_PARALLEL_MP3", "4") or 4))


def download_track(video_id: str, sponsorblock: bool | None = None,
                   fmt: str | None = None, bitrate: int | None = None) -> tuple[str, str]:
    """Descarga `video_id` en el formato del servidor (o el indicado) con etiquetas y carátula.

    Devuelve (ruta_temporal, nombre_sugerido). El llamador borra la carpeta con cleanup_temp.
    """
    if not _mp3_slots.acquire(timeout=300):
        raise RuntimeError("El servidor está ocupado convirtiendo otras canciones; inténtalo en un rato")
    try:
        return _download_track(video_id, sponsorblock, *resolve_format(fmt, bitrate))
    finally:
        _mp3_slots.release()


def download_as_mp3(video_id: str, sponsorblock: bool | None = None) -> tuple[str, str]:
    """Compatibilidad: MP3 320 kbps."""
    return download_track(video_id, sponsorblock, "mp3", 320)


def _download_track(video_id: str, sponsorblock: bool | None, fmt: str, bitrate: int | None) -> tuple[str, str]:
    """Si `sponsorblock` (por defecto, el ajuste del servidor) elimina las partes no
    musicales (categoría music_offtopic de SponsorBlock)."""
    if sponsorblock is None:
        sponsorblock = _sponsorblock_enabled()
    spec = DOWNLOAD_FORMATS[fmt]
    label = format_label(fmt, bitrate)
    temp_dir = _tmp_dir()
    op = activity.start("mp3", video_id)
    op.detail = label
    opts = {
        **_BASE_OPTS,
        "format": spec["source"],
        "progress_hooks": [activity.progress_hook(op)],
        "postprocessor_hooks": [activity.postprocessor_hook(op)],
        "outtmpl": os.path.join(temp_dir, "%(id)s.%(ext)s"),
        "writethumbnail": True,
        "postprocessors": [
            # Año de publicación real (no el de subida del vídeo) y sin la descripción larga
            {
                "key": "MetadataParser",
                "when": "pre_process",
                "actions": [
                    (MetadataParserPP.interpretter, "%(release_year|)s", "%(meta_date)s"),
                    (MetadataParserPP.interpretter, "", "(?P<meta_description>)"),
                    (MetadataParserPP.interpretter, "", "(?P<meta_synopsis>)"),
                ],
            },
            *(
                [{"key": "SponsorBlock", "categories": ["music_offtopic"], "when": "after_filter"}]
                if sponsorblock else []
            ),
            {"key": "FFmpegExtractAudio", "preferredcodec": spec["codec"],
             "preferredquality": str(bitrate) if bitrate else None},
            *(
                [{"key": "ModifyChapters", "remove_sponsor_segments": ["music_offtopic"]}]
                if sponsorblock else []
            ),
            {"key": "FFmpegThumbnailsConvertor", "format": "jpg", "when": "before_dl"},
            {"key": "FFmpegMetadata", "add_metadata": True},
            {"key": "EmbedThumbnail", "already_have_thumbnail": False},
        ],
        # Carátula cuadrada en lugar de la miniatura 16:9 del vídeo
        "postprocessor_args": {
            "thumbnailsconvertor+ffmpeg_o": ["-vf", r"crop=min(iw\,ih):min(iw\,ih)"],
        },
    }
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(_watch_url(video_id), download=True)
    except BaseException as e:
        activity.fail(op, e)
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise

    ext = "." + spec["ext"]
    audio = next((f for f in os.listdir(temp_dir) if f.endswith(ext) and ".orig." not in f), None)
    if not audio:
        shutil.rmtree(temp_dir, ignore_errors=True)
        error = RuntimeError(f"No se pudo convertir a {spec['ext'].upper()}. Comprueba que ffmpeg está instalado.")
        activity.fail(op, error)
        raise error
    activity.finish(op, detail=label)

    title = info.get("title") or video_id
    artist = info.get("artist") or info.get("creator") or ""
    if isinstance(artist, list):
        artist = ", ".join(artist)
    filename = sanitize_filename(f"{artist} - {title}" if artist else title) + ext
    return os.path.join(temp_dir, audio), filename


def cleanup_temp(path: str) -> None:
    """Borra el directorio temporal que contiene `path`."""
    temp_dir = os.path.dirname(path)
    if Path(temp_dir).resolve().parent == TMP_DIR.resolve():
        shutil.rmtree(temp_dir, ignore_errors=True)
