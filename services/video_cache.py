"""Plan B para ver vídeos: si YouTube no deja reenviar la pista de vídeo, se descarga a disco
(data/_video) y se sirve desde ahí. Son temporales: se borran a las pocas horas o si ocupan
demasiado."""

import logging
import threading
import time
from pathlib import Path

from config import DATA_DIR

logger = logging.getLogger(__name__)

VIDEO_DIR = DATA_DIR / "_video"
MAX_AGE_S = 6 * 3600
MAX_BYTES = 2 * 1024**3

_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def cached_video(video_id: str) -> Path | None:
    if not VIDEO_DIR.is_dir():
        return None
    for f in VIDEO_DIR.iterdir():
        if f.is_file() and f.name.startswith(video_id + ".") and not f.name.endswith((".part", ".ytdl")):
            return f
    return None


def ensure_video(video_id: str) -> Path:
    """Descarga (una vez aunque lo pidan a la vez) la pista de vídeo y devuelve su ruta."""
    from services.downloader import download_video_to

    with _locks_guard:
        lock = _locks.setdefault(video_id, threading.Lock())
    with lock:
        found = cached_video(video_id)
        if found:
            return found
        cleanup()
        return download_video_to(video_id, VIDEO_DIR)


def cleanup(max_age_s: int = MAX_AGE_S, max_bytes: int = MAX_BYTES) -> int:
    """Borra los vídeos viejos y, si aún ocupan demasiado, los más antiguos. Devuelve cuántos."""
    if not VIDEO_DIR.is_dir():
        return 0
    now = time.time()
    files = sorted((f for f in VIDEO_DIR.iterdir() if f.is_file()), key=lambda f: f.stat().st_mtime)
    removed = 0
    total = sum(f.stat().st_size for f in files)
    for f in files:
        old = now - f.stat().st_mtime > max_age_s
        if old or total > max_bytes:
            size = f.stat().st_size
            try:
                f.unlink()
                removed += 1
                total -= size
            except OSError as e:
                logger.debug("No se pudo borrar %s: %s", f, e)
    return removed
