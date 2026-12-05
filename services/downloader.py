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

# Formato de reproducción (Ajustes → Servidor): el audio original de YouTube, sin recodificar.
# m4a (AAC): se reproduce en cualquier sitio. Opus (webm): algo más de calidad a la misma tasa.
# Si no existe el preferido, el mejor audio disponible.
STREAM_FORMATS = {
    "m4a": "bestaudio[ext=m4a]/bestaudio/best",
    "opus": "bestaudio[acodec=opus]/bestaudio/best",
}
DEFAULT_STREAM_FORMAT = "m4a"
AUDIO_FORMAT = STREAM_FORMATS["m4a"]  # compatibilidad
# Con YouTube Music Premium (ver services/premium.py): ~256 kbps
_PREMIUM_FIRST = {"m4a": "141/", "opus": "774/"}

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


def stream_format(compat: str | None = None) -> str:
    """Formato de reproducción: el del servidor, o m4a si el cliente no reproduce Opus (`compat`)."""
    if compat == "m4a":
        return "m4a"
    try:
        from services.sponsorblock import server_settings

        fmt = server_settings().get("stream_format", DEFAULT_STREAM_FORMAT)
    except Exception:
        fmt = DEFAULT_STREAM_FORMAT
    return fmt if fmt in STREAM_FORMATS else DEFAULT_STREAM_FORMAT


def _premium_user() -> str | None:
    try:
        from services import premium

        return premium.active_user()
    except Exception:
        return None


def _extract(video_id: str, opts: dict, download: bool, premium_prefix: str = "") -> dict:
    """extract_info; con Premium activado, primero con la cuenta (y sus formatos) y, si falla, sin ella."""
    user_id = _premium_user()
    if user_id:
        from services import premium

        try:
            with premium.cookiefile(user_id) as path:
                if path:
                    popts = {**opts, "cookiefile": path, "format": premium_prefix + opts["format"]} if premium_prefix \
                        else {**opts, "cookiefile": path}
                    with yt_dlp.YoutubeDL(popts) as ydl:
                        return ydl.extract_info(_watch_url(video_id), download=download)
        except Exception as e:
            if download and opts.get("outtmpl"):
                folder = os.path.dirname(str(opts["outtmpl"]))
                for name in os.listdir(folder) if os.path.isdir(folder) else []:
                    if name.startswith(video_id):
                        try:
                            os.unlink(os.path.join(folder, name))
                        except OSError:
                            pass
            logger.warning("Audio Premium de %s no disponible (%s): se pide sin sesión", video_id, type(e).__name__)
    with yt_dlp.YoutubeDL(opts) as ydl:
        return ydl.extract_info(_watch_url(video_id), download=download)


def _stream_key(video_id: str, compat: str | None) -> str:
    # Con Premium, la URL es de esa cuenta: no se reparte a quien no la usa
    premium = _premium_user()
    return f"{video_id}|{stream_format(compat)}|{'p:' + premium if premium else ''}"


def get_audio_stream_url(video_id: str, compat: str | None = None) -> dict:
    """URL directa del audio en el formato de reproducción (cacheada en memoria)."""
    now = time.time()
    key = _stream_key(video_id, compat)
    fmt_key = stream_format(compat)
    with _stream_info_lock:
        cached = _stream_info_cache.get(key)
        if cached and now - cached[0] < _STREAM_INFO_TTL:
            return cached[1]

    with activity.track("extract", video_id) as op:
        info = _extract(video_id, {**_BASE_OPTS, "format": STREAM_FORMATS[fmt_key]}, False, _PREMIUM_FIRST[fmt_key])
        op.title = info.get("title") or op.title
        _remember_video(video_id, info)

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
        # Calidad (para mostrarla en el reproductor)
        "acodec": fmt.get("acodec"),
        "abr": fmt.get("abr") or fmt.get("tbr"),
        "asr": fmt.get("asr"),
        "channels": fmt.get("audio_channels"),
        "formatId": fmt.get("format_id"),
    }
    with _stream_info_lock:
        _stream_info_cache[key] = (now, result)
        # Evitar crecimiento indefinido
        if len(_stream_info_cache) > 500:
            for key, (ts, _) in list(_stream_info_cache.items()):
                if now - ts >= _STREAM_INFO_TTL:
                    _stream_info_cache.pop(key, None)
    return result


def peek_stream_info(video_id: str, compat: str | None = None) -> dict | None:
    """Datos de la última extracción del audio, si siguen en memoria (sin extraer de nuevo)."""
    with _stream_info_lock:
        cached = _stream_info_cache.get(_stream_key(video_id, compat))
    return cached[1] if cached else None


def invalidate_stream_url(video_id: str) -> None:
    with _stream_info_lock:
        for key in [k for k in _stream_info_cache if k.split("|", 1)[0] == video_id]:
            _stream_info_cache.pop(key, None)
        _video_info_cache.pop(video_id, None)


# ---------- vídeo (1.4.9) ----------
# Para verlo mientras suena el audio basta la pista de vídeo sola: la app la reproduce en silencio
# sincronizada con el audio. Sin mezclar nada, el servidor la reenvía tal cual (como el audio).
VIDEO_WATCH_HEIGHT = 720
_video_info_cache: dict[str, tuple[float, dict | None]] = {}


def _pick_video(formats: list[dict], max_height: int) -> dict | None:
    """Mejor pista de vídeo sola (sin audio) de hasta `max_height`: H.264 (avc1) si la hay, que
    reproduce cualquier navegador; si no, la que haya en mp4/webm."""
    candidates = [
        f for f in formats or []
        if f.get("url") and f.get("vcodec") not in (None, "none") and f.get("acodec") in (None, "none")
        and (f.get("height") or 0) and f["height"] <= max_height
        and f.get("ext") in ("mp4", "webm") and f.get("protocol", "https") in ("https", "http")
    ]
    if not candidates:
        return None

    def score(f: dict) -> tuple:
        return (str(f.get("vcodec", "")).startswith("avc1"), f["height"], f.get("tbr") or 0)

    return max(candidates, key=score)


def _remember_video(video_id: str, info: dict) -> None:
    """Guarda la pista de vídeo de una extracción ya hecha (la del audio): verla no cuesta otra."""
    fmt = _pick_video(info.get("formats") or [], VIDEO_WATCH_HEIGHT)
    result = None
    if fmt:
        result = {
            "url": fmt["url"],
            "formatId": fmt.get("format_id"),
            "ext": fmt.get("ext") or "mp4",
            "contentType": "video/webm" if fmt.get("ext") == "webm" else "video/mp4",
            "httpHeaders": fmt.get("http_headers") or info.get("http_headers") or {},
            "availableAt": fmt.get("available_at") or info.get("available_at") or 0,
            "width": fmt.get("width"),
            "height": fmt.get("height"),
            "vcodec": fmt.get("vcodec"),
        }
    with _stream_info_lock:
        _video_info_cache[video_id] = (time.time(), result)
        if len(_video_info_cache) > 500:
            now = time.time()
            for key, (ts, _) in list(_video_info_cache.items()):
                if now - ts >= _STREAM_INFO_TTL:
                    _video_info_cache.pop(key, None)


def get_video_stream_url(video_id: str) -> dict | None:
    """URL directa de la pista de vídeo (None si no tiene vídeo). Cacheada como la del audio."""
    with _stream_info_lock:
        cached = _video_info_cache.get(video_id)
    if cached and time.time() - cached[0] < _STREAM_INFO_TTL:
        return cached[1]
    invalidate_stream_url(video_id)
    get_audio_stream_url(video_id)  # extrae una vez y guarda audio y vídeo
    with _stream_info_lock:
        cached = _video_info_cache.get(video_id)
    return cached[1] if cached else None


def download_video_to(video_id: str, dest_dir: Path) -> Path:
    """Descarga la pista de vídeo (sin audio) a `dest_dir/<video_id>.<ext>`: plan B si YouTube
    no deja reenviarla."""
    info = get_video_stream_url(video_id)
    if not info:
        raise RuntimeError("Este elemento no tiene vídeo")
    dest_dir.mkdir(parents=True, exist_ok=True)
    selector = f"{info['formatId']}/bestvideo[height<={VIDEO_WATCH_HEIGHT}]" if info.get("formatId") else \
        f"bestvideo[height<={VIDEO_WATCH_HEIGHT}]"
    with activity.track("video", video_id) as op:
        opts = {**_BASE_OPTS, "format": selector, "outtmpl": str(dest_dir / "%(id)s.%(ext)s"),
                "progress_hooks": [activity.progress_hook(op)]}
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.extract_info(_watch_url(video_id), download=True)
    for f in dest_dir.iterdir():
        if f.name.startswith(video_id + ".") and not f.name.endswith((".part", ".ytdl")):
            return f
    raise RuntimeError("No se pudo descargar el vídeo")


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


def download_audio_to(video_id: str, dest_dir: Path, compat: str | None = None) -> Path:
    """Descarga el audio original (sin recodificar) en `dest_dir/<video_id>.<ext>`.

    Sin "fixup": el fichero final es byte a byte lo que se va escribiendo en el ``.part``
    (y lo mismo que sirve el proxy de YouTube), así se puede reproducir mientras baja.
    """
    temp_dir = _tmp_dir()
    with _active_lock:
        _active_downloads[video_id] = temp_dir
    op = activity.start("download", video_id)
    try:
        fmt = stream_format(compat)
        opts = {
            **_BASE_OPTS,
            "format": STREAM_FORMATS[fmt],
            "outtmpl": os.path.join(temp_dir, "%(id)s.%(ext)s"),
            "fixup": "never",
            "progress_hooks": [activity.progress_hook(op)],
        }
        info = _extract(video_id, opts, True, _PREMIUM_FIRST[fmt])
        try:
            from services import audio_quality

            audio_quality.remember(video_id, info)
        except Exception:
            pass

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
# Con Premium: la fuente de ~256 kbps (mp3 y aac recodifican desde la mejor que haya)
_DOWNLOAD_PREMIUM_FIRST = {"mp3": "774/141/", "aac": "774/141/", "m4a": "141/", "opus": "774/"}

# Descargas en vídeo (1.4.9): mp4 con H.264 + AAC (se ve en cualquier sitio) hasta esta altura
VIDEO_HEIGHTS = (480, 720, 1080)
DEFAULT_VIDEO_HEIGHT = 720
MEDIA_TYPES = ("audio", "video")


def resolve_video_height(height: int | None = None) -> int:
    if height is None:
        try:
            from services.sponsorblock import server_settings

            height = server_settings()["download_video_height"]
        except Exception:
            height = DEFAULT_VIDEO_HEIGHT
    return height if height in VIDEO_HEIGHTS else DEFAULT_VIDEO_HEIGHT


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
                   fmt: str | None = None, bitrate: int | None = None, media: str = "audio") -> tuple[str, str]:
    """Descarga `video_id` en el formato del servidor (o el indicado) con etiquetas y carátula.
    Con `media="video"`, el vídeo con su audio en mp4.

    Devuelve (ruta_temporal, nombre_sugerido). El llamador borra la carpeta con cleanup_temp.
    """
    if not _mp3_slots.acquire(timeout=300):
        raise RuntimeError("El servidor está ocupado convirtiendo otras canciones; inténtalo en un rato")
    try:
        if media == "video":
            return _download_video(video_id, sponsorblock, resolve_video_height())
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
        info = _extract(video_id, opts, True, _DOWNLOAD_PREMIUM_FIRST.get(fmt, ""))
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


def _download_video(video_id: str, sponsorblock: bool | None, height: int) -> tuple[str, str]:
    """Vídeo con audio en mp4 (H.264 + AAC si existen; si no, lo mejor que haya), hasta `height`."""
    if sponsorblock is None:
        sponsorblock = _sponsorblock_enabled()
    label = f"vídeo {height}p"
    temp_dir = _tmp_dir()
    op = activity.start("video", video_id)
    op.detail = label
    opts = {
        **_BASE_OPTS,
        "format": (
            f"bestvideo[height<={height}][vcodec^=avc1]+bestaudio[ext=m4a]"
            f"/bestvideo[height<={height}]+bestaudio"
            f"/best[height<={height}]/best"
        ),
        "merge_output_format": "mp4",
        "progress_hooks": [activity.progress_hook(op)],
        "postprocessor_hooks": [activity.postprocessor_hook(op)],
        "outtmpl": os.path.join(temp_dir, "%(id)s.%(ext)s"),
        "writethumbnail": True,
        "postprocessors": [
            *(
                [{"key": "SponsorBlock", "categories": ["music_offtopic"], "when": "after_filter"},
                 {"key": "ModifyChapters", "remove_sponsor_segments": ["music_offtopic"]}]
                if sponsorblock else []
            ),
            {"key": "FFmpegThumbnailsConvertor", "format": "jpg", "when": "before_dl"},
            {"key": "FFmpegMetadata", "add_metadata": True},
            {"key": "EmbedThumbnail", "already_have_thumbnail": False},
        ],
    }
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(_watch_url(video_id), download=True)
    except BaseException as e:
        activity.fail(op, e)
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise
    video = next((f for f in os.listdir(temp_dir) if f.endswith(".mp4") and ".orig." not in f), None)
    if not video:
        shutil.rmtree(temp_dir, ignore_errors=True)
        error = RuntimeError("No se pudo unir el vídeo y el audio. Comprueba que ffmpeg está instalado.")
        activity.fail(op, error)
        raise error
    activity.finish(op, detail=label)
    title = info.get("title") or video_id
    artist = info.get("artist") or info.get("creator") or ""
    if isinstance(artist, list):
        artist = ", ".join(artist)
    filename = sanitize_filename(f"{artist} - {title}" if artist else title) + ".mp4"
    return os.path.join(temp_dir, video), filename


def cleanup_temp(path: str) -> None:
    """Borra el directorio temporal que contiene `path`."""
    temp_dir = os.path.dirname(path)
    if Path(temp_dir).resolve().parent == TMP_DIR.resolve():
        shutil.rmtree(temp_dir, ignore_errors=True)
