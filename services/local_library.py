"""Índice de la biblioteca descargada (data/<playlist>/*): etiquetas ID3 y carátulas.

Las etiquetas se leen con mutagen y se guardan en SQLite por (ruta, mtime, tamaño),
así sólo se vuelve a leer un fichero cuando cambia.
"""

import hashlib
import logging
import threading
from dataclasses import dataclass
from pathlib import Path

import db
from config import AUDIO_EXTENSIONS, DATA_DIR, INTERNAL_DIRS

logger = logging.getLogger(__name__)

_scan_lock = threading.Lock()


@dataclass
class LocalTrack:
    rel_path: str          # "<playlist>/<fichero>"
    playlist: str
    filename: str
    size: int
    mtime: float
    title: str | None
    artist: str | None
    album: str | None
    album_artist: str | None
    year: int | None
    track_no: int | None
    genre: str | None
    duration: float | None
    bitrate: int | None
    has_cover: bool

    @property
    def id(self) -> str:
        return "tr-" + hashlib.sha1(self.rel_path.encode()).hexdigest()[:16]

    @property
    def display_title(self) -> str:
        return self.title or Path(self.filename).stem

    @property
    def suffix(self) -> str:
        return Path(self.filename).suffix.lower()


def _first(tags, *keys):
    for key in keys:
        try:
            value = tags.get(key)
        except Exception:
            value = None
        if value:
            if isinstance(value, list):
                value = value[0]
            text = str(value).strip()
            if text:
                return text
    return None


def _int_prefix(value: str | None) -> int | None:
    if not value:
        return None
    digits = ""
    for ch in value.strip():
        if ch.isdigit():
            digits += ch
        else:
            break
    return int(digits) if digits else None


def read_tags(path: Path) -> dict:
    """Lee etiquetas comunes (ID3, MP4, Vorbis) con mutagen."""
    result = {k: None for k in ("title", "artist", "album", "album_artist", "year", "track_no",
                                 "genre", "duration", "bitrate")}
    result["has_cover"] = False
    try:
        import mutagen

        easy = mutagen.File(path, easy=True)
        if easy is not None:
            tags = easy.tags or {}
            result.update(
                title=_first(tags, "title"),
                artist=_first(tags, "artist"),
                album=_first(tags, "album"),
                album_artist=_first(tags, "albumartist"),
                year=_int_prefix(_first(tags, "date", "year")),
                track_no=_int_prefix(_first(tags, "tracknumber")),
                genre=_first(tags, "genre"),
            )
            info = getattr(easy, "info", None)
            if info is not None:
                result["duration"] = round(float(getattr(info, "length", 0) or 0), 2) or None
                bitrate = getattr(info, "bitrate", 0) or 0
                result["bitrate"] = int(bitrate // 1000) if bitrate else None
        result["has_cover"] = extract_cover(path) is not None
    except Exception as e:
        logger.debug("No se pudieron leer etiquetas de %s: %s", path.name, e)
    return result


def extract_cover(path: Path) -> tuple[bytes, str] | None:
    """(datos, mime) de la carátula incrustada, o None."""
    try:
        import mutagen

        audio = mutagen.File(path)
        if audio is None or audio.tags is None:
            return None
        tags = audio.tags
        # ID3 (MP3)
        if hasattr(tags, "getall"):
            pics = tags.getall("APIC")
            if pics:
                return pics[0].data, pics[0].mime or "image/jpeg"
        # MP4 (m4a)
        covr = tags.get("covr") if hasattr(tags, "get") else None
        if covr:
            data = bytes(covr[0])
            fmt = getattr(covr[0], "imageformat", 13)
            return data, "image/png" if fmt == 14 else "image/jpeg"
        # FLAC / Vorbis
        pictures = getattr(audio, "pictures", None)
        if pictures:
            return pictures[0].data, pictures[0].mime or "image/jpeg"
    except Exception:
        return None
    return None


def _row_to_track(row) -> LocalTrack:
    playlist, filename = row["path"].split("/", 1)
    return LocalTrack(
        rel_path=row["path"], playlist=playlist, filename=filename, size=row["size"], mtime=row["mtime"],
        title=row["title"], artist=row["artist"], album=row["album"], album_artist=row["album_artist"],
        year=row["year"], track_no=row["track_no"], genre=row["genre"], duration=row["duration"],
        bitrate=row["bitrate"], has_cover=bool(row["has_cover"]),
    )


def _iter_audio_files():
    if not DATA_DIR.exists():
        return
    for folder in DATA_DIR.iterdir():
        if not folder.is_dir() or folder.name in INTERNAL_DIRS or folder.name.startswith("."):
            continue
        for f in folder.iterdir():
            if f.is_file() and f.suffix.lower() in AUDIO_EXTENSIONS:
                yield folder.name, f


def scan(playlist: str | None = None) -> list[LocalTrack]:
    """Sincroniza el índice con el disco (todo o una playlist) y devuelve sus pistas."""
    with _scan_lock:
        existing = {
            r["path"]: r
            for r in db.query(
                "SELECT * FROM local_tags" + (" WHERE path LIKE ? ESCAPE '\\'" if playlist else ""),
                ((playlist.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "/%",) if playlist else ()),
            )
        }
        seen: set[str] = set()
        tracks: list[LocalTrack] = []
        for name, f in _iter_audio_files():
            if playlist and name != playlist:
                continue
            rel = f"{name}/{f.name}"
            seen.add(rel)
            stat = f.stat()
            row = existing.get(rel)
            if row and row["mtime"] == stat.st_mtime and row["size"] == stat.st_size:
                tracks.append(_row_to_track(row))
                continue
            tags = read_tags(f)
            db.execute(
                "INSERT OR REPLACE INTO local_tags(path, mtime, size, title, artist, album, album_artist, year, "
                "track_no, genre, duration, bitrate, has_cover) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (rel, stat.st_mtime, stat.st_size, tags["title"], tags["artist"], tags["album"],
                 tags["album_artist"], tags["year"], tags["track_no"], tags["genre"], tags["duration"],
                 tags["bitrate"], int(tags["has_cover"])),
            )
            tracks.append(_row_to_track(db.query_one("SELECT * FROM local_tags WHERE path=?", (rel,))))
        stale = [p for p in existing if p not in seen]
        for p in stale:
            db.execute("DELETE FROM local_tags WHERE path=?", (p,))
        return sorted(tracks, key=lambda t: (t.playlist.lower(), t.filename.lower()))


def tags_for(playlist: str) -> dict[str, LocalTrack]:
    return {t.filename: t for t in scan(playlist)}


def track_by_id(track_id: str) -> LocalTrack | None:
    for t in all_tracks():
        if t.id == track_id:
            return t
    return None


def all_tracks() -> list[LocalTrack]:
    return scan()


def path_of(track: LocalTrack) -> Path:
    return DATA_DIR / track.playlist / track.filename
