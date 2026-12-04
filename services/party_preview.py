"""Muestras cortas y sugerencias para los invitados de una fiesta.

Muestra de una canción (para comprobar que es la que se quiere añadir sin bajarla entera):
1. Deezer (API pública, sin clave): si tiene la misma canción (título, artista y duración ±3 s),
   su muestra de 30 s. Es instantánea y no carga el servidor.
2. Si no: el servidor recorta 20 s (desde el 30 % de la canción) del audio de YouTube con ffmpeg,
   que solo lee de YouTube el trozo que necesita (no rellena la caché de canciones), en AAC 64 kbps.

Las muestras se guardan en disco (`_previews`, como mucho MAX_FILES) para que repetirlas, o que la
escuche otro invitado, sea inmediato. El audio de Deezer pasa por el servidor: el invitado no
habla con terceros y no hace falta tocar la CSP.
"""

from __future__ import annotations

import hashlib
import logging
import re
import subprocess
import threading
import time
from pathlib import Path

import httpx

from config import DATA_DIR

logger = logging.getLogger(__name__)

PREVIEW_DIR = DATA_DIR / "_previews"
MAX_FILES = 300
CLIP_SECONDS = 20
CLIP_START = 0.30  # fracción de la canción donde empieza el recorte (suele caer en el estribillo)
_DEEZER_SEARCH = "https://api.deezer.com/search"
_DEEZER_HOSTS = re.compile(r"^https://cdn[\w-]*-preview[\w-]*\.dzcdn\.net/")
_MAX_PREVIEW_BYTES = 2 * 1024 * 1024

_http = httpx.Client(timeout=8, follow_redirects=False)
_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def _lock(key: str) -> threading.Lock:
    with _locks_guard:
        return _locks.setdefault(key, threading.Lock())


def _norm(s: str | None) -> str:
    s = re.sub(r"\s*[\(\[](feat|ft|with|con)\.?\s[^\)\]]*[\)\]]", "", (s or "").casefold())
    return re.sub(r"\W+", " ", s).strip()


def _first_artist(artist: str | None) -> str:
    return re.split(r",|&| y | and | x | feat\.? | ft\.? ", artist or "", maxsplit=1)[0].strip()


def _matches(track: dict, title: str, artist: str, duration: float | None) -> bool:
    if _norm(track.get("title_short") or track.get("title")) != _norm(title) and _norm(track.get("title")) != _norm(title):
        return False
    theirs = _norm((track.get("artist") or {}).get("name"))
    mine = _norm(_first_artist(artist))
    if not theirs or not mine or (mine not in theirs and theirs not in mine):
        return False
    if duration and track.get("duration") and abs(float(track["duration"]) - float(duration)) > 3:
        return False
    return bool(track.get("preview"))


def deezer_preview_url(title: str, artist: str, duration: float | None) -> str | None:
    """URL de la muestra de Deezer de esa misma canción, o None."""
    if not title or not artist:
        return None
    first = _first_artist(artist)
    queries = [f'artist:"{first}" track:"{title}"', f"{first} {title}"]
    for q in queries:
        try:
            data = _http.get(_DEEZER_SEARCH, params={"q": q, "limit": 10}).json()
        except Exception as e:
            logger.info("Deezer no responde: %s", e)
            return None
        for track in data.get("data") or []:
            if _matches(track, title, artist, duration):
                url = track["preview"]
                return url if _DEEZER_HOSTS.match(url) else None
    return None


def _prune() -> None:
    try:
        files = sorted((p for p in PREVIEW_DIR.iterdir() if p.is_file()), key=lambda p: p.stat().st_mtime)
    except OSError:
        return
    for p in files[: max(0, len(files) - MAX_FILES)]:
        p.unlink(missing_ok=True)


def _store(path: Path, write) -> Path | None:
    tmp = path.with_suffix(path.suffix + ".part")
    try:
        write(tmp)
        if not tmp.exists() or tmp.stat().st_size == 0:
            return None
        tmp.replace(path)
        _prune()
        return path
    finally:
        tmp.unlink(missing_ok=True)


def _download_deezer(url: str, dest: Path) -> None:
    with _http.stream("GET", url) as r:
        r.raise_for_status()
        size = 0
        with open(dest, "wb") as f:
            for chunk in r.iter_bytes():
                size += len(chunk)
                if size > _MAX_PREVIEW_BYTES:
                    raise ValueError("muestra demasiado grande")
                f.write(chunk)


def _cut_clip(video_id: str, dest: Path) -> None:
    from services.downloader import get_audio_stream_url, invalidate_stream_url

    for _attempt in range(2):
        info = get_audio_stream_url(video_id)
        wait = info.get("availableAt", 0) - time.time()
        if wait > 0:
            time.sleep(min(wait + 0.2, 10))
        duration = float(info.get("duration") or 0)
        start = max(0.0, min(duration * CLIP_START, duration - CLIP_SECONDS)) if duration else 30.0
        headers = "".join(f"{k}: {v}\r\n" for k, v in (info.get("httpHeaders") or {}).items())
        cmd = ["ffmpeg", "-v", "error", "-y", "-headers", headers, "-ss", f"{start:.1f}", "-t", str(CLIP_SECONDS),
               "-i", info["url"], "-vn", "-c:a", "aac", "-b:a", "64k", "-movflags", "+faststart", "-f", "mp4", str(dest)]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        if r.returncode == 0 and dest.exists() and dest.stat().st_size > 0:
            return
        logger.info("Muestra %s: ffmpeg falló (%s)", video_id, (r.stderr or "")[:200])
        invalidate_stream_url(video_id)  # la URL pudo caducar o ser rechazada: otra vez con una nueva
    raise RuntimeError("no se pudo recortar la muestra")


def get_preview(video_id: str, title: str = "", artist: str = "", duration: float | None = None) -> Path:
    """Fichero con la muestra (mp3 de Deezer o m4a propio). Lanza RuntimeError si no se puede."""
    PREVIEW_DIR.mkdir(parents=True, exist_ok=True)
    own = PREVIEW_DIR / f"{video_id}.m4a"
    # Lo de Deezer depende del título/artista que manda el invitado: va en el nombre para que uno
    # no pueda cambiar la muestra que oyen los demás
    meta = hashlib.sha1(f"{_norm(title)}|{_norm(artist)}|{round(duration or 0)}".encode()).hexdigest()[:12]
    deezer = PREVIEW_DIR / f"{video_id}-{meta}.mp3"
    miss = PREVIEW_DIR / f"{video_id}-{meta}.nodeezer"
    with _lock(video_id):
        for p in (deezer, own):
            if p.exists():
                p.touch()
                return p
        if not miss.exists():
            url = deezer_preview_url(title, artist, duration)
            if url:
                try:
                    path = _store(deezer, lambda tmp: _download_deezer(url, tmp))
                    if path:
                        return path
                except Exception as e:
                    logger.info("Muestra de Deezer %s: %s", video_id, e)
            miss.touch()  # no volver a preguntar a Deezer por esta canción
        path = _store(own, lambda tmp: _cut_clip(video_id, tmp))
        if path is None:
            raise RuntimeError("no se pudo preparar la muestra")
        return path


# ---------- sugerencias ----------

_SUGGEST_TTL = 3600
_RADIO_TTL = 1800
_suggest_cache: dict[str, tuple[float, list[dict]]] = {}
_suggest_lock = threading.Lock()


def _cached(key: str, ttl: float, build) -> list[dict]:
    with _suggest_lock:
        hit = _suggest_cache.get(key)
        if hit and time.monotonic() - hit[0] < ttl:
            return hit[1]
    try:
        value = build()
    except Exception as e:
        logger.info("Sugerencias %s: %s", key, e)
        value = hit[1] if hit else []
        return value
    with _suggest_lock:
        _suggest_cache[key] = (time.monotonic(), value)
    return value


_SONG_FIELDS = ("videoId", "title", "artist", "thumbnail", "duration", "durationSeconds")


def _slim(songs: list[dict], limit: int) -> list[dict]:
    seen, out = set(), []
    for s in songs:
        vid = s.get("videoId")
        if vid and vid not in seen:
            seen.add(vid)
            out.append({k: s.get(k) for k in _SONG_FIELDS})
        if len(out) >= limit:
            break
    return out


def suggestions(seed_video_id: str | None, country: str = "ZZ", limit: int = 20) -> dict:
    """Para esta fiesta (radio de lo que suena), lo más escuchado del país y tendencias."""
    from services import youtube_music as yt

    country = country.upper() if re.fullmatch(r"[A-Za-z]{2}", country or "") else "ZZ"
    for_party = (
        _cached(f"radio:{seed_video_id}", _RADIO_TTL, lambda: _slim(yt.get_radio(seed_video_id, limit=limit + 1)[1:], limit))
        if seed_video_id else []
    )
    top = _cached(f"top:{country}", _SUGGEST_TTL, lambda: _slim(yt.get_charts(country)["songs"], limit))
    if not top and country != "ZZ":
        top = _cached("top:ZZ", _SUGGEST_TTL, lambda: _slim(yt.get_charts("ZZ")["songs"], limit))
    trending = _cached("trending", _SUGGEST_TTL, lambda: _slim(yt.get_explore()["trending"], limit))
    return {"forParty": for_party, "top": top, "trending": trending, "country": country}
