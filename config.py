"""Configuración central: rutas, variables de entorno y logging."""

import logging
import os
from pathlib import Path

BASE_DIR = Path(__file__).parent
DATA_DIR = Path(os.getenv("DATA_DIR", BASE_DIR / "data"))
CACHE_DIR = DATA_DIR / "_cache"
CACHE_SETTINGS_FILE = DATA_DIR / "_cache_settings.json"
USERDATA_DIR = Path(os.getenv("USERDATA_DIR", BASE_DIR / "userdata"))
AUTH_FILE = USERDATA_DIR / "browser.json"
STATIC_DIR = Path(os.getenv("STATIC_DIR", BASE_DIR / "static"))

# Carpetas internas de DATA_DIR que no son playlists
INTERNAL_DIRS = {"_cache", "_tmp"}

# Token opcional para proteger la API. Vacío = API abierta.
API_TOKEN = os.getenv("API_TOKEN", "").strip()

# Contraseña Subsonic fija para el admin/default (opcional; si no, se genera una por usuario)
SUBSONIC_PASSWORD = os.getenv("SUBSONIC_PASSWORD", "").strip()

LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()

AUDIO_EXTENSIONS = (".mp3", ".m4a", ".webm", ".opus", ".ogg", ".wav")

CONTENT_TYPES = {
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".mp4": "audio/mp4",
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
