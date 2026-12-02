"""Álbum de una canción cuando la lista de la que viene no lo trae.

Los charts, la búsqueda general y las radios que empiezan en un videoclip llegan sin álbum. Para
«Ir al álbum» se pide al abrir el menú (o el reproductor), solo de esa canción:

1. `next` (get_watch_playlist, 1 pista, sin sesión): las canciones (ATV) traen su álbum.
2. Videoclips (OMV) y vídeos: no tienen álbum; se busca la canción con el mismo título y artista
   (`search` filtrado a canciones) y se usa el de esa, solo si coinciden de verdad.

El álbum de una canción no cambia: se guarda en la base de datos (también que no tiene, y si
falló se reintenta al cabo de un día).
"""

import logging
import re
import time
import unicodedata

import db

logger = logging.getLogger(__name__)

SCOPE = "song_album"
RETRY = 24 * 3600
_mem: dict[str, dict] = {}

# «(Official Video)», «[Remastered 2011]»…: lo que se quita de los títulos para compararlos. «Live» o
# «Acoustic Version» se quedan: son otra grabación y su álbum es otro.
_NOISE = re.compile(
    r"[\(\[][^\)\]]*\b(official|video|audio|lyrics?|visuali[sz]er|remaster(ed)?|hd|4k|mv|clip)\b[^\)\]]*[\)\]]",
    re.I,
)


def _norm(text: str | None) -> str:
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(c for c in text if not unicodedata.combining(c)).lower()
    return re.sub(r"[^a-z0-9]+", " ", text).strip()


def clean_title(title: str | None) -> str:
    return _norm(_NOISE.sub(" ", title or ""))


def _artists(item: dict) -> set[str]:
    return {_norm(a.get("name")) for a in item.get("artists") or [] if isinstance(a, dict) and a.get("name")}


def _album(item: dict | None) -> dict | None:
    album = (item or {}).get("album")
    if isinstance(album, dict) and album.get("name") and album.get("id"):
        return {"name": album["name"], "id": album["id"]}
    return None


def match_song(results: list[dict], title: str, artists: set[str]) -> dict | None:
    """Primer resultado que es la misma canción: mismo título (sin «(Official Video)»…) y algún artista en común."""
    want = clean_title(title)
    if not want:
        return None
    for r in results:
        if not _album(r):
            continue
        if clean_title(r.get("title")) != want:
            continue
        if artists and not (artists & _artists(r)):
            continue
        return _album(r)
    return None


def cached(video_id: str) -> dict | None:
    data = _mem.get(video_id)
    if data is None:
        data = db.get_setting(video_id, None, scope=SCOPE)
        if data is not None:
            _mem[video_id] = data
    if data and data.get("failed") and time.time() - data["failed"] > RETRY:
        return None
    return data


def fetch(video_id: str) -> dict:
    from services import youtube_music as ytm

    yt = ytm._ytmusic_public
    try:
        tracks = (yt.get_watch_playlist(videoId=video_id, limit=1) or {}).get("tracks") or []
        track = next((t for t in tracks if t.get("videoId") == video_id), tracks[0] if tracks else {})
        album = _album(track)
        if album is None and track.get("title"):
            artists = _artists(track)
            query = " ".join([clean_title(track["title"]) or track["title"], *sorted(artists)[:1]])
            album = match_song(yt.search(query, filter="songs", limit=10) or [], track["title"], artists)
        data = {"album": album, "at": time.time()}
    except Exception as e:
        logger.info("Sin álbum de %s: %s", video_id, e)
        data = {"failed": time.time()}
    _mem[video_id] = data
    try:
        db.set_setting(video_id, data, scope=SCOPE)
    except Exception:
        pass
    return data


def get(video_id: str) -> dict | None:
    """{name, id} del álbum de la canción, o None si no tiene (o no se encuentra)."""
    data = cached(video_id)
    if data is None:
        data = fetch(video_id)
    return None if data.get("failed") else data.get("album")
