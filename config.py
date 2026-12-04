"""Configuración central: rutas, variables de entorno y logging."""

import logging
import os
import sys
from pathlib import Path

BASE_DIR = Path(__file__).parent
DATA_DIR = Path(os.getenv("DATA_DIR", BASE_DIR / "data"))
CACHE_DIR = DATA_DIR / "_cache"
CACHE_SETTINGS_FILE = DATA_DIR / "_cache_settings.json"
USERDATA_DIR = Path(os.getenv("USERDATA_DIR", BASE_DIR / "userdata"))
AUTH_FILE = USERDATA_DIR / "browser.json"
STATIC_DIR = Path(os.getenv("STATIC_DIR", BASE_DIR / "static"))
BACKUP_DIR = USERDATA_DIR / "backups"

# yt-dlp actualizado desde la app (pip --target): va delante en sys.path para que gane a la
# versión de la imagen. Se hace aquí porque `config` se importa antes que cualquier `yt_dlp`.
PYLIB_DIR = USERDATA_DIR / "_pylib"
if PYLIB_DIR.is_dir() and str(PYLIB_DIR) not in sys.path:
    sys.path.insert(0, str(PYLIB_DIR))

# Carpetas internas de DATA_DIR que no son playlists
INTERNAL_DIRS = {"_cache", "_tmp", "_video", "_previews"}

# Token opcional para proteger la API. Vacío = API abierta.
API_TOKEN = os.getenv("API_TOKEN", "").strip()

# Contraseña Subsonic fija para el admin/default (opcional; si no, se genera una por usuario)
SUBSONIC_PASSWORD = os.getenv("SUBSONIC_PASSWORD", "").strip()

LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()

# Reconocimiento de canciones (https://acoustid.org/new-application)
ACOUSTID_API_KEY = os.getenv("ACOUSTID_API_KEY", "").strip()

# Orígenes del frontend permitidos para passkeys (además del propio backend)
PASSKEY_ORIGINS = [
    o.strip().rstrip("/")
    for o in os.getenv(
        "PASSKEY_ORIGINS", "https://mateof.github.io,http://localhost:5173,http://localhost:4173"
    ).split(",")
    if o.strip()
]


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, "") or default)
    except ValueError:
        return default


# Copias de seguridad automáticas (0 = desactivadas)
BACKUP_INTERVAL_HOURS = _env_float("BACKUP_INTERVAL_HOURS", 24)
BACKUP_KEEP = max(1, int(_env_float("BACKUP_KEEP", 7)))

# .mp4: descargas en vídeo (1.4.9); se reproducen como audio y la app puede mostrar el vídeo
AUDIO_EXTENSIONS = (".mp3", ".m4a", ".webm", ".opus", ".ogg", ".wav", ".mp4")
VIDEO_EXTENSIONS = (".mp4",)

CONTENT_TYPES = {
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".mp4": "video/mp4",
    ".webm": "audio/webm",
    ".opus": "audio/ogg",
    ".ogg": "audio/ogg",
    ".wav": "audio/wav",
}


def content_type_for(ext: str) -> str:
    ext = ext.lower()
    if not ext.startswith("."):
        ext = "." + ext
    return CONTENT_TYPES.get(ext, "application/octet-stream")


def setup_logging() -> None:
    logging.basicConfig(
        level=LOG_LEVEL,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    # httpx registra la URL completa (firmada, con IP) de cada petición
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
