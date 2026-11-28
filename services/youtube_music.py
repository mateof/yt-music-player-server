"""Acceso a YouTube Music mediante ytmusicapi y formateo de respuestas."""

import logging
from datetime import date

from ytmusicapi import YTMusic

from services.auth import get_authenticated_ytmusic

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
    thumbnails = item.get("thumbnails") or []
    return thumbnails[-1].get("url") if thumbnails else None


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
        "duration": song.get("duration"),
        "durationSeconds": song.get("duration_seconds") or 0,
        "type": "song",
    }
    if song.get("setVideoId"):
        data["setVideoId"] = song["setVideoId"]
    if song.get("likeStatus"):
        data["likeStatus"] = song["likeStatus"]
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
    }


def get_album(browse_id: str) -> dict:
    album = _get_ytmusic().get_album(browse_id)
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
    yt = _get_ytmusic()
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


def get_library_playlists(limit: int = 500) -> list[dict]:
    playlists = _get_ytmusic(require_auth=True).get_library_playlists(limit=limit)
    return [_format_playlist(p) for p in playlists]


def get_liked_songs(limit: int = 5000) -> dict:
    liked = _get_ytmusic(require_auth=True).get_liked_songs(limit=limit)
    tracks = [t for t in liked.get("tracks") or [] if t.get("videoId")]
    return {
        "playlistId": "LM",
        "title": "Canciones que me gustan",
        "trackCount": liked.get("trackCount") or len(tracks),
        "tracks": [_format_song(t) for t in tracks],
    }


def get_playlist(playlist_id: str, limit: int = 5000) -> dict:
    if playlist_id == "LM":
        return get_liked_songs(limit=limit)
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
    return {"playlistId": result, "title": title, "description": description, "privacy": privacy}


def add_song_to_playlist(playlist_id: str, video_id: str) -> dict:
    result = _get_ytmusic(require_auth=True).add_playlist_items(playlist_id, [video_id])
    if isinstance(result, dict) and (
        result.get("status") == "STATUS_SUCCEEDED" or result.get("playlistEditResults")
    ):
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
        return {"success": True, "message": "Canción eliminada de la playlist"}
    return {"success": False, "message": "Error al eliminar la canción"}


def delete_playlist(playlist_id: str) -> dict:
    result = _get_ytmusic(require_auth=True).delete_playlist(playlist_id)
    status = result.get("status") if isinstance(result, dict) else result
    if status == "STATUS_SUCCEEDED" or (isinstance(result, dict) and "status" not in result and result):
        return {"success": True, "message": "Playlist eliminada correctamente"}
    return {"success": False, "message": "Error al eliminar la playlist"}


def rate_song(video_id: str, rating: str) -> dict:
    from ytmusicapi.models.content.enums import LikeStatus

    _get_ytmusic(require_auth=True).rate_song(video_id, LikeStatus(rating))
    return {"success": True, "rating": rating}


# ============ Podcasts y canales ============


def get_podcast_details(podcast_id: str) -> dict:
    yt = _get_ytmusic()
    if podcast_id.startswith("UC"):
        try:
            return _get_channel_as_podcast(yt, podcast_id)
        except Exception as e:
            logger.debug("No es un canal (%s), probando como podcast", e)

    try:
        podcast = yt.get_podcast(podcast_id)
    except Exception:
        if "UC" in podcast_id:
            return _get_channel_as_podcast(yt, podcast_id)
        raise

    author = podcast.get("author", {})
    author_name = author.get("name", "Unknown") if isinstance(author, dict) else str(author or "Unknown")
    title = podcast.get("title", "Unknown Podcast")
    return {
        "podcastId": podcast_id,
        "title": title,
        "author": author_name,
        "description": podcast.get("description", ""),
        "thumbnail": _thumb(podcast),
        "episodes": [_format_podcast_episode(ep, title) for ep in podcast.get("episodes", [])],
        "type": "podcast",
    }


def _get_channel_as_podcast(yt: YTMusic, channel_id: str) -> dict:
    channel = yt.get_channel(channel_id)
    title = channel.get("title", "Unknown Channel")
    return {
        "podcastId": channel_id,
        "title": title,
        "author": title,
        "description": channel.get("description", ""),
        "thumbnail": _thumb(channel),
        "episodes": [
            _format_channel_episode(ep, title)
            for ep in (channel.get("episodes") or {}).get("results", [])
        ],
        "type": "channel",
    }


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
    channel = _get_ytmusic().get_channel(channel_id)
    return {
        "channelId": channel_id,
        "title": channel.get("title", "Unknown Channel"),
        "description": channel.get("description", ""),
        "thumbnail": _thumb(channel),
        "episodeCount": channel.get("episodeCount", 0),
    }


def get_channel_episodes_paginated(channel_id: str, continuation: str | None = None) -> dict:
    yt = _get_ytmusic()
    if continuation:
        result = yt.get_channel_episodes(channel_id, params=continuation)
        # ytmusicapi puede devolver lista o dict según versión
        items = result if isinstance(result, list) else result.get("results", [])
        next_params = None if isinstance(result, list) else result.get("params")
        episodes = [_format_channel_episode(ep, "") for ep in items]
        return {"episodes": episodes, "continuation": next_params, "hasMore": next_params is not None}

    channel = yt.get_channel(channel_id)
    episodes_data = channel.get("episodes") or {}
    title = channel.get("title", "Unknown")
    params = episodes_data.get("params")
    return {
        "episodes": [_format_channel_episode(ep, title) for ep in episodes_data.get("results", [])],
        "continuation": params,
        "hasMore": params is not None,
    }


# ============ Formateadores ============


def _format_library_podcast(podcast: dict) -> dict:
    channel = podcast.get("channel") or {}
    return {
        "podcastId": channel.get("id"),
        "title": podcast.get("title", "Unknown Podcast"),
        "author": channel.get("name", "Unknown"),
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
        "type": "episode",
    }


def _format_playlist(playlist: dict) -> dict:
    return {
        "playlistId": playlist.get("playlistId"),
        "title": playlist.get("title", "Unknown Playlist"),
        "thumbnail": _thumb(playlist),
        "trackCount": playlist.get("count", 0),
    }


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
