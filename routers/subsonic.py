"""API compatible con Subsonic / OpenSubsonic sobre la biblioteca descargada (data/).

Permite usar apps como Symfonium, Feishin, DSub, Substreamer o Amperfy.
Cada carpeta de data/ se expone como playlist y como directorio; artistas y
álbumes salen de las etiquetas ID3.

Si el usuario tiene YouTube Music conectado, sus playlists (y "Me gusta") también
aparecen como playlists y directorios, con las canciones en streaming desde YouTube:
ids `ytpl-<playlistId>` para las listas y `yt-<videoId>` para las canciones.

Sus podcasts y canales suscritos salen en la API de podcasts de Subsonic (getPodcasts,
getNewestPodcasts…) y en la carpeta «Podcasts y canales» (`ytpods`), con ids `ytpod-<id>`;
los episodios son canciones `yt-<videoId>` que se pueden escuchar y descargar desde la app.
"""

import contextvars
import hashlib
import hmac
import logging
import random
import re
import secrets
import threading
import time
from collections import OrderedDict, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from xml.sax.saxutils import quoteattr

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, JSONResponse, Response

import config
import db
from config import content_type_for
from services import local_library
from services.local_library import LocalTrack
from services.users import DEFAULT_USER, User, auth_mode, current_user, get_user_by_name, set_current_user
from version import __version__

logger = logging.getLogger(__name__)

API_VERSION = "1.16.1"
PASSWORD_KEY = "subsonic_password"
UNKNOWN_ARTIST = "Artista desconocido"

router = APIRouter(tags=["subsonic"])
info_router = APIRouter(prefix="/api/subsonic", tags=["subsonic"])


# ---------- contraseñas Subsonic ----------


def get_password(user: User, create: bool = True) -> str | None:
    if user.id in ("admin", "default") and config.SUBSONIC_PASSWORD:
        return config.SUBSONIC_PASSWORD
    pwd = db.get_setting(PASSWORD_KEY, None, scope=user.id)
    if pwd is None and create:
        pwd = secrets.token_urlsafe(12)
        db.set_setting(PASSWORD_KEY, pwd, scope=user.id)
    return pwd


def regenerate_password(user: User) -> str:
    pwd = secrets.token_urlsafe(12)
    db.set_setting(PASSWORD_KEY, pwd, scope=user.id)
    return pwd


@info_router.get("/info")
def subsonic_info(request: Request):
    user = current_user()
    return {
        "enabled": True,
        "url_path": "/rest",
        "server_url_hint": str(request.base_url).rstrip("/"),
        "username": user.name,
        "password": get_password(user),
        "uses_token_as_password": False,
        "fixed_password": user.id in ("admin", "default") and bool(config.SUBSONIC_PASSWORD),
    }


@info_router.post("/password")
def subsonic_regenerate():
    user = current_user()
    if user.id in ("admin", "default") and config.SUBSONIC_PASSWORD:
        return JSONResponse(status_code=400, content={"detail": "La contraseña está fijada con SUBSONIC_PASSWORD"})
    return {"password": regenerate_password(user)}


# ---------- respuestas ----------


class SubsonicError(Exception):
    def __init__(self, code: int, message: str):
        self.code = code
        self.message = message


def _xml(name: str, value) -> str:
    if isinstance(value, list):
        return "".join(_xml(name, v) for v in value)
    if not isinstance(value, dict):
        return f"<{name}>{_escape(value)}</{name}>"
    attrs = []
    children = []
    for k, v in value.items():
        if v is None:
            continue
        if isinstance(v, (dict, list)):
            children.append(_xml(k, v))
        else:
            if isinstance(v, bool):
                v = "true" if v else "false"
            attrs.append(f" {k}={quoteattr(str(v))}")
    inner = "".join(children)
    return f"<{name}{''.join(attrs)}>{inner}</{name}>" if inner else f"<{name}{''.join(attrs)}/>"


def _escape(value) -> str:
    return str(value).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _compact(value):
    """Quita los campos None: en Subsonic los opcionales se omiten (algunas apps fallan con null)."""
    if isinstance(value, dict):
        return {k: _compact(v) for k, v in value.items() if v is not None}
    if isinstance(value, list):
        return [_compact(v) for v in value]
    return value


def _respond(params: dict, payload: dict | None = None, status: str = "ok") -> Response:
    body = {
        "status": status,
        "version": API_VERSION,
        "type": "yt-music-player",
        "serverVersion": __version__,
        "openSubsonic": True,
        **(payload or {}),
    }
    if params.get("f") in ("json", "jsonp"):
        return JSONResponse({"subsonic-response": _compact(body)})
    xml = _xml("subsonic-response", {"xmlns": "http://subsonic.org/restapi", **body})
    return Response('<?xml version="1.0" encoding="UTF-8"?>' + xml, media_type="application/xml")


def _error(params: dict, code: int, message: str) -> Response:
    return _respond(params, {"error": {"code": code, "message": message}}, status="failed")


# ---------- autenticación ----------


def _authenticate(params: dict) -> User:
    if auth_mode() == "open":
        return DEFAULT_USER
    api_key = params.get("apiKey")
    if api_key:
        from services.users import resolve_token

        user = resolve_token(api_key)
        if user is None:
            raise SubsonicError(44, "API key inválida")
        return user
    username = params.get("u")
    if not username:
        raise SubsonicError(10, "Falta el parámetro u")
    found = get_user_by_name(username)
    if not found:
        raise SubsonicError(40, "Usuario o contraseña incorrectos")
    user, _ = found
    expected = get_password(user, create=False)
    if not expected:
        raise SubsonicError(40, "Usuario o contraseña incorrectos")
    if params.get("t") and params.get("s"):
        digest = hashlib.md5((expected + params["s"]).encode()).hexdigest()
        ok = hmac.compare_digest(digest, params["t"].lower())
    elif params.get("p"):
        given = params["p"]
        if given.startswith("enc:"):
            try:
                given = bytes.fromhex(given[4:]).decode("utf-8")
            except ValueError:
                given = ""
        ok = hmac.compare_digest(given.encode(), expected.encode())
    else:
        raise SubsonicError(10, "Faltan credenciales")
    if not ok:
        raise SubsonicError(40, "Usuario o contraseña incorrectos")
    return user


# ---------- modelo ----------


def _hid(prefix: str, value: str) -> str:
    return f"{prefix}-{hashlib.sha1(value.lower().encode()).hexdigest()[:16]}"


def _artist_name(t: LocalTrack) -> str:
    return (t.album_artist or (t.artist or "").split(",")[0].strip() or UNKNOWN_ARTIST)


def _album_name(t: LocalTrack) -> str:
    return t.album or t.playlist


def _album_id(t: LocalTrack) -> str:
    return _hid("al", f"{_artist_name(t)}\x00{_album_name(t)}")


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _song(t: LocalTrack) -> dict:
    return {
        "id": t.id,
        "parent": _hid("pl", t.playlist),
        "isDir": False,
        "title": t.display_title,
        "album": _album_name(t),
        "artist": t.artist or UNKNOWN_ARTIST,
        "track": t.track_no,
        "year": t.year,
        "genre": t.genre,
        "coverArt": t.id if t.has_cover else None,
        "size": t.size,
        "contentType": content_type_for(t.suffix),
        "suffix": t.suffix.lstrip("."),
        "duration": int(t.duration or 0),
        "bitRate": t.bitrate,
        "path": t.rel_path,
        "albumId": _album_id(t),
        "artistId": _hid("ar", _artist_name(t)),
        "type": "music",
        "mediaType": "song",
        "created": _iso(t.mtime),
    }


class Library:
    def __init__(self):
        self.tracks = local_library.all_tracks()
        self.by_id = {t.id: t for t in self.tracks}
        self.albums: dict[str, list[LocalTrack]] = defaultdict(list)
        self.artists: dict[str, list[LocalTrack]] = defaultdict(list)
        self.playlists: dict[str, list[LocalTrack]] = defaultdict(list)
        for t in self.tracks:
            self.albums[_album_id(t)].append(t)
            self.artists[_hid("ar", _artist_name(t))].append(t)
            self.playlists[_hid("pl", t.playlist)].append(t)
        for group in (self.albums, self.artists, self.playlists):
            for items in group.values():
                items.sort(key=lambda t: (t.track_no or 9999, t.filename.lower()))

    def album(self, album_id: str, with_songs: bool = False) -> dict:
        items = self.albums[album_id]
        first = items[0]
        cover = next((t.id for t in items if t.has_cover), None)
        data = {
            "id": album_id,
            "name": _album_name(first),
            "title": _album_name(first),
            "album": _album_name(first),
            "artist": _artist_name(first),
            "artistId": _hid("ar", _artist_name(first)),
            "isDir": True,
            "coverArt": cover,
            "songCount": len(items),
            "duration": int(sum(t.duration or 0 for t in items)),
            "created": _iso(max(t.mtime for t in items)),
            "year": next((t.year for t in items if t.year), None),
            "genre": next((t.genre for t in items if t.genre), None),
        }
        if with_songs:
            data["song"] = [_song(t) for t in items]
        return data

    def artist(self, artist_id: str, with_albums: bool = False) -> dict:
        items = self.artists[artist_id]
        album_ids = sorted({_album_id(t) for t in items})
        data = {
            "id": artist_id,
            "name": _artist_name(items[0]),
            "albumCount": len(album_ids),
            "coverArt": next((t.id for t in items if t.has_cover), None),
        }
        if with_albums:
            data["album"] = [self.album(a) for a in album_ids]
        return data

    def playlist(self, playlist_id: str, owner: str, with_entries: bool = False) -> dict:
        items = self.playlists[playlist_id]
        data = {
            "id": playlist_id,
            "name": items[0].playlist,
            "songCount": len(items),
            "duration": int(sum(t.duration or 0 for t in items)),
            "owner": owner,
            "public": True,
            "created": _iso(min(t.mtime for t in items)),
            "changed": _iso(max(t.mtime for t in items)),
            "coverArt": next((t.id for t in items if t.has_cover), None),
        }
        if with_entries:
            data["entry"] = [_song(t) for t in items]
        return data


def _int(params: dict, key: str, default: int, maximum: int = 500) -> int:
    try:
        return max(0, min(maximum, int(params.get(key, default))))
    except ValueError:
        return default


def _require(params: dict, key: str) -> str:
    value = params.get(key)
    if not value:
        raise SubsonicError(10, f"Falta el parámetro {key}")
    return value


def _indexes(lib: Library) -> list[dict]:
    groups: dict[str, list[dict]] = defaultdict(list)
    for artist_id in lib.artists:
        artist = lib.artist(artist_id)
        letter = artist["name"][:1].upper()
        groups[letter if letter.isalpha() else "#"].append(artist)
    return [
        {"name": k, "artist": sorted(v, key=lambda a: a["name"].lower())}
        for k, v in sorted(groups.items())
    ]


# ---------- playlists de YouTube Music ----------

YT_PREFIX = "yt-"
YT_PL_PREFIX = "ytpl-"
LIKED_ID = "LM"
LIKED_TITLE = "Me gusta"
_YT_LIST_TTL = 120
_YT_SONGS_MAX = 5000
_COVER_HOSTS = re.compile(r"^https://([a-z0-9-]+\.)*(ytimg\.com|googleusercontent\.com|ggpht\.com)/", re.I)

_yt_lock = threading.Lock()
_yt_lists: dict[str, tuple[float, list[dict]]] = {}
_yt_songs: "OrderedDict[str, dict]" = OrderedDict()
_yt_thumbs: dict[str, str] = {}
_cover_http = httpx.Client(timeout=15, follow_redirects=True)


def _remember_song(song: dict) -> None:
    with _yt_lock:
        _yt_songs[song["videoId"]] = song
        _yt_songs.move_to_end(song["videoId"])
        while len(_yt_songs) > _YT_SONGS_MAX:
            _yt_songs.popitem(last=False)


_DURATION_UNITS = {"h": 3600, "m": 60, "s": 1}


def _duration_seconds(song: dict) -> int:
    """Segundos de la canción; los episodios a veces solo traen texto ("1 hr 16 min", "45:10")."""
    if song.get("durationSeconds"):
        return int(song["durationSeconds"])
    text = str(song.get("duration") or "").strip().lower()
    if re.fullmatch(r"\d+(:\d{1,2}){1,2}", text):
        total = 0
        for part in text.split(":"):
            total = total * 60 + int(part)
        return total
    return sum(int(num) * _DURATION_UNITS[unit] for num, unit in re.findall(r"(\d+)\s*([hms])[a-z]*", text))


def _yt_song(song: dict, parent: str | None = None) -> dict:
    album = song.get("album") or {}
    return {
        "id": YT_PREFIX + song["videoId"],
        "parent": parent,
        "isDir": False,
        "title": song.get("title") or "",
        "album": album.get("name") if isinstance(album, dict) else None,
        "artist": song.get("artist") or UNKNOWN_ARTIST,
        "coverArt": YT_PREFIX + song["videoId"],
        # yt-dlp prefiere m4a (ver downloader.AUDIO_FORMAT)
        "contentType": "audio/mp4",
        "suffix": "m4a",
        "duration": _duration_seconds(song),
        "type": "music",
        "mediaType": "song",
    }


def _yt_library(user: User) -> list[dict]:
    """Playlists de YouTube Music del usuario ([] si no lo tiene conectado). Caché breve."""
    from services import youtube_music as ytm

    now = time.monotonic()
    with _yt_lock:
        hit = _yt_lists.get(user.id)
        if hit and now - hit[0] < _YT_LIST_TTL:
            return hit[1]
    try:
        lists = ytm.get_library_playlists()
    except ytm.AuthRequiredError:
        lists = None
    except Exception as e:
        logger.info("Subsonic: no se pudieron leer las playlists de YouTube Music: %s", e)
        return hit[1] if hit else []
    result: list[dict] = []
    if lists is not None:
        # "Me gusta" va aparte; get_library_playlists a veces la incluye
        result.append({"playlistId": LIKED_ID, "title": LIKED_TITLE, "thumbnail": None, "trackCount": 0})
        result += [p for p in lists if p.get("playlistId") and p["playlistId"] != LIKED_ID]
    with _yt_lock:
        _yt_lists[user.id] = (now, result)
        for p in result:
            if p.get("thumbnail"):
                _yt_thumbs[p["playlistId"]] = p["thumbnail"]
    return result


def _yt_playlist_meta(p: dict, owner: str, name: str | None = None) -> dict:
    stamp = _iso(time.time())
    return {
        "id": YT_PL_PREFIX + p["playlistId"],
        "name": name or p.get("title") or "YouTube Music",
        "comment": "YouTube Music",
        "songCount": int(p.get("trackCount") or 0),
        "duration": 0,
        "owner": owner,
        "public": False,
        "created": stamp,
        "changed": stamp,
        "coverArt": YT_PL_PREFIX + p["playlistId"],
    }


def _yt_playlists(lib: "Library", user: User) -> list[dict]:
    """Metadatos Subsonic de las playlists de YouTube Music; si una se llama igual que una
    carpeta descargada, se distingue con " · YouTube Music"."""
    local_names = {items[0].playlist.lower() for items in lib.playlists.values()}
    out = []
    for p in _yt_library(user):
        title = p.get("title") or "YouTube Music"
        name = f"{title} · YouTube Music" if title.lower() in local_names else title
        out.append(_yt_playlist_meta(p, user.name, name))
    return out


def _yt_playlist(playlist_id: str) -> tuple[dict, list[dict]]:
    from services import youtube_music as ytm

    try:
        data = ytm.get_playlist(playlist_id)
    except ytm.AuthRequiredError:
        raise SubsonicError(50, "Conecta YouTube Music en la app para ver esta playlist")
    except Exception as e:
        logger.info("Subsonic: playlist %s de YouTube Music: %s", playlist_id, e)
        raise SubsonicError(70, "Playlist no encontrada")
    tracks = [t for t in data.get("tracks") or [] if t.get("videoId")]
    for t in tracks:
        _remember_song(t)
    if data.get("thumbnail"):
        _yt_thumbs[playlist_id] = data["thumbnail"]
    elif tracks and tracks[0].get("thumbnail"):
        _yt_thumbs.setdefault(playlist_id, tracks[0]["thumbnail"])
    return data, tracks


def _yt_playlist_full(playlist_id: str, user: User) -> dict:
    data, tracks = _yt_playlist(playlist_id)
    title = LIKED_TITLE if playlist_id == LIKED_ID else data.get("title")
    meta = _yt_playlist_meta({"playlistId": playlist_id, "title": title, "trackCount": len(tracks)}, user.name)
    meta["duration"] = sum(int(t.get("durationSeconds") or 0) for t in tracks)
    meta["entry"] = [_yt_song(t, meta["id"]) for t in tracks]
    return meta


def _yt_song_by_id(song_id: str) -> dict:
    video_id = song_id[len(YT_PREFIX):]
    with _yt_lock:
        song = _yt_songs.get(video_id)
    if song is None:
        from services import youtube_music as ytm

        info = ytm.get_song_info(video_id)
        if not info:
            raise SubsonicError(70, "Canción no encontrada")
        song = {"videoId": video_id, "title": info["title"], "artist": info["artist"],
                "durationSeconds": info["duration"], "thumbnail": None}
        _remember_song(song)
    return song


def _hires(url: str) -> str:
    # Las miniaturas de YouTube Music vienen a 60-120 px; pedirlas grandes
    return re.sub(r"=w\d+-h\d+", "=w544-h544", url)


# ---------- podcasts y canales de YouTube Music ----------

POD_PREFIX = "ytpod-"
PODS_DIR = "ytpods"
PODS_DIR_NAME = "Podcasts y canales"
_POD_TTL = 15 * 60
_POD_WORKERS = 6

_pod_lists: dict[str, tuple[float, list[dict]]] = {}
_pod_details: dict[str, tuple[float, dict]] = {}
_DATE_FORMATS = ("%b %d, %Y", "%d %b %Y", "%Y-%m-%d", "%B %d, %Y")


def _publish_date(text: str | None) -> str | None:
    """Fecha ISO si YouTube Music la da absoluta ("Jan 15, 2024"); las relativas se omiten."""
    if not text:
        return None
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(text.strip(), fmt).replace(tzinfo=timezone.utc).isoformat().replace("+00:00", "Z")
        except ValueError:
            continue
    return None


def _yt_shows(user: User) -> list[dict]:
    """Podcasts y canales suscritos ([] sin YouTube Music conectado). Caché breve por usuario."""
    from services import youtube_music as ytm

    now = time.monotonic()
    with _yt_lock:
        hit = _pod_lists.get(user.id)
        if hit and now - hit[0] < _YT_LIST_TTL:
            return hit[1]
    shows: dict[str, dict] = {}
    try:
        for p in ytm.get_library_podcasts_list(limit=500):
            if p.get("podcastId"):
                shows[p["podcastId"]] = {"id": p["podcastId"], "title": p.get("title") or "", "author": p.get("author"),
                                         "thumbnail": p.get("thumbnail")}
        for c in ytm.get_library_channels_list(limit=500):
            if c.get("channelId") and c["channelId"] not in shows:
                shows[c["channelId"]] = {"id": c["channelId"], "title": c.get("title") or "", "author": c.get("title"),
                                         "thumbnail": c.get("thumbnail")}
    except ytm.AuthRequiredError:
        shows = {}
    except Exception as e:
        logger.info("Subsonic: no se pudieron leer los podcasts de YouTube Music: %s", e)
        return hit[1] if hit else []
    result = sorted(shows.values(), key=lambda x: x["title"].lower())
    with _yt_lock:
        _pod_lists[user.id] = (now, result)
        for sh in result:
            if sh.get("thumbnail"):
                _yt_thumbs[POD_PREFIX + sh["id"]] = sh["thumbnail"]
    return result


def _yt_show(show_id: str) -> dict:
    """Detalle de un podcast o canal (episodios), con caché de 15 min."""
    from services import youtube_music as ytm

    now = time.monotonic()
    with _yt_lock:
        hit = _pod_details.get(show_id)
        if hit and now - hit[0] < _POD_TTL:
            return hit[1]
    try:
        data = ytm.get_podcast_details(show_id)
    except Exception as e:
        logger.info("Subsonic: podcast %s: %s", show_id, e)
        if hit:
            return hit[1]
        raise SubsonicError(70, "Podcast no encontrado")
    # Un canal con un solo podcast: la lista completa de episodios y la descripción están en él
    pods = data.get("podcasts") or []
    if data.get("type") == "channel" and len(pods) == 1:
        try:
            pod = ytm.get_podcast_details(pods[0])
            if len(pod.get("episodes") or []) >= len(data.get("episodes") or []):
                data = {**data, "episodes": pod["episodes"], "description": data.get("description") or pod.get("description"),
                        "thumbnail": data.get("thumbnail") or pod.get("thumbnail")}
        except Exception as e:
            logger.info("Subsonic: podcast %s del canal %s: %s", pods[0], show_id, e)
    title = data.get("title") or ""
    episodes = [e for e in data.get("episodes") or [] if e.get("videoId")]
    for e in episodes:
        e["artist"] = e.get("artist") or title
        _remember_song(e)
    with _yt_lock:
        _pod_details[show_id] = (now, data)
        if data.get("thumbnail"):
            _yt_thumbs[POD_PREFIX + show_id] = data["thumbnail"]
    return data


def _show_url(show_id: str) -> str:
    return f"https://www.youtube.com/channel/{show_id}" if show_id.startswith("UC") else f"https://music.youtube.com/browse/{show_id}"


# ---------- fecha y duración exactas de los episodios ----------
# La lista de episodios de YouTube Music no trae fecha (en su lugar, las visualizaciones) y la
# duración viene en texto. get_song sí las da, pero cuesta ~1 s por episodio: se guardan en la
# base de datos (no cambian), se piden en el momento solo las que hacen falta para la pantalla
# y el resto se completa en segundo plano.

META_SCOPE = "episode_meta"
META_RETRY = 24 * 3600
_META_SYNC_WORKERS = 8
_meta_mem: dict[str, dict] = {}
_meta_pending: set[str] = set()
_meta_bg = ThreadPoolExecutor(max_workers=3, thread_name_prefix="episode-meta")


def _iso_utc(text: str | None) -> str | None:
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return _publish_date(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _cached_meta(video_id: str) -> dict | None:
    meta = _meta_mem.get(video_id)
    if meta is None:
        meta = db.get_setting(video_id, None, scope=META_SCOPE)
        if meta is not None:
            _meta_mem[video_id] = meta
    if meta and meta.get("failed") and time.time() - meta["failed"] > META_RETRY:
        return None
    return meta


def _fetch_meta(video_id: str) -> dict:
    from services import youtube_music as ytm

    try:
        song = ytm._get_ytmusic().get_song(video_id)
        micro = (song.get("microformat") or {}).get("microformatDataRenderer") or {}
        details = song.get("videoDetails") or {}
        meta = {
            "date": _iso_utc(micro.get("publishDate") or micro.get("uploadDate")),
            "seconds": int(details.get("lengthSeconds") or 0) or None,
            "views": int(details.get("viewCount") or 0) or None,
        }
        if not meta["date"] and not meta["seconds"]:
            meta = {"failed": time.time()}
    except Exception as e:
        logger.info("Subsonic: sin metadatos de %s: %s", video_id, e)
        meta = {"failed": time.time()}
    _meta_mem[video_id] = meta
    try:
        db.set_setting(video_id, meta, scope=META_SCOPE)
    except Exception:
        pass
    return meta


def _fetch_meta_bg(video_id: str) -> None:
    try:
        _fetch_meta(video_id)
    finally:
        with _yt_lock:
            _meta_pending.discard(video_id)


def _ensure_meta(video_ids: list[str], wait: int = 0) -> None:
    """Pide los metadatos que falten: los `wait` primeros ahora (en paralelo), el resto en 2.º plano."""
    missing = [v for v in dict.fromkeys(video_ids) if v and _cached_meta(v) is None]
    if not missing:
        return
    now_ids, later = missing[:wait], missing[wait:]
    if now_ids:
        with ThreadPoolExecutor(max_workers=_META_SYNC_WORKERS) as pool:
            list(pool.map(_fetch_meta, now_ids))
    with _yt_lock:
        queue = [v for v in later if v not in _meta_pending]
        _meta_pending.update(queue)
    for v in queue:
        _meta_bg.submit(_fetch_meta_bg, v)


def _episode_ids(detail: dict | None, limit: int | None = None) -> list[str]:
    eps = [e["videoId"] for e in (detail or {}).get("episodes") or [] if e.get("videoId")]
    return eps[:limit] if limit else eps


def _episode(e: dict, show_id: str, show_title: str) -> dict:
    meta = _cached_meta(e["videoId"]) or {}
    data = _yt_song(e, POD_PREFIX + show_id)
    date = meta.get("date") or _publish_date(e.get("date"))
    if meta.get("seconds"):
        data["duration"] = meta["seconds"]
    data.update({
        "streamId": data["id"],
        "channelId": POD_PREFIX + show_id,
        "album": show_title,
        "description": e.get("description") or None,
        "publishDate": date,
        "created": date,
        "year": int(date[:4]) if date else None,
        "status": "completed",
        "type": "podcast",
        "mediaType": "podcast",
    })
    return data


def _channel(show: dict, detail: dict | None = None, error: str | None = None) -> dict:
    data = {
        "id": POD_PREFIX + show["id"],
        "url": _show_url(show["id"]),
        "title": (detail or {}).get("title") or show.get("title") or "",
        "description": (detail or {}).get("description") or None,
        "coverArt": POD_PREFIX + show["id"],
        "originalImageUrl": (detail or {}).get("thumbnail") or show.get("thumbnail"),
        "status": "error" if error else "completed",
        "errorMessage": error,
    }
    if detail is not None:
        data["episode"] = [_episode(e, show["id"], data["title"])
                           for e in detail.get("episodes") or [] if e.get("videoId")]
    return data


def _shows_with_details(shows: list[dict]) -> list[tuple[dict, dict | None, str | None]]:
    """Detalle de varios podcasts en paralelo (manteniendo el usuario de la petición)."""
    def one(show: dict):
        try:
            return show, _yt_show(show["id"]), None
        except SubsonicError as e:
            return show, None, e.message

    with ThreadPoolExecutor(max_workers=_POD_WORKERS) as pool:
        futures = [pool.submit(contextvars.copy_context().run, one, sh) for sh in shows]
        return [f.result() for f in futures]


def _find_show(show_id: str, user: User) -> dict:
    for sh in _yt_shows(user):
        if sh["id"] == show_id:
            return sh
    return {"id": show_id, "title": "", "thumbnail": None}


def _yt_cover(cover_id: str) -> Response:
    if cover_id.startswith(POD_PREFIX):
        url = _yt_thumbs.get(cover_id)
        if not url:
            try:
                _yt_show(cover_id[len(POD_PREFIX):])
            except SubsonicError:
                pass
            url = _yt_thumbs.get(cover_id)
    elif cover_id.startswith(YT_PL_PREFIX):
        pid = cover_id[len(YT_PL_PREFIX):]
        url = _yt_thumbs.get(pid)
        if not url:
            try:
                _yt_playlist(pid)
            except SubsonicError:
                pass
            url = _yt_thumbs.get(pid)
    else:
        video_id = cover_id[len(YT_PREFIX):]
        with _yt_lock:
            song = _yt_songs.get(video_id)
        url = (song or {}).get("thumbnail") or f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"
    if not url or not _COVER_HOSTS.match(url):
        raise SubsonicError(70, "Carátula no encontrada")
    try:
        r = _cover_http.get(_hires(url))
        r.raise_for_status()
    except httpx.HTTPError:
        raise SubsonicError(70, "Carátula no encontrada")
    return Response(content=r.content, media_type=r.headers.get("content-type", "image/jpeg"),
                    headers={"Cache-Control": "private, max-age=86400"})


# ---------- métodos ----------


def _handle(method: str, params: dict, user: User, request: Request) -> Response:
    if method in ("ping",):
        return _respond(params)
    if method == "getLicense":
        return _respond(params, {"license": {"valid": True, "email": "", "licenseExpires": "2099-12-31T00:00:00Z"}})
    if method == "getOpenSubsonicExtensions":
        return _respond(params, {"openSubsonicExtensions": [
            {"name": "apiKeyAuthentication", "versions": [1]},
            {"name": "getPodcastEpisode", "versions": [1]},
            {"name": "formPost", "versions": [1]},
        ]})
    if method == "getUser":
        return _respond(params, {"user": {
            "username": user.name, "email": "", "scrobblingEnabled": True, "adminRole": user.is_admin,
            "settingsRole": False, "downloadRole": True, "uploadRole": False, "playlistRole": False,
            "coverArtRole": False, "commentRole": False, "podcastRole": True, "streamRole": True,
            "jukeboxRole": False, "shareRole": False, "folder": [1],
        }})
    if method == "getMusicFolders":
        return _respond(params, {"musicFolders": {"musicFolder": [{"id": 1, "name": "YT Music Player"}]}})

    if method == "getPodcasts":
        include = params.get("includeEpisodes", "true").lower() != "false"
        if params.get("id"):
            show_id = params["id"].removeprefix(POD_PREFIX)
            show = _find_show(show_id, user)
            detail = _yt_show(show_id)
            _ensure_meta(_episode_ids(detail), wait=30)
            return _respond(params, {"podcasts": {"channel": [_channel(show, detail)]}})
        shows = _yt_shows(user)
        if include:
            details = _shows_with_details(shows)
            _ensure_meta([v for _, d, _ in details for v in _episode_ids(d, 3)], wait=60)
            _ensure_meta([v for _, d, _ in details for v in _episode_ids(d)])
            channels = [_channel(sh, d, err) for sh, d, err in details]
        else:
            channels = [_channel(sh) for sh in shows]
        return _respond(params, {"podcasts": {"channel": channels}})
    if method == "getNewestPodcasts":
        count = _int(params, "count", 20)
        ranked = []
        details = _shows_with_details(_yt_shows(user))
        _ensure_meta([v for _, d, _ in details for v in _episode_ids(d, 5)], wait=100)
        for sh, d, _err in details:
            if d:
                title = d.get("title") or sh.get("title") or ""
                recent = [e for e in d.get("episodes") or [] if e.get("videoId")][:5]
                ranked += [(i, _episode(e, sh["id"], title)) for i, e in enumerate(recent)]
        # Por fecha si la hay; si no (YouTube Music no siempre la da), intercalando programas:
        # primero el último de cada uno, luego el penúltimo…
        ranked.sort(key=lambda r: (r[1].get("publishDate") or "", -r[0]), reverse=True)
        return _respond(params, {"newestPodcasts": {"episode": [e for _, e in ranked][:count]}})
    if method == "getPodcastEpisode":
        song = _yt_song_by_id(_require(params, "id"))
        return _respond(params, {"podcastEpisode": {**_yt_song(song), "streamId": YT_PREFIX + song["videoId"],
                                                    "status": "completed", "type": "podcast"}})
    if method == "downloadPodcastEpisode":
        # Ya se pueden escuchar en streaming; además se precarga en la caché del servidor
        episode_id = _require(params, "id")
        if episode_id.startswith(YT_PREFIX):
            from routers.stream import prefetch

            try:
                prefetch(episode_id[len(YT_PREFIX):])
            except Exception as e:
                logger.info("Subsonic: no se pudo precargar %s: %s", episode_id, e)
        return _respond(params)
    if method == "refreshPodcasts":
        with _yt_lock:
            _pod_lists.pop(user.id, None)
            _pod_details.clear()
        return _respond(params)
    if method in ("createPodcastChannel", "deletePodcastChannel", "deletePodcastEpisode"):
        raise SubsonicError(50, "Suscríbete o date de baja desde YouTube Music; aquí se muestran tus suscripciones")

    lib = Library()

    if method == "getIndexes":
        return _respond(params, {"indexes": {"ignoredArticles": "The El La Los Las", "lastModified": 0,
                                             "index": _indexes(lib)}})
    if method == "getArtists":
        return _respond(params, {"artists": {"ignoredArticles": "The El La Los Las", "index": _indexes(lib)}})
    if method == "getArtist":
        artist_id = _require(params, "id")
        if artist_id not in lib.artists:
            raise SubsonicError(70, "Artista no encontrado")
        return _respond(params, {"artist": lib.artist(artist_id, with_albums=True)})
    if method == "getAlbum":
        album_id = _require(params, "id")
        if album_id not in lib.albums:
            raise SubsonicError(70, "Álbum no encontrado")
        return _respond(params, {"album": lib.album(album_id, with_songs=True)})
    if method in ("getAlbumList", "getAlbumList2"):
        kind = params.get("type", "alphabeticalByName")
        size, offset = _int(params, "size", 10), _int(params, "offset", 0, 100000)
        albums = [lib.album(a) for a in lib.albums]
        if kind == "random":
            random.shuffle(albums)
        elif kind in ("newest", "recent", "frequent", "highest"):
            albums.sort(key=lambda a: a["created"], reverse=True)
        elif kind == "alphabeticalByArtist":
            albums.sort(key=lambda a: (a["artist"].lower(), a["name"].lower()))
        elif kind == "byYear":
            lo, hi = _int(params, "fromYear", 0, 9999), _int(params, "toYear", 9999, 9999)
            albums = [a for a in albums if a["year"] and min(lo, hi) <= a["year"] <= max(lo, hi)]
            albums.sort(key=lambda a: a["year"], reverse=lo > hi)
        elif kind == "byGenre":
            genre = params.get("genre", "").lower()
            albums = [a for a in albums if (a["genre"] or "").lower() == genre]
        elif kind == "starred":
            albums = []
        else:
            albums.sort(key=lambda a: a["name"].lower())
        key = "albumList2" if method == "getAlbumList2" else "albumList"
        return _respond(params, {key: {"album": albums[offset:offset + size]}})
    if method == "getMusicDirectory":
        dir_id = _require(params, "id")
        if dir_id == "1":
            children = [
                {"id": pid, "parent": "1", "isDir": True, "title": items[0].playlist,
                 "coverArt": next((t.id for t in items if t.has_cover), None)}
                for pid, items in sorted(lib.playlists.items(), key=lambda kv: kv[1][0].playlist.lower())
            ]
            children += [{"id": p["id"], "parent": "1", "isDir": True, "title": p["name"], "coverArt": p["coverArt"]}
                         for p in _yt_playlists(lib, user)]
            if _yt_shows(user):
                children.append({"id": PODS_DIR, "parent": "1", "isDir": True, "title": PODS_DIR_NAME})
            return _respond(params, {"directory": {"id": "1", "name": "YT Music Player", "child": children}})
        if dir_id == PODS_DIR:
            shows = [{"id": POD_PREFIX + sh["id"], "parent": PODS_DIR, "isDir": True, "title": sh["title"],
                      "artist": sh.get("author"), "coverArt": POD_PREFIX + sh["id"]} for sh in _yt_shows(user)]
            return _respond(params, {"directory": {"id": PODS_DIR, "parent": "1", "name": PODS_DIR_NAME, "child": shows}})
        if dir_id.startswith(POD_PREFIX):
            show_id = dir_id[len(POD_PREFIX):]
            detail = _yt_show(show_id)
            _ensure_meta(_episode_ids(detail), wait=30)
            title = detail.get("title") or _find_show(show_id, user).get("title") or ""
            episodes = [_episode(e, show_id, title) for e in detail.get("episodes") or [] if e.get("videoId")]
            return _respond(params, {"directory": {"id": dir_id, "parent": PODS_DIR, "name": title, "child": episodes}})
        if dir_id.startswith(YT_PL_PREFIX):
            pl = _yt_playlist_full(dir_id[len(YT_PL_PREFIX):], user)
            return _respond(params, {"directory": {"id": dir_id, "parent": "1", "name": pl["name"],
                                                   "child": pl["entry"]}})
        if dir_id in lib.playlists:
            items = lib.playlists[dir_id]
            return _respond(params, {"directory": {"id": dir_id, "parent": "1", "name": items[0].playlist,
                                                   "child": [_song(t) for t in items]}})
        if dir_id in lib.albums:
            album = lib.album(dir_id, with_songs=True)
            return _respond(params, {"directory": {"id": dir_id, "name": album["name"], "child": album["song"]}})
        if dir_id in lib.artists:
            artist = lib.artist(dir_id, with_albums=True)
            return _respond(params, {"directory": {"id": dir_id, "name": artist["name"], "child": artist["album"]}})
        raise SubsonicError(70, "Directorio no encontrado")
    if method == "getSong":
        if params.get("id", "").startswith(YT_PREFIX):
            return _respond(params, {"song": _yt_song(_yt_song_by_id(params["id"]))})
        track = lib.by_id.get(_require(params, "id"))
        if not track:
            raise SubsonicError(70, "Canción no encontrada")
        return _respond(params, {"song": _song(track)})
    if method == "getRandomSongs":
        size = _int(params, "size", 10)
        sample = random.sample(lib.tracks, min(size, len(lib.tracks)))
        return _respond(params, {"randomSongs": {"song": [_song(t) for t in sample]}})
    if method in ("search2", "search3"):
        query = params.get("query", "").strip().strip('"').lower()
        matches = [
            t for t in lib.tracks
            if not query or query in " ".join(filter(None, (t.display_title, t.artist, t.album))).lower()
        ]
        a_count, a_off = _int(params, "artistCount", 20), _int(params, "artistOffset", 0, 100000)
        b_count, b_off = _int(params, "albumCount", 20), _int(params, "albumOffset", 0, 100000)
        s_count, s_off = _int(params, "songCount", 20, 5000), _int(params, "songOffset", 0, 1000000)
        artist_ids = list(dict.fromkeys(
            _hid("ar", _artist_name(t)) for t in lib.tracks
            if not query or query in _artist_name(t).lower()
        ))
        album_ids = list(dict.fromkeys(
            _album_id(t) for t in lib.tracks
            if not query or query in _album_name(t).lower() or query in _artist_name(t).lower()
        ))
        key = "searchResult3" if method == "search3" else "searchResult2"
        return _respond(params, {key: {
            "artist": [lib.artist(a) for a in artist_ids[a_off:a_off + a_count]],
            "album": [lib.album(a) for a in album_ids[b_off:b_off + b_count]],
            "song": [_song(t) for t in matches[s_off:s_off + s_count]],
        }})
    if method == "getPlaylists":
        return _respond(params, {"playlists": {"playlist": [
            lib.playlist(pid, user.name) for pid in sorted(lib.playlists, key=lambda p: lib.playlists[p][0].playlist)
        ] + _yt_playlists(lib, user)}})
    if method == "getPlaylist":
        pid = _require(params, "id")
        if pid.startswith(YT_PL_PREFIX):
            return _respond(params, {"playlist": _yt_playlist_full(pid[len(YT_PL_PREFIX):], user)})
        if pid not in lib.playlists:
            raise SubsonicError(70, "Playlist no encontrada")
        return _respond(params, {"playlist": lib.playlist(pid, user.name, with_entries=True)})
    if method == "getGenres":
        counts: dict[str, list[LocalTrack]] = defaultdict(list)
        for t in lib.tracks:
            if t.genre:
                counts[t.genre].append(t)
        genres = [{"value": g, "songCount": len(ts), "albumCount": len({_album_id(t) for t in ts})}
                  for g, ts in sorted(counts.items())]
        return _respond(params, {"genres": {"genre": genres}})
    if method in ("getStarred", "getStarred2"):
        return _respond(params, {"starred2" if method == "getStarred2" else "starred": {}})
    if method in ("stream", "download"):
        track = lib.by_id.get(_require(params, "id"))
        if not track:
            raise SubsonicError(70, "Canción no encontrada")
        path = local_library.path_of(track)
        if method == "download":
            from security import content_disposition

            return FileResponse(path, media_type="application/octet-stream",
                                headers={"Content-Disposition": content_disposition(track.filename)})
        return FileResponse(path, media_type=content_type_for(track.suffix))
    if method == "getCoverArt":
        cover_id = _require(params, "id")
        if cover_id.startswith((YT_PREFIX, YT_PL_PREFIX, POD_PREFIX)):
            return _yt_cover(cover_id)
        track = lib.by_id.get(cover_id)
        if track is None:
            group = lib.albums.get(cover_id) or lib.artists.get(cover_id) or lib.playlists.get(cover_id) or []
            track = next((t for t in group if t.has_cover), None)
        cover = local_library.extract_cover(local_library.path_of(track)) if track else None
        if not cover:
            raise SubsonicError(70, "Carátula no encontrada")
        data, mime = cover
        return Response(content=data, media_type=mime, headers={"Cache-Control": "private, max-age=86400"})
    if method == "scrobble":
        song_id = _require(params, "id")
        video_id = None
        thumbnail = None
        source = "local"
        if song_id.startswith(YT_PREFIX):
            song = _yt_song_by_id(song_id)
            album = song.get("album") or {}
            video_id, thumbnail, source = song["videoId"], song.get("thumbnail"), "remote"
            info = {"title": song.get("title") or "", "artist": song.get("artist") or "",
                    "album": album.get("name") if isinstance(album, dict) else None,
                    "durationSeconds": song.get("durationSeconds"), "timestamp": None}
        else:
            track = lib.by_id.get(song_id)
            if track is None:
                raise SubsonicError(70, "Canción no encontrada")
            info = {"title": track.display_title, "artist": track.artist or "", "album": track.album,
                    "durationSeconds": track.duration, "timestamp": None}
        submission = params.get("submission", "true").lower() != "false"
        if params.get("time"):
            try:
                info["timestamp"] = int(params["time"]) // 1000
            except ValueError:
                pass
        from services import scrobble

        if submission:
            db.execute(
                "INSERT INTO history(user_id, video_id, title, artist, album, thumbnail, duration, source, played_at) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (user.id, video_id, info["title"], info["artist"], info["album"], thumbnail, info["durationSeconds"],
                 source, db.now_iso()),
            )
        try:
            scrobble.scrobble(user, info, "scrobble" if submission else "nowplaying")
        except Exception as e:
            logger.info("Scrobble desde Subsonic falló: %s", e)
        return _respond(params)
    raise SubsonicError(0, f"Método no soportado: {method}")


@router.api_route("/rest/{method}", methods=["GET", "POST"])
async def subsonic(method: str, request: Request):
    params = dict(request.query_params)
    if request.method == "POST":
        try:
            form = await request.form()
            params.update({k: v for k, v in form.items() if isinstance(v, str)})
        except Exception:
            pass
    method = method.removesuffix(".view")
    try:
        user = _authenticate(params)
    except SubsonicError as e:
        return _error(params, e.code, e.message)
    set_current_user(user)
    from fastapi.concurrency import run_in_threadpool

    # Canciones de YouTube: mismo streaming que la web (caché, Range, plan B)
    if method in ("stream", "download") and params.get("id", "").startswith(YT_PREFIX):
        from fastapi import HTTPException

        from routers.stream import stream_audio

        try:
            return await stream_audio(params["id"][len(YT_PREFIX):], request)
        except HTTPException as e:
            return _error(params, 70 if e.status_code < 500 else 0, str(e.detail))

    try:
        return await run_in_threadpool(_handle, method, params, user, request)
    except SubsonicError as e:
        return _error(params, e.code, e.message)
    except Exception:
        logger.exception("Error en Subsonic %s", method)
        return _error(params, 0, "Error interno")
