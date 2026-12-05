"""Fecha, duración exacta y visualizaciones de episodios (y vídeos) de YouTube.

La lista de episodios de YouTube Music no trae la fecha (en su lugar pone las visualizaciones,
"96K views") y la duración viene en texto. get_song sí las da, pero cuesta ~1 s por episodio:
se guardan en la base de datos (no cambian), se piden en el momento solo las que hacen falta
para lo que se muestra y el resto se completa en segundo plano. Las que fallan se reintentan
al cabo de un día. Lo usan la API web (/api/podcast…) y Subsonic.
"""

import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import db
from services.users import with_current_user

logger = logging.getLogger(__name__)

SCOPE = "episode_meta"
RETRY = 24 * 3600
_SYNC_WORKERS = 8
_lock = threading.Lock()
_mem: dict[str, dict] = {}
_pending: set[str] = set()
_bg = ThreadPoolExecutor(max_workers=3, thread_name_prefix="episode-meta")
_DATE_FORMATS = ("%b %d, %Y", "%d %b %Y", "%Y-%m-%d", "%B %d, %Y")
# "96K views", "1.2M visualizaciones", "350 views"…: no es una fecha
_VIEWS_TEXT = re.compile(r"^\s*[\d.,]+\s*[KMB]?\s*(views?|visualizaciones|reproducciones)\s*$", re.I)


def absolute_date(text: str | None) -> str | None:
    """Fecha ISO si el texto es una fecha absoluta ("Jan 15, 2024"); las relativas, None."""
    if not text:
        return None
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(text.strip(), fmt).replace(tzinfo=timezone.utc).isoformat().replace("+00:00", "Z")
        except ValueError:
            continue
    return None


def iso_utc(text: str | None) -> str | None:
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return absolute_date(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def cached(video_id: str) -> dict | None:
    """Metadatos guardados; None si faltan (o si falló hace más de un día)."""
    meta = _mem.get(video_id)
    if meta is None:
        meta = db.get_setting(video_id, None, scope=SCOPE)
        if meta is not None:
            _mem[video_id] = meta
    if meta and meta.get("failed") and time.time() - meta["failed"] > RETRY:
        return None
    if meta and not meta.get("failed") and "author" not in meta:
        return None  # guardado antes de que se pidiera el autor
    return meta


def fetch(video_id: str) -> dict:
    from services import youtube_music as ytm

    try:
        song = ytm._get_ytmusic().get_song(video_id)
        micro = (song.get("microformat") or {}).get("microformatDataRenderer") or {}
        details = song.get("videoDetails") or {}
        meta = {
            "date": iso_utc(micro.get("publishDate") or micro.get("uploadDate")),
            "seconds": int(details.get("lengthSeconds") or 0) or None,
            "views": int(details.get("viewCount") or 0) or None,
            "author": details.get("author") or None,
            "at": time.time(),
        }
        if not meta["date"] and not meta["seconds"]:
            meta = {"failed": time.time()}
    except Exception as e:
        logger.info("Sin metadatos de %s: %s", video_id, e)
        meta = {"failed": time.time()}
    _mem[video_id] = meta
    try:
        db.set_setting(video_id, meta, scope=SCOPE)
    except Exception:
        pass
    return meta


def _fetch_bg(video_id: str) -> None:
    try:
        fetch(video_id)
    finally:
        with _lock:
            _pending.discard(video_id)


def ensure(video_ids: list[str], wait: int = 0) -> None:
    """Pide los que falten: los `wait` primeros ahora (en paralelo), el resto en segundo plano."""
    missing = [v for v in dict.fromkeys(video_ids) if v and cached(v) is None]
    if not missing:
        return
    now_ids, later = missing[:wait], missing[wait:]
    if now_ids:
        with ThreadPoolExecutor(max_workers=_SYNC_WORKERS) as pool:
            list(pool.map(with_current_user(fetch), now_ids))
    with _lock:
        queue = [v for v in later if v not in _pending]
        _pending.update(queue)
    for v in queue:
        _bg.submit(with_current_user(_fetch_bg), v)


STALE = 30 * 24 * 3600  # las reproducciones cambian: se refrescan en segundo plano cada mes


def stats(video_ids: list[str], wait: int = 40) -> dict[str, dict]:
    """Reproducciones, fecha y duración exacta de cada canción (para la lista): las que falten se piden ya
    (hasta `wait`) y las antiguas se refrescan en segundo plano sin hacer esperar."""
    ids = list(dict.fromkeys(v for v in video_ids if v))
    ensure(ids, wait=wait)
    out: dict[str, dict] = {}
    stale: list[str] = []
    for v in ids:
        meta = cached(v)
        if not meta or meta.get("failed"):
            continue
        if time.time() - (meta.get("at") or 0) > STALE:
            stale.append(v)
        out[v] = {"views": meta.get("views"), "publishedAt": meta.get("date"), "durationSeconds": meta.get("seconds")}
    with _lock:
        queue = [v for v in stale if v not in _pending]
        _pending.update(queue)
    for v in queue:
        _bg.submit(with_current_user(_fetch_bg), v)
    return out


def enrich(episode: dict) -> dict:
    """Añade al episodio (formato de la API web) publishedAt, views y la duración exacta.

    Si `date` son en realidad visualizaciones ("96K views"), se quita: el frontend muestra
    la fecha de publishedAt y las visualizaciones de views.
    """
    vid = episode.get("videoId")
    meta = (cached(vid) if vid else None) or {}
    out = dict(episode)
    date_text = out.get("date")
    if date_text and _VIEWS_TEXT.match(str(date_text)):
        out["date"] = None
        out.setdefault("viewsText", date_text)
    published = meta.get("date") or absolute_date(date_text)
    if published:
        out["publishedAt"] = published
    if meta.get("views"):
        out["views"] = meta["views"]
    if not out.get("artist") and meta.get("author"):
        out["artist"] = meta["author"]
    if meta.get("seconds"):
        out["durationSeconds"] = meta["seconds"]
        out["duration"] = None  # el texto ("1 hr 16 min") es aproximado: que se formatee el exacto
    return out


def enrich_all(episodes: list[dict], wait: int = 20) -> list[dict]:
    """Asegura los metadatos (los `wait` primeros en el momento) y enriquece la lista."""
    ensure([e.get("videoId") for e in episodes if e.get("videoId")], wait=wait)
    return [enrich(e) for e in episodes]
