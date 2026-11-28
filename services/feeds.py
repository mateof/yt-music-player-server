"""Exportación de carpetas descargadas: listas M3U y feeds RSS (podcast) por usuario."""

import logging
import re
import secrets
from datetime import datetime, timezone
from email.utils import format_datetime
from pathlib import Path
from urllib.parse import quote
from xml.sax.saxutils import escape

import db
from config import AUDIO_EXTENSIONS, DATA_DIR, INTERNAL_DIRS, content_type_for

logger = logging.getLogger(__name__)

FEED_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{20,64}$")
SETTING = "feed_key"


def _audio_files(folder: Path) -> list[Path]:
    return sorted((f for f in folder.iterdir() if f.is_file() and f.suffix.lower() in AUDIO_EXTENSIONS),
                  key=lambda f: f.name.lower())


def _tags(folder: Path) -> dict:
    try:
        from services import local_library

        return local_library.tags_for(folder.name)
    except Exception as e:
        logger.debug("Sin etiquetas para %s: %s", folder.name, e)
        return {}


def _clean(text: str) -> str:
    return re.sub(r"[\r\n]+", " ", text or "").strip()


# ---------- M3U ----------


def build_m3u(folder: Path) -> str:
    """M3U8 con rutas relativas a DATA_DIR (`<carpeta>/<fichero>`)."""
    tags = _tags(folder)
    lines = ["#EXTM3U", f"#PLAYLIST:{_clean(folder.name)}"]
    for f in _audio_files(folder):
        tag = tags.get(f.name)
        duration = int(tag.duration) if tag and tag.duration else -1
        title = tag.title if tag and tag.title else f.stem
        label = f"{tag.artist} - {title}" if tag and tag.artist else title
        lines.append(f"#EXTINF:{duration},{_clean(label)}")
        lines.append(f"{folder.name}/{f.name}")
    return "\n".join(lines) + "\n"


def m3u_path(folder_name: str) -> Path:
    return DATA_DIR / f"{folder_name}.m3u8"


def write_m3u(folder: Path) -> Path | None:
    if not folder.is_dir() or folder.name in INTERNAL_DIRS:
        return None
    target = m3u_path(folder.name)
    tmp = target.with_suffix(".m3u8.tmp")
    tmp.write_text(build_m3u(folder), encoding="utf-8")
    tmp.replace(target)
    return target


def write_m3u_enabled() -> bool:
    try:
        from services.sponsorblock import server_settings

        return bool(server_settings().get("write_m3u", True))
    except Exception:
        return True


# ---------- claves de feed ----------


def get_key(user_id: str) -> str:
    key = db.get_setting(SETTING, scope=user_id)
    if not key:
        key = regenerate_key(user_id)
    return key


def regenerate_key(user_id: str) -> str:
    key = secrets.token_urlsafe(24)
    db.set_setting(SETTING, key, scope=user_id)
    return key


def user_for_key(key: str) -> str | None:
    if not FEED_KEY_RE.match(key or ""):
        return None
    import json

    row = db.query_one("SELECT scope FROM settings WHERE key=? AND value=?", (SETTING, json.dumps(key)))
    return row["scope"] if row else None


def list_folders() -> list[str]:
    if not DATA_DIR.exists():
        return []
    return sorted(
        (f.name for f in DATA_DIR.iterdir()
         if f.is_dir() and f.name not in INTERNAL_DIRS and not f.name.startswith(".")),
        key=str.lower,
    )


# ---------- RSS ----------


def build_rss(folder: Path, base_url: str, key: str) -> str:
    """RSS 2.0 + iTunes. `base_url` termina en '/'."""
    tags = _tags(folder)
    prefix = f"{base_url}feeds/{quote(key)}/{quote(folder.name)}"
    items = []
    files = _audio_files(folder)
    for f in sorted(files, key=lambda x: x.stat().st_mtime, reverse=True):
        stat = f.stat()
        tag = tags.get(f.name)
        title = tag.title if tag and tag.title else f.stem
        artist = tag.artist if tag and tag.artist else ""
        duration = int(tag.duration) if tag and tag.duration else None
        pub = format_datetime(datetime.fromtimestamp(stat.st_mtime, timezone.utc))
        items.append(
            "    <item>\n"
            f"      <title>{escape(title)}</title>\n"
            + (f"      <itunes:author>{escape(artist)}</itunes:author>\n" if artist else "")
            + f"      <guid isPermaLink=\"false\">{escape(folder.name + '/' + f.name)}</guid>\n"
            f"      <pubDate>{pub}</pubDate>\n"
            f"      <enclosure url=\"{escape(prefix + '/' + quote(f.name))}\" length=\"{stat.st_size}\" "
            f"type=\"{content_type_for(f.suffix)}\"/>\n"
            + (f"      <itunes:duration>{duration}</itunes:duration>\n" if duration else "")
            + "    </item>"
        )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd">\n'
        "  <channel>\n"
        f"    <title>{escape(folder.name)}</title>\n"
        f"    <description>{escape('Carpeta descargada: ' + folder.name)}</description>\n"
        f"    <link>{escape(base_url)}</link>\n"
        "    <language>es</language>\n"
        f"    <itunes:author>YT Music Player</itunes:author>\n"
        "    <itunes:explicit>false</itunes:explicit>\n"
        + "\n".join(items)
        + ("\n" if items else "")
        + "  </channel>\n</rss>\n"
    )
