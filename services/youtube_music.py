"""Acceso a YouTube Music mediante ytmusicapi y formateo de respuestas."""

import logging
import re
import threading
import time
import weakref
from concurrent.futures import ThreadPoolExecutor
from datetime import date

from ytmusicapi import YTMusic

from services.auth import get_authenticated_ytmusic
from services.users import with_current_user

logger = logging.getLogger(__name__)

# Instancia sin autenticar (siempre disponible)
_ytmusic_public = YTMusic()
ytmusic = _ytmusic_public  # compatibilidad


class AuthRequiredError(ValueError):
    """La operación requiere credenciales de YouTube Music."""


def _get_ytmusic(require_auth: bool = False) -> YTMusic:
    auth = get_authenticated_ytmusic()
    if require_auth and auth is None:
        raise AuthRequiredError("Se requiere autenticación de YouTube Music")
    return auth or _ytmusic_public


def _thumb(item: dict) -> str | None:
    # get_watch_playlist (radio, cola) usa "thumbnail"; el resto "thumbnails"
    thumbnails = item.get("thumbnails") or item.get("thumbnail") or []
    if isinstance(thumbnails, list) and thumbnails:
        return thumbnails[-1].get("url")
    return None


def _length_seconds(text: str | None) -> int:
    """'3:45' / '1:02:03' -> segundos (0 si no se puede)."""
    if not text or not isinstance(text, str):
        return 0
    total = 0
    for part in text.split(":"):
        if not part.isdigit():
            return 0
        total = total * 60 + int(part)
    return total


def _artists(item: dict) -> list[dict]:
    result = []
    for a in item.get("artists") or []:
        if isinstance(a, dict) and a.get("name"):
            result.append({"name": a["name"], "id": a.get("id")})
    return result


def _album(item: dict) -> dict | None:
    album = item.get("album")
    if isinstance(album, dict) and album.get("name"):
        return {"name": album["name"], "id": album.get("id")}
    return None


_COUNT_RE = re.compile(r"^\s*([\d.,]+)\s*([KMB])?", re.I)
_MULT = {"K": 1_000, "M": 1_000_000, "B": 1_000_000_000}


def _count(text) -> int | None:
    """Reproducciones de YouTube Music ("1.2M", "38K", "1,234 plays") como número."""
    if isinstance(text, int):
        return text or None
    m = _COUNT_RE.match(str(text or ""))
    if not m:
        return None
    num, suffix = m.group(1), (m.group(2) or "").upper()
    try:
        value = float(num.replace(",", "")) if suffix else int(num.replace(",", "").replace(".", ""))
    except ValueError:
        return None
    return int(value * _MULT.get(suffix, 1)) or None


def _format_song(song: dict, fallback_artist: str = "Unknown Artist") -> dict:
    artists = _artists(song)
    album = _album(song)
    data = {
        "videoId": song.get("videoId"),
        "title": song.get("title", "Unknown Title"),
        "artist": ", ".join(a["name"] for a in artists) if artists else fallback_artist,
        "artists": artists,
        "artistId": next((a["id"] for a in artists if a.get("id")), None),
        "album": album,
        "albumId": album.get("id") if album else None,
        "thumbnail": _thumb(song),
        "duration": song.get("duration") or song.get("length"),
        "durationSeconds": song.get("duration_seconds") or _length_seconds(song.get("duration") or song.get("length")),
        "type": "song",
    }
    if song.get("setVideoId"):
        data["setVideoId"] = song["setVideoId"]
    if song.get("likeStatus"):
        data["likeStatus"] = song["likeStatus"]
    views = _count(song.get("views"))
    if views:
        data["views"] = views  # álbumes, canciones del artista y vídeos de la búsqueda
    return data


# Compatibilidad con el nombre anterior
_format_library_song = _format_song


def search_songs(query: str, limit: int = 20) -> list[dict]:
    results = _get_ytmusic().search(query, filter="songs", limit=limit)
    return [_format_song(s) for s in results if s.get("videoId")]


def search_by_genre(genre: str, limit: int = 20) -> list[dict]:
    return search_songs(f"{genre} music", limit=limit)


def search_podcasts(query: str, limit: int = 20) -> list[dict]:
    results = _get_ytmusic().search(query, filter="podcasts", limit=limit)
    return [_format_podcast(p) for p in results]


def search_episodes(query: str, limit: int = 20) -> list[dict]:
    results = _get_ytmusic().search(query, filter="episodes", limit=limit)
    return [_format_episode(e) for e in results]


def get_home() -> list[dict]:
    try:
        home = _get_ytmusic().get_home(limit=3)
        songs = []
        for section in home:
            for item in section.get("contents") or []:
                if isinstance(item, dict) and item.get("videoId"):
                    songs.append(_format_song(item))
        if songs:
            return songs[:20]
    except Exception as e:
        logger.warning("get_home falló: %s", e)
    return search_songs(f"top hits {date.today().year}", limit=20)


def get_song_info(video_id: str) -> dict | None:
    try:
        song = _get_ytmusic().get_song(video_id)
        details = song.get("videoDetails", {})
        return {
            "videoId": video_id,
            "title": details.get("title", "Unknown"),
            "artist": details.get("author", "Unknown"),
            "duration": int(details.get("lengthSeconds", 0) or 0),
        }
    except Exception:
        return None


# ============ Navegación: artista, álbum, radio, letras ============


def get_artist(channel_id: str) -> dict:
    artist = _get_ytmusic().get_artist(channel_id)
    name = artist.get("name", "Unknown Artist")

    def releases(key: str) -> list[dict]:
        section = artist.get(key) or {}
        return [
            {
                "albumId": r.get("browseId"),
                "title": r.get("title"),
                "year": r.get("year"),
                "thumbnail": _thumb(r),
                "type": r.get("type") or key[:-1],
            }
            for r in section.get("results") or []
            if r.get("browseId")
        ]

    def has_more(key: str) -> bool:
        section = artist.get(key) or {}
        return bool(section.get("browseId") and section.get("params"))

    songs_section = artist.get("songs") or {}
    return {
        "artistId": channel_id,
        "name": name,
        "description": artist.get("description") or "",
        "thumbnail": _thumb(artist),
        "songsPlaylistId": songs_section.get("browseId"),
        "songs": [_format_song(s, name) for s in songs_section.get("results") or [] if s.get("videoId")],
        "albums": releases("albums"),
        "singles": releases("singles"),
        # Hay más de los que caben en la ficha: se piden con get_artist_releases
        "albumsMore": has_more("albums"),
        "singlesMore": has_more("singles"),
    }


def _release_from_item(item: dict, kind: str) -> dict | None:
    """Un álbum o sencillo de la cuadrícula «Ver todo», tolerando elementos sin enlace en el título."""
    r = item.get("musicTwoRowItemRenderer") or {}
    title_run = ((r.get("title") or {}).get("runs") or [{}])[0]
    browse_id = (
        ((title_run.get("navigationEndpoint") or {}).get("browseEndpoint") or {}).get("browseId")
        or ((r.get("navigationEndpoint") or {}).get("browseEndpoint") or {}).get("browseId")
    )
    if not browse_id or not browse_id.startswith("MPRE"):
        return None
    thumbs = (((r.get("thumbnailRenderer") or {}).get("musicThumbnailRenderer") or {}).get("thumbnail") or {}).get(
        "thumbnails"
    ) or []
    texts = [x.get("text", "") for x in (r.get("subtitle") or {}).get("runs") or [] if x.get("text", "").strip(" •")]
    year = next((t for t in texts if t.isdigit() and len(t) == 4), None)
    rtype = next((t for t in texts if not t.isdigit()), None)
    return {
        "albumId": browse_id,
        "title": title_run.get("text"),
        "year": year,
        "thumbnail": thumbs[-1].get("url") if thumbs else None,
        "type": rtype or kind[:-1],
    }


def get_artist_releases(channel_id: str, kind: str) -> list[dict]:
    """Todos los álbumes (kind="albums") o sencillos y EP (kind="singles") de un artista, 15 min en memoria."""

    def build() -> list[dict]:
        client = _get_ytmusic()
        section = client.get_artist(channel_id).get(kind) or {}
        if not (section.get("browseId") and section.get("params")):
            # Caben todos en la ficha
            return get_artist(channel_id)[kind]
        try:
            raw = client.get_artist_albums(section["browseId"], section["params"], limit=None)
            out = [
                {
                    "albumId": r.get("browseId"),
                    "title": r.get("title"),
                    "year": r.get("year"),
                    "thumbnail": _thumb(r),
                    "type": r.get("type") or kind[:-1],
                }
                for r in raw
                if r.get("browseId")
            ]
        except (KeyError, TypeError, IndexError):
            # ytmusicapi falla si algún elemento no trae enlace en el título: se lee la primera página a mano
            logger.info("get_artist_albums falló para %s/%s; lectura tolerante", channel_id, kind)
            response = client._send_request("browse", {"browseId": section["browseId"], "params": section["params"]})
            out = [x for x in (_release_from_item(i, kind) for i in _find_grid_items(response)) if x]
        seen: set[str] = set()
        return [r for r in out if not (r["albumId"] in seen or seen.add(r["albumId"]))]

    return _full_cached(f"releases:{kind}:{channel_id}", build)


def _find_grid_items(node) -> list[dict]:
    """Elementos de la primera cuadrícula (gridRenderer) de una respuesta de browse."""
    if isinstance(node, dict):
        grid = node.get("gridRenderer")
        if isinstance(grid, dict) and isinstance(grid.get("items"), list):
            return grid["items"]
        children = node.values()
    elif isinstance(node, list):
        children = node
    else:
        return []
    for child in children:
        found = _find_grid_items(child)
        if found:
            return found
    return []


def _same_title(a: str | None, b: str | None) -> bool:
    norm = lambda s: re.sub(r"\W+", " ", (s or "").casefold()).strip()  # noqa: E731
    return norm(a) == norm(b)


def _album_audio_tracks(yt: YTMusic, album: dict) -> None:
    """Cambia los videoclips del álbum por la pista de audio de ese tema.

    En los álbumes con videoclips (OMV), YouTube pone el vídeo en lugar de la pista: dura otra cosa
    y, si el álbum trae otra versión del mismo tema (12", remezcla…), las dos llevan el mismo vídeo.
    La lista de audio del álbum (`audioPlaylistId`, OLAK5uy…) tiene la pista de cada tema, la que
    suena en YouTube Music. Solo se pide si hay algún tema que no es pista de audio.
    """
    tracks = [t for t in album.get("tracks") or [] if t.get("videoId")]
    swap = [i for i, t in enumerate(tracks) if t.get("videoType") and t["videoType"] != "MUSIC_VIDEO_TYPE_ATV"]
    if not swap or not album.get("audioPlaylistId"):
        return
    try:
        audio = [t for t in yt.get_playlist(album["audioPlaylistId"], limit=None).get("tracks") or [] if t.get("videoId")]
    except Exception as e:
        logger.info("Sin lista de audio del álbum %s: %s", album.get("audioPlaylistId"), e)
        return
    used = {t["videoId"] for t in tracks}
    for i in swap:
        t = tracks[i]
        # La misma posición si cuadra; si no, el tema con el mismo título y duración
        candidates = ([audio[i]] if i < len(audio) else []) + audio
        for a in candidates:
            if a["videoId"] in used or not _same_title(a.get("title"), t.get("title")):
                continue
            if t.get("duration_seconds") and a.get("duration_seconds") and abs(t["duration_seconds"] - a["duration_seconds"]) > 3:
                continue
            used.add(a["videoId"])
            t["videoId"] = a["videoId"]
            t["videoType"] = a.get("videoType") or "MUSIC_VIDEO_TYPE_ATV"
            t.pop("views", None)  # eran las del videoclip
            break


def get_album(browse_id: str) -> dict:
    yt = _get_ytmusic()
    album = yt.get_album(browse_id)
    _album_audio_tracks(yt, album)
    artists = _artists(album)
    artist_name = ", ".join(a["name"] for a in artists) if artists else "Unknown Artist"
    thumbnail = _thumb(album)
    tracks = []
    for t in album.get("tracks") or []:
        if not t.get("videoId"):
            continue
        song = _format_song(t, artist_name)
        song["thumbnail"] = song["thumbnail"] or thumbnail
        song["album"] = song["album"] or {"name": album.get("title"), "id": browse_id}
        song["albumId"] = song["albumId"] or browse_id
        tracks.append(song)
    return {
        "albumId": browse_id,
        "title": album.get("title", "Unknown Album"),
        "artist": artist_name,
        "artists": artists,
        "year": album.get("year"),
        "thumbnail": thumbnail,
        "description": album.get("description") or "",
        "trackCount": album.get("trackCount") or len(tracks),
        "tracks": tracks,
    }


def get_radio(video_id: str, limit: int = 50) -> list[dict]:
    watch = _get_ytmusic().get_watch_playlist(videoId=video_id, limit=limit, radio=True)
    return [_format_song(t) for t in watch.get("tracks") or [] if t.get("videoId")][:limit]


def get_lyrics(video_id: str) -> dict | None:
    """Letra de la canción (sincronizada si la hay).

    Se prueba primero con la sesión del usuario y, si con ella no sale letra o falla, sin sesión:
    con algunas cuentas YouTube Music no devuelve la pestaña de letra o rechaza la petición.
    """
    auth = get_authenticated_ytmusic()
    clients = [c for c in (auth, _ytmusic_public) if c is not None]
    errors: list[Exception] = []
    for client in clients:
        try:
            result = _lyrics_with(client, video_id)
        except Exception as e:
            errors.append(e)
            logger.info("Letra de %s no disponible (%s): %s", video_id, "sesión" if client is auth else "pública", e)
            continue
        if result:
            return result
    if len(errors) == len(clients):
        raise errors[-1]
    return None


def _lyrics_with(yt: YTMusic, video_id: str) -> dict | None:
    watch = yt.get_watch_playlist(videoId=video_id, limit=1)
    browse_id = watch.get("lyrics")
    if not browse_id:
        return None

    plain = None
    try:
        timed = yt.get_lyrics(browse_id, timestamps=True)
        if timed and timed.get("hasTimestamps") and isinstance(timed.get("lyrics"), list):
            synced = [
                {"text": line.text, "start_ms": line.start_time, "end_ms": line.end_time}
                for line in timed["lyrics"]
            ]
            lyrics = "\n".join(line["text"] for line in synced)
            return {"lyrics": lyrics, "source": timed.get("source"), "synced": synced}
        plain = timed
    except Exception as e:
        logger.debug("Letras sincronizadas no disponibles: %s", e)

    if plain is None:
        plain = yt.get_lyrics(browse_id)
    if not plain or not plain.get("lyrics"):
        return None
    lyrics = plain["lyrics"]
    if not isinstance(lyrics, str):
        lyrics = "\n".join(getattr(line, "text", str(line)) for line in lyrics)
    return {"lyrics": lyrics, "source": plain.get("source"), "synced": None}


# ============ Biblioteca (requiere autenticación) ============


# Playlists de la biblioteca de cada cuenta: se piden mucho (diálogo «Añadir a playlist», Biblioteca,
# alarmas) y YouTube las da paginadas (varias peticiones si hay muchas). Se guardan un rato por
# instancia autenticada (volver a iniciar sesión crea otra) y se invalidan con los cambios que pasan
# por aquí. Lo cambiado desde YouTube Music directamente se ve al caducar o pidiendo `fresh`.
_PLAYLISTS_TTL = 30 * 60
_playlists_cache: "weakref.WeakKeyDictionary[YTMusic, tuple[float, int, list[dict]]]" = weakref.WeakKeyDictionary()
_playlists_lock = threading.Lock()


def get_library_playlists(limit: int = 500, fresh: bool = False) -> list[dict]:
    client = _get_ytmusic(require_auth=True)
    with _playlists_lock:
        hit = _playlists_cache.get(client)
    # Lo guardado vale si se pidió al menos lo mismo (o vino todo: menos de lo pedido)
    if hit and not fresh and time.monotonic() - hit[0] < _PLAYLISTS_TTL and (hit[1] >= limit or len(hit[2]) < hit[1]):
        return [dict(p) for p in hit[2][:limit]]
    playlists = [_format_playlist(p) for p in client.get_library_playlists(limit=limit)]
    with _playlists_lock:
        _playlists_cache[client] = (time.monotonic(), limit, playlists)
    return [dict(p) for p in playlists]


def invalidate_library_playlists() -> None:
    """La lista de playlists ha cambiado (creada, borrada, renombrada…): se vuelve a pedir."""
    client = get_authenticated_ytmusic()
    if client is not None:
        with _playlists_lock:
            _playlists_cache.pop(client, None)


def _bump_track_count(playlist_id: str, delta: int) -> None:
    """Añadir o quitar una canción solo cambia su número: se ajusta sin volver a pedir la lista."""
    client = get_authenticated_ytmusic()
    if client is None:
        return
    with _playlists_lock:
        hit = _playlists_cache.get(client)
        for p in hit[2] if hit else []:
            if p.get("playlistId") == playlist_id and isinstance(p.get("trackCount"), int):
                p["trackCount"] = max(0, p["trackCount"] + delta)


def _find_renderers(node, name: str):
    """Todos los `name` (renderers de YouTube) que haya en una respuesta, a cualquier profundidad."""
    if isinstance(node, dict):
        if name in node:
            yield node[name]
        for v in node.values():
            yield from _find_renderers(v, name)
    elif isinstance(node, list):
        for v in node:
            yield from _find_renderers(v, name)


def _text(node) -> str:
    if not isinstance(node, dict):
        return ""
    return node.get("simpleText") or "".join(r.get("text", "") for r in node.get("runs") or [] if isinstance(r, dict))


def get_add_to_playlist_options(video_id: str) -> list[dict]:
    """Playlists en las que se puede guardar la canción y si ya la tienen.

    Es lo que consulta YouTube Music al abrir «Guardar en playlist» (`playlist/get_add_to_playlist`):
    una sola petición con cada playlist editable (id, título, privacidad) y `containsSelectedVideos`
    = ALL / NONE. No trae portada ni número de canciones. ytmusicapi no lo expone: `_send_request`.
    """
    yt = _get_ytmusic(require_auth=True)
    response = yt._send_request("playlist/get_add_to_playlist", {"videoIds": [video_id]})
    return [
        {"playlistId": r["playlistId"], "title": _text(r.get("title")), "privacy": r.get("privacy"),
         "contains": r.get("containsSelectedVideos") == "ALL"}
        for r in _find_renderers(response, "playlistAddToOptionRenderer")
        if isinstance(r, dict) and r.get("playlistId")
    ]


def get_playlists_containing(video_id: str) -> list[str]:
    """Playlists propias que ya contienen la canción."""
    return [o["playlistId"] for o in get_add_to_playlist_options(video_id) if o["contains"]]


def get_liked_songs(limit: int = 5000) -> dict:
    liked = _get_ytmusic(require_auth=True).get_liked_songs(limit=limit)
    tracks = [t for t in liked.get("tracks") or [] if t.get("videoId")]
    return {
        "playlistId": "LM",
        "title": "Canciones que me gustan",
        "trackCount": liked.get("trackCount") or len(tracks),
        "tracks": [_format_song(t) for t in tracks],
    }


NEW_EPISODES_ID = "RDPN"


def get_new_episodes(playlist_id: str = NEW_EPISODES_ID) -> dict:
    """«New Episodes»: lista automática de episodios nuevos de tus podcasts (no es una playlist normal)."""
    data = _get_ytmusic(require_auth=True).get_episodes_playlist(playlist_id)
    episodes = [e for e in data.get("episodes") or [] if e.get("videoId")]
    return {
        "playlistId": playlist_id,
        "title": data.get("title") or "New Episodes",
        "description": data.get("description") or "",
        "trackCount": len(episodes),
        "thumbnail": _thumb(data),
        # El podcast de cada episodio no viene aquí: lo completa services/episode_meta (author)
        "tracks": [_format_podcast_episode(e, "") for e in episodes],
    }


def get_playlist(playlist_id: str, limit: int = 5000) -> dict:
    if playlist_id == "LM":
        return get_liked_songs(limit=limit)
    if playlist_id == NEW_EPISODES_ID:
        return get_new_episodes(playlist_id)
    playlist = _get_ytmusic().get_playlist(playlist_id, limit=limit)
    tracks = [t for t in playlist.get("tracks") or [] if t.get("videoId")]
    return {
        "playlistId": playlist_id,
        "title": playlist.get("title", "Unknown Playlist"),
        "description": playlist.get("description") or "",
        "trackCount": playlist.get("trackCount") or len(tracks),
        "thumbnail": _thumb(playlist),
        "tracks": [_format_song(t) for t in tracks],
    }


def create_playlist(title: str, description: str = "", privacy: str = "PRIVATE") -> dict:
    result = _get_ytmusic(require_auth=True).create_playlist(title, description, privacy_status=privacy)
    if not isinstance(result, str):
        raise RuntimeError("YouTube Music no devolvió un playlistId")
    invalidate_library_playlists()
    return {"playlistId": result, "title": title, "description": description, "privacy": privacy}


def add_song_to_playlist(playlist_id: str, video_id: str) -> dict:
    result = _get_ytmusic(require_auth=True).add_playlist_items(playlist_id, [video_id])
    if isinstance(result, dict) and (
        result.get("status") == "STATUS_SUCCEEDED" or result.get("playlistEditResults")
    ):
        _bump_track_count(playlist_id, 1)
        return {"success": True, "message": "Canción añadida correctamente"}
    return {"success": False, "message": "Error al añadir la canción"}


def remove_song_from_playlist(playlist_id: str, video_id: str, set_video_id: str | None = None) -> dict:
    yt = _get_ytmusic(require_auth=True)
    if not set_video_id:
        playlist = yt.get_playlist(playlist_id, limit=None)
        set_video_id = next(
            (t.get("setVideoId") for t in playlist.get("tracks") or [] if t.get("videoId") == video_id),
            None,
        )
    if not set_video_id:
        return {"success": False, "message": "Canción no encontrada en la playlist"}

    result = yt.remove_playlist_items(playlist_id, [{"videoId": video_id, "setVideoId": set_video_id}])
    status = result.get("status") if isinstance(result, dict) else result
    if status == "STATUS_SUCCEEDED":
        _bump_track_count(playlist_id, -1)
        return {"success": True, "message": "Canción eliminada de la playlist"}
    return {"success": False, "message": "Error al eliminar la canción"}


def delete_playlist(playlist_id: str) -> dict:
    result = _get_ytmusic(require_auth=True).delete_playlist(playlist_id)
    invalidate_library_playlists()
    status = result.get("status") if isinstance(result, dict) else result
    if status == "STATUS_SUCCEEDED" or (isinstance(result, dict) and "status" not in result and result):
        return {"success": True, "message": "Playlist eliminada correctamente"}
    return {"success": False, "message": "Error al eliminar la playlist"}


def can_save_playlist(playlist_id: str) -> bool:
    """Listas que YouTube Music deja guardar en la biblioteca: no los mixes/radios (RD…, salvo las
    playlists oficiales RDCLAK…) ni las especiales (Me gusta, episodios, Ver más tarde)."""
    if not playlist_id or playlist_id in ("LM", "SE", "LL", "WL"):
        return False
    return playlist_id.startswith("RDCLAK") or not playlist_id.startswith("RD")


def get_playlist_saved(playlist_id: str) -> dict:
    """¿Está la playlist en la biblioteca? `saved` None sin sesión; `owned` si es una playlist propia.

    YouTube no lo dice en la página de la playlist de forma fiable: se mira la lista de la
    biblioteca (que se guarda un rato en el servidor).
    """
    if get_authenticated_ytmusic() is None:
        return {"playlistId": playlist_id, "saved": None, "owned": False, "canSave": False}
    match = next((p for p in get_library_playlists() if p.get("playlistId") == playlist_id), None)
    owned = bool(match and match.get("owned"))
    return {"playlistId": playlist_id, "saved": match is not None, "owned": owned,
            "canSave": not owned and can_save_playlist(playlist_id)}


def set_playlist_saved(playlist_id: str, saved: bool) -> dict:
    """Guardar (o quitar) en la biblioteca una playlist de otro, como el botón de YouTube Music."""
    if not can_save_playlist(playlist_id):
        raise ValueError("Esta lista no se puede guardar en la biblioteca")
    # Las propias ya están en la biblioteca: «quitarlas» así no tiene sentido (se borran con DELETE)
    if any(p.get("playlistId") == playlist_id and p.get("owned") for p in get_library_playlists()):
        raise ValueError("Es una playlist tuya")
    _get_ytmusic(require_auth=True).rate_playlist(playlist_id, "LIKE" if saved else "INDIFFERENT")
    invalidate_library_playlists()
    return {"playlistId": playlist_id, "saved": saved}


def rate_song(video_id: str, rating: str) -> dict:
    from ytmusicapi.models.content.enums import LikeStatus

    _get_ytmusic(require_auth=True).rate_song(video_id, LikeStatus(rating))
    return {"success": True, "rating": rating}


# ============ Podcasts y canales ============


# Lista completa de episodios (para paginar en la web y para Subsonic), 15 min en memoria
EPISODES_PAGE = 100
_FULL_TTL = 15 * 60
_full_cache: dict[str, tuple[float, dict]] = {}
_full_lock = threading.Lock()
_full_building: dict[str, threading.Event] = {}


def _full_fresh(key: str):
    with _full_lock:
        hit = _full_cache.get(key)
    return hit[1] if hit and time.monotonic() - hit[0] < _FULL_TTL else None


def _full_cached(key: str, build):
    """Valor de `build()` guardado 15 min; si ya lo está construyendo otro hilo, se espera a ese."""
    while True:
        value = _full_fresh(key)
        if value is not None:
            return value
        with _full_lock:
            event = _full_building.get(key)
            owner = event is None
            if owner:
                event = _full_building[key] = threading.Event()
        if owner:
            break
        if not event.wait(300) or _full_fresh(key) is None:
            return build()  # el otro falló o tarda demasiado: se construye aquí
    try:
        value = build()
        with _full_lock:
            _full_cache[key] = (time.monotonic(), value)
            if len(_full_cache) > 100:
                for k, _ in sorted(_full_cache.items(), key=lambda kv: kv[1][0])[:20]:
                    _full_cache.pop(k, None)
        return value
    finally:
        with _full_lock:
            _full_building.pop(key, None)
        event.set()


def _warm_full(show_id: str) -> None:
    """Prepara en segundo plano la lista completa de episodios (para las páginas más profundas)."""
    with _full_lock:
        if show_id in _full_building:
            return

    def run():
        try:
            get_podcast_details(show_id, all_episodes=True)
        except Exception as e:
            logger.info("Lista completa de %s: %s", show_id, e)

    threading.Thread(target=with_current_user(run), name=f"episodes-{show_id[:12]}", daemon=True).start()


def get_podcast_details(podcast_id: str, all_episodes: bool = False) -> dict:
    """Podcast o canal con sus episodios.

    Por defecto, la primera página (~100 de un podcast, ~10 de un canal) con `continuation`
    para pedir el resto con get_show_episodes_page. Con `all_episodes` (clientes Subsonic, que
    no paginan), todos.
    """
    if all_episodes:
        return _full_cached(podcast_id, lambda: _podcast_details(podcast_id, True))
    data = _podcast_details(podcast_id, False)
    count = len(data["episodes"])
    more = count >= EPISODES_PAGE if data["type"] == "podcast" else bool(data.pop("_more", False))
    data.pop("_more", None)
    return {**data, "continuation": f"p:{count}" if more else None, "hasMore": more}


def _podcast_details(podcast_id: str, all_episodes: bool, upto: int | None = None) -> dict:
    """`upto`: al menos esos episodios (de un podcast) o la pestaña «Episodios» (de un canal)."""
    yt = _get_ytmusic()
    if podcast_id.startswith("UC"):
        try:
            return _get_channel_as_podcast(yt, podcast_id, all_episodes, tab=bool(upto))
        except Exception as e:
            logger.debug("No es un canal (%s), probando como podcast", e)

    try:
        podcast = yt.get_podcast(podcast_id, limit=None if all_episodes else (upto or EPISODES_PAGE))
    except Exception:
        if "UC" in podcast_id:
            return _get_channel_as_podcast(yt, podcast_id, all_episodes, tab=bool(upto))
        raise

    author = podcast.get("author", {})
    author_name = author.get("name", "Unknown") if isinstance(author, dict) else str(author or "Unknown")
    title = podcast.get("title", "Unknown Podcast")
    author_id = author.get("id") if isinstance(author, dict) else None
    return {
        "podcastId": podcast_id,
        "title": title,
        "author": author_name,
        "authorId": author_id if isinstance(author_id, str) and author_id.startswith("UC") else None,
        "description": podcast.get("description", ""),
        "thumbnail": _thumb(podcast),
        "episodes": [_format_podcast_episode(ep, title) for ep in podcast.get("episodes", [])],
        "type": "podcast",
    }


def _get_channel_as_podcast(yt: YTMusic, channel_id: str, all_episodes: bool = False, tab: bool = False) -> dict:
    """Canal como podcast.

    La portada trae ~10 episodios y la pestaña «Episodios» como mucho ~180 (YouTube Music no
    da más ni permite continuar). Con `all_episodes` se suman los de los podcasts del canal,
    que sí tienen la lista completa: primero los de la pestaña (los más recientes) y después
    los que falten. Con `tab`, solo la pestaña (sin los podcasts, que pueden ser miles).
    """
    if all_episodes:
        # La misma pestaña con la que se han servido las primeras páginas: YouTube la devuelve
        # cada vez en otro orden y, si no, al pasar a la lista completa se repetirían episodios
        data = _channel_tab(channel_id)
        return {**data, "episodes": _with_channel_podcasts(channel_id, data)}
    channel = yt.get_channel(channel_id)
    title = channel.get("title", "Unknown Channel")
    params = (channel.get("episodes") or {}).get("params")
    podcasts = [p["browseId"] for p in (channel.get("podcasts") or {}).get("results", []) if p.get("browseId")]
    episodes = [_format_channel_episode(ep, title) for ep in (channel.get("episodes") or {}).get("results", [])]
    if tab:
        if params:
            try:
                result = yt.get_channel_episodes(channel_id, params=params)
                items = result if isinstance(result, list) else result.get("results", [])
                if len(items) > len(episodes):
                    episodes = [_format_channel_episode(ep, title) for ep in items]
            except Exception as e:
                logger.info("Episodios del canal %s: %s", channel_id, e)
    return {
        "podcastId": channel_id,
        "title": title,
        "author": title,
        "description": channel.get("description", ""),
        "thumbnail": _thumb(channel),
        "episodes": episodes,
        # Podcasts del canal (p. ej. el que tiene la lista completa de episodios)
        "podcasts": podcasts,
        "type": "channel",
        "_more": bool(params or podcasts),
    }


def _channel_tab(channel_id: str) -> dict:
    """Canal con su pestaña «Episodios» (guardada como la lista completa)."""
    return _full_cached(f"tab:{channel_id}", lambda: _get_channel_as_podcast(_get_ytmusic(), channel_id, tab=True))


def _with_channel_podcasts(channel_id: str, data: dict) -> list[dict]:
    """Episodios de la pestaña y, detrás, los de los podcasts del canal que falten."""
    episodes = list(data["episodes"])
    seen = {e["videoId"] for e in episodes}

    def podcast_episodes(pid: str) -> list[dict]:
        try:
            return get_podcast_details(pid, all_episodes=True)["episodes"]
        except Exception as e:
            logger.info("Podcast %s del canal %s: %s", pid, channel_id, e)
            return []

    # A la vez (uno a uno eran >10 s en canales con muchos podcasts); en el orden del canal
    with ThreadPoolExecutor(max_workers=4) as pool:
        lists = list(pool.map(with_current_user(podcast_episodes), (data.get("podcasts") or [])[:10]))
    for extra in lists:
        for e in extra:
            if e.get("videoId") and e["videoId"] not in seen:
                seen.add(e["videoId"])
                episodes.append({**e, "artist": data["title"]})
    return episodes


def _partial_episodes(show_id: str, need: int) -> tuple[list[dict], bool]:
    """Episodios hasta `need` sin bajar la lista completa, y si con ellos están todos.

    Podcast: los `need` primeros. Canal: la pestaña «Episodios» (~180, guardada como la lista
    completa); los de sus podcasts solo vienen con la lista completa.
    """
    data = None
    if show_id.startswith("UC"):
        try:
            data = _channel_tab(show_id)
        except Exception as e:
            logger.debug("No es un canal (%s), probando como podcast", e)
    if data is None:
        data = _podcast_details(show_id, False, upto=need)
    episodes = data["episodes"]
    if data["type"] == "channel":
        return episodes, not data.get("podcasts")
    return episodes, len(episodes) < need


def get_show_episodes_page(show_id: str, continuation: str | None) -> dict:
    """Siguiente página de episodios de un podcast o canal (`continuation` = "p:<posición>").

    La lista completa puede tardar mucho (miles de episodios, o los de todos los podcasts de un
    canal): mientras se prepara en segundo plano, las páginas salen de lo que se baja enseguida.
    """
    try:
        offset = max(0, int((continuation or "").removeprefix("p:")))
    except ValueError:
        offset = 0
    full = _full_fresh(show_id)
    if full is None:
        _warm_full(show_id)
        try:
            episodes, complete = _partial_episodes(show_id, offset + EPISODES_PAGE)
        except Exception as e:
            logger.info("Página de episodios de %s: %s", show_id, e)
            episodes, complete = [], False
        if offset < len(episodes) or complete:
            page = episodes[offset:offset + EPISODES_PAGE]
            nxt = offset + len(page)
            more = nxt < len(episodes) or not complete
            return {"episodes": page, "continuation": f"p:{nxt}" if more else None, "hasMore": more,
                    "total": len(episodes) if complete else None}
        full = get_podcast_details(show_id, all_episodes=True)
    full = full["episodes"]
    page = full[offset:offset + EPISODES_PAGE]
    nxt = offset + len(page)
    more = nxt < len(full)
    return {"episodes": page, "continuation": f"p:{nxt}" if more else None, "hasMore": more, "total": len(full)}


def get_library_podcasts_list(limit: int = 100) -> list[dict]:
    podcasts = _get_ytmusic(require_auth=True).get_library_podcasts(limit=limit)

    def has_valid_id(p: dict) -> bool:
        channel = p.get("channel")
        return isinstance(channel, dict) and channel.get("id") is not None

    return [_format_library_podcast(p) for p in podcasts if has_valid_id(p)]


def get_library_channels_list(limit: int = 100) -> list[dict]:
    channels = _get_ytmusic(require_auth=True).get_library_channels(limit=limit)
    return [_format_library_channel(c) for c in channels]


def get_channel_info(channel_id: str) -> dict:
    try:
        channel = _get_ytmusic().get_channel(channel_id)
    except Exception:
        # Los canales de artista tienen otra página: la app abre la de artista
        artist = _get_ytmusic().get_artist(channel_id)
        return {
            "channelId": channel_id,
            "title": artist.get("name", "Unknown Artist"),
            "description": artist.get("description") or "",
            "thumbnail": _thumb(artist),
            "episodeCount": 0,
            "isArtist": True,
        }
    return {
        "channelId": channel_id,
        "title": channel.get("title", "Unknown Channel"),
        "description": channel.get("description", ""),
        "thumbnail": _thumb(channel),
        "episodeCount": channel.get("episodeCount", 0),
    }


def get_channel_episodes_paginated(channel_id: str, continuation: str | None = None) -> dict:
    """Episodios de un canal por páginas: la portada y luego de 100 en 100 hasta el final."""
    if continuation:
        if not continuation.startswith("p:"):
            continuation = "p:0"  # token antiguo de ytmusicapi: empezar la lista completa
        return get_show_episodes_page(channel_id, continuation)
    data = get_podcast_details(channel_id)
    return {"episodes": data["episodes"], "continuation": data["continuation"], "hasMore": data["hasMore"]}


# ============ Formateadores ============


def _format_library_podcast(podcast: dict) -> dict:
    channel = podcast.get("channel") or {}
    browse_id = podcast.get("browseId") or ""
    return {
        # La página del podcast (antes se abría la del canal: varios podcasts del mismo canal
        # llevaban al mismo sitio)
        "podcastId": browse_id if browse_id.startswith("MPSP") else channel.get("id"),
        "title": podcast.get("title", "Unknown Podcast"),
        "author": channel.get("name", "Unknown"),
        "authorId": channel.get("id"),
        "thumbnail": _thumb(podcast),
        "type": "podcast",
    }


def _format_library_channel(channel: dict) -> dict:
    return {
        "channelId": channel.get("browseId"),
        "title": channel.get("artist") or channel.get("title") or channel.get("name") or "Unknown Channel",
        "thumbnail": _thumb(channel),
        "type": "channel",
    }


def _format_channel_episode(episode: dict, channel_name: str) -> dict:
    return {
        "videoId": episode.get("videoId"),
        "title": episode.get("title", "Unknown Episode"),
        "artist": channel_name,
        "thumbnail": _thumb(episode),
        "duration": episode.get("duration"),
        "durationSeconds": episode.get("duration_seconds") or 0,
        "date": episode.get("date"),
        "description": episode.get("description") or "",
        "type": "episode",
    }


def _format_playlist(playlist: dict) -> dict:
    # `owned` falso: playlist de otro guardada en la biblioteca (no se puede editar ni añadirle canciones)
    owned = playlist.get("owned", True) is not False
    data = {
        "playlistId": playlist.get("playlistId"),
        "title": playlist.get("title", "Unknown Playlist"),
        "thumbnail": _thumb(playlist),
        "trackCount": playlist.get("count", 0),
        "owned": owned,
    }
    # El subtítulo de las ajenas es «Autor • N canciones»
    parts = [p.strip() for p in str(playlist.get("description") or "").split("•")]
    if not owned and len(parts) > 1 and parts[0]:
        data["author"] = parts[0]
    return data


def _format_podcast(podcast: dict) -> dict:
    author = podcast.get("author", {})
    author_name = author.get("name", "Unknown") if isinstance(author, dict) else str(author or "Unknown")
    return {
        "podcastId": podcast.get("browseId"),
        "title": podcast.get("title", "Unknown Podcast"),
        "author": author_name,
        "thumbnail": _thumb(podcast),
        "type": "podcast",
    }


def _format_episode(episode: dict) -> dict:
    podcast = episode.get("podcast", {})
    podcast_name = podcast.get("name", "Unknown Podcast") if isinstance(podcast, dict) else "Unknown Podcast"
    return {
        "videoId": episode.get("videoId"),
        "podcastId": podcast.get("id") if isinstance(podcast, dict) else None,
        "title": episode.get("title", "Unknown Episode"),
        "artist": podcast_name,
        "thumbnail": _thumb(episode),
        "duration": episode.get("duration"),
        "durationSeconds": episode.get("duration_seconds") or 0,
        "type": "episode",
    }


def _format_podcast_episode(episode: dict, podcast_name: str) -> dict:
    return {
        "videoId": episode.get("videoId"),
        "title": episode.get("title", "Unknown Episode"),
        "artist": podcast_name,
        "thumbnail": _thumb(episode),
        "duration": episode.get("duration"),
        "durationSeconds": episode.get("duration_seconds") or 0,
        "date": episode.get("date"),
        "description": episode.get("description", ""),
        "type": "episode",
    }


# ============ v1.2: volumen, explorar, búsqueda unificada, historial, edición ============

_loudness_lock = __import__("threading").Lock()


def get_loudness(video_id: str) -> dict:
    """loudnessDb de YouTube (positivo = más fuerte que la referencia). Cacheado en SQLite."""
    import db

    row = db.query_one("SELECT loudness_db, lkfs FROM track_meta WHERE video_id=?", (video_id,))
    if row:
        return {"loudnessDb": row["loudness_db"], "lkfs": row["lkfs"]}
    song = _get_ytmusic().get_song(video_id)
    loudness = lkfs = None
    for fmt in (song.get("streamingData") or {}).get("adaptiveFormats") or []:
        if fmt.get("loudnessDb") is not None:
            loudness = float(fmt["loudnessDb"])
            if fmt.get("trackAbsoluteLoudnessLkfs") is not None:
                lkfs = float(fmt["trackAbsoluteLoudnessLkfs"])
            if str(fmt.get("mimeType", "")).startswith("audio/"):
                break
    with _loudness_lock:
        db.execute(
            "INSERT OR REPLACE INTO track_meta(video_id, loudness_db, lkfs, updated_at) VALUES(?,?,?,?)",
            (video_id, loudness, lkfs, db.now_iso()),
        )
    return {"loudnessDb": loudness, "lkfs": lkfs}


def stored_loudness(video_ids: list[str]) -> dict[str, float | None]:
    import db

    if not video_ids:
        return {}
    marks = ",".join("?" * len(video_ids))
    rows = db.query(f"SELECT video_id, loudness_db FROM track_meta WHERE video_id IN ({marks})", tuple(video_ids))
    return {r["video_id"]: r["loudness_db"] for r in rows}


def _format_release(item: dict) -> dict:
    artists = _artists(item)
    return {
        "albumId": item.get("browseId"),
        "title": item.get("title"),
        "artist": ", ".join(a["name"] for a in artists) if artists else (item.get("artist") or None),
        "artistId": next((a["id"] for a in artists if a.get("id")), None),
        "thumbnail": _thumb(item),
        "type": item.get("type") or "Album",
        "year": item.get("year"),
    }


def _format_artist_item(item: dict) -> dict:
    artists = _artists(item)
    return {
        "artistId": item.get("browseId") or next((a["id"] for a in artists if a.get("id")), None),
        "name": item.get("artist") or item.get("title") or (artists[0]["name"] if artists else "Unknown"),
        "thumbnail": _thumb(item),
        "subscribers": item.get("subscribers"),
    }


def _format_profile(item: dict) -> dict | None:
    """Canal de YouTube de la búsqueda («profiles»): título y su @handle."""
    channel_id = item.get("browseId")
    if not channel_id:
        return None
    name = item.get("name") or ""
    return {
        "channelId": channel_id,
        "title": item.get("title") or name or "Unknown Channel",
        "handle": name if name.startswith("@") else None,
        "thumbnail": _thumb(item),
        "type": "channel",
    }


def _find_key(obj, key: str):
    """Primer valor de `key` en una respuesta anidada de YouTube."""
    stack = [obj]
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            if key in cur:
                return cur[key]
            stack.extend(reversed(list(cur.values())))
        elif isinstance(cur, list):
            stack.extend(reversed(cur))
    return None


def _runs_text(value) -> str | None:
    if isinstance(value, dict):
        if value.get("simpleText"):
            return value["simpleText"]
        runs = value.get("runs") or []
        return "".join(r.get("text", "") for r in runs) or None
    return None


def get_channel_subscription(channel_id: str) -> dict:
    """Si la cuenta está suscrita al canal (artista o canal de YouTube) y sus suscriptores.

    Se lee el botón «Suscribirse» de la cabecera de la página del canal: está igual en las
    de artista y en las de canales normales. Sin sesión, `subscribed` es None.
    """
    auth = get_authenticated_ytmusic()
    yt = auth or _ytmusic_public
    response = yt._send_request("browse", {"browseId": channel_id})
    button = _find_key(response.get("header") or response, "subscribeButtonRenderer") or {}
    subscribers = _runs_text(button.get("longSubscriberCountText")) or _runs_text(button.get("subscriberCountText"))
    return {
        "channelId": channel_id,
        "subscribed": bool(button.get("subscribed")) if auth is not None and button else None,
        "subscribers": _count(subscribers),
        "canSubscribe": bool(button) and button.get("enabled", True) is not False,
    }


def set_channel_subscription(channel_id: str, subscribed: bool) -> dict:
    yt = _get_ytmusic(require_auth=True)
    if subscribed:
        yt.subscribe_artists([channel_id])
    else:
        yt.unsubscribe_artists([channel_id])
    return {"channelId": channel_id, "subscribed": subscribed}


def _podcast_playlist_id(podcast_id: str) -> str | None:
    """Lista de YouTube del podcast (MPSPPL… → PL…), la que se guarda en la biblioteca."""
    if podcast_id.startswith("MPSP"):
        return podcast_id[4:]
    return None


def get_podcast_saved(podcast_id: str) -> dict:
    """¿Está el podcast en la biblioteca? (None sin sesión de YouTube Music)."""
    auth = get_authenticated_ytmusic()
    if auth is None or not _podcast_playlist_id(podcast_id):
        return {"podcastId": podcast_id, "saved": None}
    saved = auth.get_podcast(podcast_id, limit=1).get("saved")
    return {"podcastId": podcast_id, "saved": bool(saved) if saved is not None else None}


def set_podcast_saved(podcast_id: str, saved: bool) -> dict:
    playlist_id = _podcast_playlist_id(podcast_id)
    if not playlist_id:
        raise ValueError("No es un podcast")
    _get_ytmusic(require_auth=True).rate_playlist(playlist_id, "LIKE" if saved else "INDIFFERENT")
    return {"podcastId": podcast_id, "saved": saved}


_related_cache: dict[str, tuple[float, dict]] = {}
_RELATED_TTL = 3600


def get_show_related(show_id: str, video_id: str | None = None) -> dict:
    """Podcasts y episodios relacionados con un podcast o canal.

    YouTube Music los da en la pestaña «Relacionado» de un episodio (como la de las canciones):
    «Podcasts sugeridos» y «También te puede gustar». Se usa un episodio del programa.
    """
    import time

    cached = _related_cache.get(show_id)
    if cached and time.time() - cached[0] < _RELATED_TTL:
        return cached[1]
    empty: dict = {"podcasts": [], "episodes": []}
    yt = _get_ytmusic()
    if not video_id:
        episodes = get_podcast_details(show_id)["episodes"]
        video_id = next((e["videoId"] for e in episodes if e.get("videoId")), None)
        if not video_id:
            return empty
    body = {"videoId": video_id, "isAudioOnly": True}
    playlist_id = _podcast_playlist_id(show_id)
    if playlist_id:
        body["playlistId"] = playlist_id
    response = yt._send_request("next", body)
    browse_id = None
    for tab in _find_key(response, "tabs") or []:
        endpoint = ((tab.get("tabRenderer") or {}).get("endpoint") or {}).get("browseEndpoint") or {}
        if str(endpoint.get("browseId", "")).startswith("MPPR"):
            browse_id = endpoint["browseId"]
    if not browse_id:
        return empty
    podcasts: list[dict] = []
    episodes: list[dict] = []
    seen: set[str] = {show_id, video_id}
    for section in yt.get_song_related(browse_id):
        contents = section.get("contents")
        if not isinstance(contents, list):
            continue
        for item in contents:
            # Las secciones se reconocen por su contenido: los títulos dependen del idioma
            if item.get("podcastId") and item.get("browseId"):
                if item["browseId"] in seen:
                    continue
                seen.add(item["browseId"])
                channel = item.get("channel") or {}
                podcasts.append({
                    "podcastId": item["browseId"],
                    "title": item.get("title", "Unknown Podcast"),
                    "author": channel.get("name"),
                    "authorId": channel.get("id"),
                    "thumbnail": _thumb(item),
                    "type": "podcast",
                })
            elif item.get("videoId") and item["videoId"] not in seen:
                seen.add(item["videoId"])
                # La duración viene como «1 hr 53 min»: sin ella, la app pide la exacta
                episodes.append({**_format_podcast_episode(item, ""), "duration": None})
    result = {"podcasts": podcasts, "episodes": episodes}
    _related_cache[show_id] = (time.time(), result)
    if len(_related_cache) > 200:
        _related_cache.pop(next(iter(_related_cache)))
    return result


def _format_playlist_item(item: dict) -> dict:
    pid = item.get("playlistId") or item.get("browseId") or ""
    if pid.startswith("VL"):
        pid = pid[2:]
    return {
        "playlistId": pid,
        "title": item.get("title"),
        "thumbnail": _thumb(item),
        "author": item.get("author") if isinstance(item.get("author"), str) else None,
        "description": item.get("description"),
        "itemCount": item.get("itemCount"),
    }


def get_explore() -> dict:
    yt = _get_ytmusic()
    explore = yt.get_explore()
    moods = yt.get_mood_categories()
    trending = explore.get("trending") or {}
    return {
        "newReleases": [_format_release(r) for r in explore.get("new_releases") or [] if r.get("browseId")],
        "trending": [_format_song(s) for s in trending.get("items") or [] if s.get("videoId")],
        "trendingPlaylistId": trending.get("playlist"),
        "moods": [{"title": m["title"], "params": m["params"]} for m in moods.get("Moods & moments", [])],
        "genres": [{"title": m["title"], "params": m["params"]} for m in moods.get("Genres", [])],
        "newVideos": [_format_song(s) for s in explore.get("new_videos") or [] if s.get("videoId")],
    }


def _mood_item(item: dict) -> tuple[str, dict] | None:
    """Clasifica y formatea un elemento de una página de estado de ánimo o género."""
    if item.get("videoId"):
        return "songs", _format_song(item)
    if item.get("playlistId"):
        return "playlists", _format_playlist_item(item)
    browse_id = str(item.get("browseId") or "")
    if browse_id.startswith("MPRE") or "year" in item:
        return "albums", _format_release(item)
    if browse_id.startswith("UC") or "subscribers" in item:
        return "artists", _format_artist_item(item)
    return None


def get_mood_page(params: str) -> dict:
    """Secciones de un estado de ánimo o género.

    Los géneros no traen solo playlists (también canciones, vídeos, álbumes y artistas) y
    `get_mood_playlists()` de ytmusicapi falla con ellos, así que se lee cada elemento por
    separado: uno que no se entienda no tumba la página.
    """
    from ytmusicapi.navigation import SECTION_LIST, SINGLE_COLUMN_TAB, nav
    from ytmusicapi.parsers.browsing import parse_mixed_content

    response = _get_ytmusic()._send_request(
        "browse", {"browseId": "FEmusic_moods_and_genres_category", "params": params}
    )
    sections = []
    for row in nav(response, SINGLE_COLUMN_TAB + SECTION_LIST, True) or []:
        if not isinstance(row, dict) or not row:
            continue
        key, shelf = next(iter(row.items()))
        if not isinstance(shelf, dict):
            continue
        contents = shelf.get("contents") or shelf.get("items") or []
        header = {k: v for k, v in shelf.items() if k not in ("contents", "items")}
        title = None
        groups: dict[str, list[dict]] = {}
        seen: set[str] = set()
        for raw in contents:
            try:
                parsed = parse_mixed_content([{key: {**header, "contents": [raw]}}])
            except Exception:
                continue
            if not parsed:
                continue
            title = title or parsed[0].get("title")
            for item in parsed[0].get("contents") or []:
                found = _mood_item(item) if isinstance(item, dict) else None
                if not found:
                    continue
                kind, data = found
                ident = data.get("videoId") or data.get("playlistId") or data.get("albumId") or data.get("artistId")
                if not ident or ident in seen:
                    continue
                seen.add(ident)
                groups.setdefault(kind, []).append(data)
        if not title and key == "gridRenderer":
            title = nav(shelf, ["header", "gridHeaderRenderer", "title", "runs", 0, "text"], True)
        for kind, items in groups.items():
            sections.append({"title": title or "", "kind": kind, "items": items})
    return {"sections": sections}


_COUNTRY_NAMES = {
    "ZZ": "Global", "ES": "España", "AR": "Argentina", "MX": "México", "US": "Estados Unidos", "GB": "Reino Unido",
    "FR": "Francia", "DE": "Alemania", "IT": "Italia", "PT": "Portugal", "BR": "Brasil", "CO": "Colombia",
    "CL": "Chile", "PE": "Perú", "VE": "Venezuela", "UY": "Uruguay", "EC": "Ecuador", "CA": "Canadá",
    "AU": "Australia", "JP": "Japón", "KR": "Corea del Sur", "NL": "Países Bajos", "BE": "Bélgica",
}


def get_charts(country: str = "ZZ") -> dict:
    yt = _get_ytmusic()
    charts = yt.get_charts(country.upper())
    options = (charts.get("countries") or {}).get("options") or []
    playlists = [_format_playlist_item(p) for p in charts.get("videos") or []]
    songs: list[dict] = []
    if playlists and playlists[0]["playlistId"]:
        try:
            songs = get_playlist(playlists[0]["playlistId"], limit=100)["tracks"]
        except Exception as e:
            logger.info("No se pudieron cargar las canciones del chart: %s", e)
    artists = []
    for i, a in enumerate(charts.get("artists") or []):
        item = _format_artist_item(a)
        item["rank"] = int(a.get("rank") or i + 1)
        item["trend"] = a.get("trend")
        artists.append(item)
    return {
        "country": country.upper(),
        "countries": [{"code": c, "name": _COUNTRY_NAMES.get(c, c)} for c in options],
        "songs": songs,
        "videos": [],
        "playlists": playlists,
        "artists": artists,
    }


def get_search_suggestions(query: str) -> list[str]:
    result = _get_ytmusic().get_search_suggestions(query)
    return [s if isinstance(s, str) else s.get("text", "") for s in result][:10]


def _format_any(item: dict) -> dict | None:
    t = item.get("resultType")
    if t in ("song", "video"):
        if not item.get("videoId"):
            return None
        data = _format_song(item)
        data["type"] = t
        return data
    if t == "album":
        return _format_release(item)
    if t == "artist":
        return _format_artist_item(item)
    if t == "playlist":
        return _format_playlist_item(item)
    if t == "podcast":
        return _format_podcast(item)
    if t == "episode":
        return _format_episode(item)
    if t == "profile":
        return _format_profile(item)
    return None


def search_all(query: str) -> dict:
    from concurrent.futures import ThreadPoolExecutor

    yt = _get_ytmusic()
    # La búsqueda general no trae canales de YouTube: se piden aparte, a la vez
    with ThreadPoolExecutor(max_workers=2) as pool:
        profiles_job = pool.submit(yt.search, query, filter="profiles", limit=6)
        results = yt.search(query, limit=20)
        try:
            profiles = profiles_job.result()
        except Exception as e:
            logger.info("Sin canales en la búsqueda: %s", e)
            profiles = []
    out: dict = {k: [] for k in ("songs", "videos", "albums", "artists", "playlists", "podcasts", "episodes", "channels")}
    out["top"] = None
    keys = {"song": "songs", "video": "videos", "album": "albums", "artist": "artists",
            "playlist": "playlists", "podcast": "podcasts", "episode": "episodes", "profile": "channels"}
    top_artist: dict | None = None
    for item in results:
        if item.get("resultType") in ("song", "video") and not item.get("artists") and top_artist:
            # Las canciones de la tarjeta del resultado destacado llegan sin artista
            item = {**item, "artists": [top_artist]}
        formatted = _format_any(item)
        if formatted is None:
            continue
        if item.get("category") == "Top result" and out["top"] is None:
            out["top"] = {"resultType": item.get("resultType"), **formatted}
            if item.get("resultType") == "artist" and formatted.get("name"):
                top_artist = {"name": formatted["name"], "id": formatted.get("artistId")}
            continue
        key = keys.get(item.get("resultType"))
        if key:
            out[key].append(formatted)
    seen = {c["channelId"] for c in out["channels"]}
    for p in profiles:
        formatted = _format_profile(p)
        if formatted and formatted["channelId"] not in seen:
            seen.add(formatted["channelId"])
            out["channels"].append(formatted)
    return out


# Búsqueda por categoría con paginación. ytmusicapi no expone el token de continuación de la
# búsqueda, así que se pide con un `limit` creciente (20 → 60 → 140 → 300 → 500) y se guarda la
# lista más larga 15 min: las páginas siguientes salen de memoria hasta agotarla.
SEARCH_CATEGORIES = {
    "songs": "songs", "videos": "videos", "albums": "albums", "artists": "artists",
    "playlists": "playlists", "podcasts": "podcasts", "episodes": "episodes", "channels": "profiles",
}
SEARCH_PAGE = 20
SEARCH_MAX = 500
_SEARCH_STEPS = (20, 60, 140, 300, SEARCH_MAX)
_search_cache: dict[tuple, tuple[float, list[dict], bool, int]] = {}
_search_lock = __import__("threading").Lock()


def _item_key(item: dict) -> str | None:
    for k in ("videoId", "playlistId", "albumId", "artistId", "podcastId", "channelId", "browseId"):
        if item.get(k):
            return f"{k}:{item[k]}"
    return None


def search_category(query: str, category: str, offset: int = 0, page: int = SEARCH_PAGE) -> dict:
    """Página `offset..offset+page` de una búsqueda filtrada por categoría."""
    import time

    from services.users import current_user

    if category not in SEARCH_CATEGORIES:
        raise ValueError("Categoría no válida")
    offset = max(0, min(offset, SEARCH_MAX))
    key = (current_user().id, category, query.strip().lower())
    need = min(offset + page, SEARCH_MAX)
    now = time.monotonic()
    with _search_lock:
        hit = _search_cache.get(key)
    if hit and now - hit[0] < _FULL_TTL:
        _, items, exhausted, fetched = hit
    else:
        items, exhausted, fetched = [], False, 0
    if len(items) < need and not exhausted:
        # Siempre más de lo ya pedido (los duplicados pueden dejar la lista algo más corta)
        limit = next((s for s in _SEARCH_STEPS if s >= need and s > fetched), SEARCH_MAX)
        raw = _get_ytmusic().search(query, filter=SEARCH_CATEGORIES[category], limit=limit)
        exhausted = len(raw) < limit or limit >= SEARCH_MAX
        items, seen = [], set()
        for r in raw:
            formatted = _format_any(r)
            k = _item_key(formatted or {})
            if formatted is None or k is None or k in seen:
                continue
            seen.add(k)
            items.append(formatted)
        with _search_lock:
            _search_cache[key] = (now, items, exhausted, limit)
            if len(_search_cache) > 200:
                for k, _ in sorted(_search_cache.items(), key=lambda kv: kv[1][0])[:50]:
                    _search_cache.pop(k, None)
    chunk = items[offset:offset + page]
    # Si YouTube devolvió todo lo pedido puede haber más (la siguiente petición pedirá más)
    has_more = len(items) > offset + page or not exhausted
    return {
        "results": chunk,
        "category": category,
        "query": query,
        "offset": offset,
        "nextOffset": offset + len(chunk) if has_more and chunk else None,
        "hasMore": bool(has_more and chunk),
    }


def get_history() -> list[dict]:
    tracks = []
    for t in _get_ytmusic(require_auth=True).get_history():
        if not t.get("videoId"):
            continue
        song = _format_song(t)
        song["playedAt"] = t.get("played")
        tracks.append(song)
    return tracks


def create_playlist_with_items(title: str, description: str, privacy: str, video_ids: list[str]) -> dict:
    result = _get_ytmusic(require_auth=True).create_playlist(
        title, description, privacy_status=privacy, video_ids=video_ids or None
    )
    if not isinstance(result, str):
        raise RuntimeError("YouTube Music no devolvió un playlistId")
    invalidate_library_playlists()
    return {"playlistId": result, "title": title, "description": description, "privacy": privacy}


def edit_playlist(playlist_id: str, title: str | None = None, description: str | None = None,
                  privacy: str | None = None) -> dict:
    result = _get_ytmusic(require_auth=True).edit_playlist(
        playlist_id, title=title, description=description, privacyStatus=privacy
    )
    invalidate_library_playlists()
    status = result.get("status") if isinstance(result, dict) else result
    return {"success": status == "STATUS_SUCCEEDED"}


def move_playlist_item(playlist_id: str, set_video_id: str, before_set_video_id: str | None = None) -> dict:
    move = (set_video_id, before_set_video_id) if before_set_video_id else set_video_id
    result = _get_ytmusic(require_auth=True).edit_playlist(playlist_id, moveItem=move)
    status = result.get("status") if isinstance(result, dict) else result
    return {"success": status == "STATUS_SUCCEEDED"}
