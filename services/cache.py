"""Caché en disco del audio reproducido en streaming."""

import json
import logging
import threading
import time
from pathlib import Path

from config import CACHE_DIR, CACHE_SETTINGS_FILE, DATA_DIR, content_type_for

logger = logging.getLogger(__name__)

DEFAULT_SETTINGS = {
    "retention_days": 10,
    "enabled": True,
    "max_size_mb": 2048,  # 0 = sin límite
}

_settings_lock = threading.Lock()
_fill_lock = threading.Lock()
_fill_events: dict[str, threading.Event] = {}


def _ensure_cache_dir() -> None:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)


def get_cache_settings() -> dict:
    settings = DEFAULT_SETTINGS.copy()
    try:
        with open(CACHE_SETTINGS_FILE, "r", encoding="utf-8") as f:
            stored = json.load(f)
        if isinstance(stored, dict):
            settings.update({k: stored[k] for k in DEFAULT_SETTINGS if k in stored})
    except (OSError, ValueError):
        pass
    return settings


def save_cache_settings(settings: dict) -> dict:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    current = get_cache_settings()
    normalized = {
        "retention_days": max(1, min(365, int(settings.get("retention_days", current["retention_days"])))),
        "enabled": bool(settings.get("enabled", current["enabled"])),
        "max_size_mb": max(0, min(1_000_000, int(settings.get("max_size_mb", current["max_size_mb"])))),
    }
    with _settings_lock:
        with open(CACHE_SETTINGS_FILE, "w", encoding="utf-8") as f:
            json.dump(normalized, f, indent=2)
    enforce_size_limit()
    return normalized


def _cache_files() -> list[Path]:
    if not CACHE_DIR.exists():
        return []
    return [f for f in CACHE_DIR.iterdir() if f.is_file() and not f.name.endswith(".part")]


def _is_expired(path: Path, retention_days: int) -> bool:
    return (time.time() - path.stat().st_mtime) / 86400 > retention_days


def get_cached_path(video_id: str) -> Path | None:
    """Ruta del audio cacheado (válido) o None. Actualiza mtime para LRU."""
    settings = get_cache_settings()
    if not settings["enabled"] or not CACHE_DIR.exists():
        return None
    for path in CACHE_DIR.glob(f"{video_id}.*"):
        if path.suffix == ".part" or not path.is_file():
            continue
        if _is_expired(path, settings["retention_days"]):
            path.unlink(missing_ok=True)
            continue
        try:
            path.touch()
        except OSError:
            pass
        return path
    return None


def get_cached_file(video_id: str) -> tuple[bytes, str, str] | None:
    """Compatibilidad: devuelve (bytes, nombre, content_type)."""
    path = get_cached_path(video_id)
    if not path:
        return None
    return path.read_bytes(), path.name, content_type_for(path.suffix)


def ensure_cached(video_id: str, downloader) -> Path | None:
    """Descarga `video_id` a la caché si no está, evitando descargas duplicadas.

    `downloader(video_id, dest_dir) -> Path` hace la descarga real.
    Si otro hilo ya lo está descargando, espera a que termine.
    """
    if not get_cache_settings()["enabled"]:
        return None
    existing = get_cached_path(video_id)
    if existing:
        return existing

    with _fill_lock:
        event = _fill_events.get(video_id)
        owner = event is None
        if owner:
            event = threading.Event()
            _fill_events[video_id] = event

    if not owner:
        event.wait(timeout=600)
        return get_cached_path(video_id)

    try:
        _ensure_cache_dir()
        path = downloader(video_id, CACHE_DIR)
        logger.info("Caché: guardado %s (%d bytes)", path.name, path.stat().st_size)
        enforce_size_limit(keep=path)
        return path
    except Exception as e:
        logger.warning("Caché: error descargando %s: %s", video_id, e)
        return None
    finally:
        with _fill_lock:
            _fill_events.pop(video_id, None)
        event.set()


def is_filling(video_id: str) -> bool:
    with _fill_lock:
        return video_id in _fill_events


def save_to_cache(video_id: str, audio_data: bytes, filename: str, content_type: str) -> bool:
    """Compatibilidad: guarda bytes en la caché."""
    if not get_cache_settings()["enabled"]:
        return False
    ext = Path(filename).suffix or ".webm"
    _ensure_cache_dir()
    tmp = CACHE_DIR / f"{video_id}{ext}.part"
    try:
        tmp.write_bytes(audio_data)
        tmp.replace(CACHE_DIR / f"{video_id}{ext}")
        enforce_size_limit()
        return True
    except OSError as e:
        logger.warning("Caché: error guardando %s: %s", video_id, e)
        tmp.unlink(missing_ok=True)
        return False


def enforce_size_limit(keep: Path | None = None) -> int:
    """Borra los ficheros menos usados hasta respetar max_size_mb. Devuelve bytes liberados."""
    max_mb = get_cache_settings()["max_size_mb"]
    if not max_mb:
        return 0
    limit = max_mb * 1024 * 1024
    files = sorted(_cache_files(), key=lambda f: f.stat().st_mtime)
    total = sum(f.stat().st_size for f in files)
    freed = 0
    for f in files:
        if total <= limit:
            break
        if keep and f == keep:
            continue
        size = f.stat().st_size
        try:
            f.unlink()
            total -= size
            freed += size
        except OSError:
            pass
    if freed:
        logger.info("Caché: liberados %s por límite de tamaño", _format_size(freed))
    return freed


def cleanup_cache() -> dict:
    retention_days = get_cache_settings()["retention_days"]
    deleted = kept = freed_bytes = 0
    if CACHE_DIR.exists():
        # Restos de descargas interrumpidas
        for part in CACHE_DIR.glob("*.part"):
            part.unlink(missing_ok=True)
    for f in _cache_files():
        if _is_expired(f, retention_days):
            size = f.stat().st_size
            try:
                f.unlink()
                deleted += 1
                freed_bytes += size
            except OSError:
                pass
        else:
            kept += 1
    freed_bytes += enforce_size_limit()
    return {
        "deleted": deleted,
        "kept": kept,
        "freed_bytes": freed_bytes,
        "freed_formatted": _format_size(freed_bytes),
    }


def get_cache_stats() -> dict:
    files = _cache_files()
    total = sum(f.stat().st_size for f in files)
    return {"file_count": len(files), "total_size": total, "total_size_formatted": _format_size(total)}


def clear_cache() -> dict:
    deleted = freed = 0
    for f in _cache_files():
        size = f.stat().st_size
        try:
            f.unlink()
            deleted += 1
            freed += size
        except OSError:
            pass
    return {"deleted": deleted, "freed_bytes": freed, "freed_formatted": _format_size(freed)}


def _format_size(size_bytes: int) -> str:
    if size_bytes < 1024:
        return f"{size_bytes} B"
    if size_bytes < 1024**2:
        return f"{size_bytes / 1024:.1f} KB"
    if size_bytes < 1024**3:
        return f"{size_bytes / 1024**2:.1f} MB"
    return f"{size_bytes / 1024**3:.1f} GB"


format_size = _format_size
