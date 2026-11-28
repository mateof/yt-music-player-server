"""API compatible con Subsonic / OpenSubsonic sobre la biblioteca descargada (data/).

Permite usar apps como Symfonium, Feishin, DSub, Substreamer o Amperfy.
Cada carpeta de data/ se expone como playlist y como directorio; artistas y
álbumes salen de las etiquetas ID3.
"""

import hashlib
import hmac
import logging
import random
import secrets
from collections import defaultdict
from datetime import datetime, timezone
from xml.sax.saxutils import quoteattr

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
        return JSONResponse({"subsonic-response": body})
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


# ---------- métodos ----------


def _handle(method: str, params: dict, user: User, request: Request) -> Response:
    if method in ("ping",):
        return _respond(params)
    if method == "getLicense":
        return _respond(params, {"license": {"valid": True, "email": "", "licenseExpires": "2099-12-31T00:00:00Z"}})
    if method == "getOpenSubsonicExtensions":
        return _respond(params, {"openSubsonicExtensions": [
            {"name": "apiKeyAuthentication", "versions": [1]},
            {"name": "formPost", "versions": [1]},
        ]})
    if method == "getUser":
        return _respond(params, {"user": {
            "username": user.name, "email": "", "scrobblingEnabled": True, "adminRole": user.is_admin,
            "settingsRole": False, "downloadRole": True, "uploadRole": False, "playlistRole": False,
            "coverArtRole": False, "commentRole": False, "podcastRole": False, "streamRole": True,
            "jukeboxRole": False, "shareRole": False, "folder": [1],
        }})
    if method == "getMusicFolders":
        return _respond(params, {"musicFolders": {"musicFolder": [{"id": 1, "name": "YT Music Player"}]}})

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
            return _respond(params, {"directory": {"id": "1", "name": "YT Music Player", "child": children}})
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
        ]}})
    if method == "getPlaylist":
        pid = _require(params, "id")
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
        track = lib.by_id.get(_require(params, "id"))
        if track is None:
            raise SubsonicError(70, "Canción no encontrada")
        submission = params.get("submission", "true").lower() != "false"
        info = {"title": track.display_title, "artist": track.artist or "", "album": track.album,
                "durationSeconds": track.duration, "timestamp": None}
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
                (user.id, None, info["title"], info["artist"], info["album"], None, info["durationSeconds"],
                 "local", db.now_iso()),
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

    try:
        return await run_in_threadpool(_handle, method, params, user, request)
    except SubsonicError as e:
        return _error(params, e.code, e.message)
    except Exception:
        logger.exception("Error en Subsonic %s", method)
        return _error(params, 0, "Error interno")
