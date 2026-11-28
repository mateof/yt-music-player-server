"""Scrobbling a ListenBrainz y Last.fm por usuario."""

import hashlib
import logging
import os
import time
from urllib.parse import urlencode

import httpx

import db
from services.users import User

logger = logging.getLogger(__name__)

KEY = "scrobbling"
LB_API = "https://api.listenbrainz.org/1/submit-listens"
LB_VALIDATE = "https://api.listenbrainz.org/1/validate-token"
LASTFM_API = "https://ws.audioscrobbler.com/2.0/"
LASTFM_AUTH = "https://www.last.fm/api/auth/"


def _lastfm_keys() -> tuple[str, str]:
    return os.getenv("LASTFM_API_KEY", "").strip(), os.getenv("LASTFM_API_SECRET", "").strip()


def _get(user: User) -> dict:
    return db.get_setting(KEY, {}, scope=user.id) or {}


def _put(user: User, data: dict) -> None:
    db.set_setting(KEY, data, scope=user.id)


def status(user: User) -> dict:
    cfg = _get(user)
    key, secret = _lastfm_keys()
    return {
        "listenbrainz": {
            "enabled": bool(cfg.get("listenbrainz_enabled") and cfg.get("listenbrainz_token")),
            "configured": bool(cfg.get("listenbrainz_token")),
            "username": cfg.get("listenbrainz_username"),
        },
        "lastfm": {
            "enabled": bool(cfg.get("lastfm_enabled") and cfg.get("lastfm_session")),
            "configured": bool(cfg.get("lastfm_session")),
            "username": cfg.get("lastfm_username"),
            "available": bool(key and secret),
        },
    }


def update(user: User, changes: dict) -> dict:
    cfg = _get(user)
    token = changes.get("listenbrainz_token")
    if token is not None:
        token = token.strip()
        if token:
            r = httpx.get(LB_VALIDATE, headers={"Authorization": f"Token {token}"}, timeout=10)
            data = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
            if r.status_code != 200 or not data.get("valid"):
                raise ValueError("Token de ListenBrainz no válido")
            cfg["listenbrainz_token"] = token
            cfg["listenbrainz_username"] = data.get("user_name")
            cfg.setdefault("listenbrainz_enabled", True)
        else:
            cfg.pop("listenbrainz_token", None)
            cfg.pop("listenbrainz_username", None)
            cfg["listenbrainz_enabled"] = False
    for flag in ("listenbrainz_enabled", "lastfm_enabled"):
        if changes.get(flag) is not None:
            cfg[flag] = bool(changes[flag])
    _put(user, cfg)
    return status(user)


# ---------- Last.fm ----------


def _sign(params: dict, secret: str) -> str:
    raw = "".join(f"{k}{params[k]}" for k in sorted(params) if k not in ("format", "callback"))
    return hashlib.md5((raw + secret).encode("utf-8")).hexdigest()


def _lastfm_call(params: dict, post: bool = False) -> dict:
    key, secret = _lastfm_keys()
    if not key or not secret:
        raise ValueError("El servidor no tiene LASTFM_API_KEY y LASTFM_API_SECRET configurados")
    params = {**params, "api_key": key}
    params["api_sig"] = _sign(params, secret)
    params["format"] = "json"
    r = httpx.post(LASTFM_API, data=params, timeout=10) if post else httpx.get(LASTFM_API, params=params, timeout=10)
    data = r.json()
    if "error" in data:
        raise ValueError(f"Last.fm: {data.get('message', data['error'])}")
    return data


def lastfm_auth_url(callback: str) -> str:
    key, secret = _lastfm_keys()
    if not key or not secret:
        raise ValueError("El servidor no tiene LASTFM_API_KEY y LASTFM_API_SECRET configurados")
    if not callback.startswith(("http://", "https://")):
        raise ValueError("callback debe ser una URL http(s)")
    return f"{LASTFM_AUTH}?{urlencode({'api_key': key, 'cb': callback})}"


def lastfm_session(user: User, token: str) -> dict:
    data = _lastfm_call({"method": "auth.getSession", "token": token})
    session = data["session"]
    cfg = _get(user)
    cfg.update(lastfm_session=session["key"], lastfm_username=session["name"], lastfm_enabled=True)
    _put(user, cfg)
    return {"success": True, "username": session["name"]}


def lastfm_disconnect(user: User) -> None:
    cfg = _get(user)
    for k in ("lastfm_session", "lastfm_username"):
        cfg.pop(k, None)
    cfg["lastfm_enabled"] = False
    _put(user, cfg)


# ---------- envío ----------


def scrobble(user: User, track: dict, kind: str) -> dict:
    """kind: 'nowplaying' | 'scrobble'. Devuelve {servicio: ok}."""
    cfg = _get(user)
    results: dict[str, bool] = {}
    ts = int(track.get("timestamp") or time.time())
    artist = (track.get("artist") or "").split(",")[0].strip()
    title = track.get("title") or ""
    if not artist or not title:
        return results

    if cfg.get("listenbrainz_enabled") and cfg.get("listenbrainz_token"):
        meta = {"artist_name": artist, "track_name": title}
        if track.get("album"):
            meta["release_name"] = track["album"]
        additional = {"media_player": "YT Music Player", "submission_client": "yt-music-player-server",
                      "music_service": "music.youtube.com"}
        if track.get("videoId"):
            additional["origin_url"] = f"https://music.youtube.com/watch?v={track['videoId']}"
        if track.get("durationSeconds"):
            additional["duration"] = int(track["durationSeconds"])
        meta["additional_info"] = additional
        payload_item = {"track_metadata": meta}
        if kind == "scrobble":
            payload_item["listened_at"] = ts
        body = {"listen_type": "single" if kind == "scrobble" else "playing_now", "payload": [payload_item]}
        try:
            r = httpx.post(LB_API, json=body, headers={"Authorization": f"Token {cfg['listenbrainz_token']}"},
                           timeout=10)
            results["listenbrainz"] = r.status_code == 200
        except Exception as e:
            logger.info("ListenBrainz falló: %s", type(e).__name__)
            results["listenbrainz"] = False

    if cfg.get("lastfm_enabled") and cfg.get("lastfm_session"):
        params = {"artist": artist, "track": title, "sk": cfg["lastfm_session"],
                  "method": "track.scrobble" if kind == "scrobble" else "track.updateNowPlaying"}
        if track.get("album"):
            params["album"] = track["album"]
        if track.get("durationSeconds"):
            params["duration"] = str(int(track["durationSeconds"]))
        if kind == "scrobble":
            params["timestamp"] = str(ts)
        try:
            _lastfm_call(params, post=True)
            results["lastfm"] = True
        except Exception as e:
            logger.info("Last.fm falló: %s", e)
            results["lastfm"] = False
    return results
