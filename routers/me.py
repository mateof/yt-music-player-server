"""Datos del usuario actual: perfil, posiciones, historial, estado y scrobbling."""

import json
from typing import Literal, Optional

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

import db
from services import scrobble, stats
from services.auth import is_authenticated
from services.users import auth_mode, current_user

router = APIRouter(prefix="/api/me", tags=["me"])

MAX_STATE_BYTES = 256 * 1024
MAX_HISTORY_PER_USER = 5000


@router.get("")
def me():
    user = current_user()
    return {**user.to_dict(), "auth_mode": auth_mode(), "has_ytmusic": is_authenticated(user)}


# ---------- Premium propio y límites (1.4.22) ----------


@router.get("/premium")
def my_premium(refresh: bool = False):
    """Si el admin permite usar el Premium propio, si mi cuenta lo tiene y si lo uso."""
    from services import premium
    from services.sponsorblock import server_settings

    user = current_user()
    s = server_settings()
    allowed = bool(s.get("premium_own"))
    status = premium.check(user, force=refresh) if allowed and (refresh or premium.wants_own(user)) else (premium.cached_status(user) or {})
    return {
        "allowed": allowed,
        "use": allowed and premium.wants_own(user),
        "available": bool(status.get("available")),
        "checkedAt": status.get("checkedAt"),
        "error": status.get("error"),
        # El administrador comparte el suyo con todos (lo que se usa si no hay propio)
        "shared": bool(s.get("stream_premium") and s.get("stream_premium_user")),
        "active": premium.active_user() == user.id,
    }


class PremiumUseBody(BaseModel):
    use: bool


@router.put("/premium")
def set_my_premium(body: PremiumUseBody):
    from services import premium
    from services.sponsorblock import server_settings

    user = current_user()
    if body.use:
        if not server_settings().get("premium_own"):
            raise HTTPException(status_code=403, detail="El administrador no permite usar el Premium propio")
        if not premium.check(user, force=True).get("available"):
            raise HTTPException(status_code=400, detail="Tu cuenta de YouTube Music conectada no tiene Premium")
    premium.set_wants_own(user, body.use)
    return my_premium()


@router.get("/limits")
def my_limits():
    """Mis límites de descargas al servidor (null = sin límites) y lo que llevo gastado."""
    from services import limits

    user = current_user()
    return {"limits": limits.effective(user), "usage": limits.usage(user.id)}


# ---------- posiciones ----------


class PositionBody(BaseModel):
    position: float = Field(..., ge=0)
    duration: Optional[float] = Field(None, ge=0)


@router.get("/positions")
def positions():
    rows = db.query("SELECT video_id, position, duration, updated_at FROM positions WHERE user_id=?",
                    (current_user().id,))
    return {"positions": {r["video_id"]: {"position": r["position"], "duration": r["duration"],
                                          "updated_at": r["updated_at"]} for r in rows}}


@router.put("/positions/{video_id}")
def save_position(video_id: str, body: PositionBody):
    if len(video_id) > 64:
        raise HTTPException(status_code=400, detail="id inválido")
    db.execute(
        "INSERT INTO positions(user_id, video_id, position, duration, updated_at) VALUES(?,?,?,?,?) "
        "ON CONFLICT(user_id, video_id) DO UPDATE SET position=excluded.position, duration=excluded.duration, "
        "updated_at=excluded.updated_at",
        (current_user().id, video_id, body.position, body.duration, db.now_iso()),
    )
    return {"success": True}


@router.delete("/positions/{video_id}")
def delete_position(video_id: str):
    db.execute("DELETE FROM positions WHERE user_id=? AND video_id=?", (current_user().id, video_id))
    return {"success": True}


# ---------- historial ----------


class HistoryBody(BaseModel):
    videoId: Optional[str] = Field(None, max_length=64)
    title: str = Field(..., max_length=500)
    artist: Optional[str] = Field(None, max_length=500)
    album: Optional[str] = Field(None, max_length=500)
    thumbnail: Optional[str] = Field(None, max_length=2000)
    durationSeconds: Optional[float] = None
    source: Literal["remote", "local"] = "remote"


@router.post("/media-token")
def media_token():
    """Token de corta duración para poner en las URL de audio en lugar de la clave de verdad."""
    from services import media_tokens

    token, exp = media_tokens.issue(current_user().id)
    return {"token": token, "expires_at": exp}


@router.post("/history")
def add_history(body: HistoryBody):
    uid = current_user().id
    last = db.query_one("SELECT video_id, title, played_at FROM history WHERE user_id=? ORDER BY id DESC LIMIT 1",
                        (uid,))
    # Evitar duplicados por reintentos inmediatos
    if last and last["video_id"] == body.videoId and last["title"] == body.title:
        from datetime import datetime, timezone

        try:
            if (datetime.now(timezone.utc) - datetime.fromisoformat(last["played_at"])).total_seconds() < 30:
                return {"success": True, "duplicate": True}
        except ValueError:
            pass
    db.execute(
        "INSERT INTO history(user_id, video_id, title, artist, album, thumbnail, duration, source, played_at) "
        "VALUES(?,?,?,?,?,?,?,?,?)",
        (uid, body.videoId, body.title, body.artist, body.album, body.thumbnail, body.durationSeconds,
         body.source, db.now_iso()),
    )
    db.execute(
        "DELETE FROM history WHERE user_id=? AND id NOT IN "
        "(SELECT id FROM history WHERE user_id=? ORDER BY id DESC LIMIT ?)",
        (uid, uid, MAX_HISTORY_PER_USER),
    )
    return {"success": True}


@router.get("/history")
def history(limit: int = Query(50, ge=1, le=500), offset: int = Query(0, ge=0)):
    uid = current_user().id
    rows = db.query("SELECT * FROM history WHERE user_id=? ORDER BY id DESC LIMIT ? OFFSET ?", (uid, limit, offset))
    total = db.query_one("SELECT COUNT(*) AS n FROM history WHERE user_id=?", (uid,))["n"]
    items = [
        {"videoId": r["video_id"], "title": r["title"], "artist": r["artist"], "album": r["album"],
         "thumbnail": r["thumbnail"], "durationSeconds": r["duration"], "source": r["source"],
         "played_at": r["played_at"]}
        for r in rows
    ]
    return {"items": items, "total": total}


@router.delete("/history")
def clear_history():
    db.execute("DELETE FROM history WHERE user_id=?", (current_user().id,))
    stats.invalidate(current_user().id)
    return {"success": True}


# ---------- estadísticas y mixes ----------


@router.get("/stats")
def my_stats(
    year: Optional[int] = Query(None, ge=2000, le=2100),
    period: Literal["all", "year", "month", "week"] = Query("all"),
):
    return stats.compute(current_user().id, period=period, year=year)


@router.get("/mixes")
def my_mixes():
    return stats.mixes(current_user().id)


# ---------- estado del reproductor ----------


@router.get("/state")
def get_state():
    row = db.query_one("SELECT data, updated_at FROM user_state WHERE user_id=?", (current_user().id,))
    if not row:
        return {"state": None, "updated_at": None}
    return {"state": json.loads(row["data"]), "updated_at": row["updated_at"]}


@router.put("/state")
def put_state(body: dict):
    raw = json.dumps(body.get("state", body), ensure_ascii=False)
    if len(raw.encode()) > MAX_STATE_BYTES:
        raise HTTPException(status_code=413, detail="Estado demasiado grande (máx. 256 KB)")
    now = db.now_iso()
    db.execute(
        "INSERT INTO user_state(user_id, data, updated_at) VALUES(?,?,?) "
        "ON CONFLICT(user_id) DO UPDATE SET data=excluded.data, updated_at=excluded.updated_at",
        (current_user().id, raw, now),
    )
    return {"success": True, "updated_at": now}


# ---------- scrobbling ----------


class ScrobblingSettings(BaseModel):
    listenbrainz_token: Optional[str] = Field(None, max_length=200)
    listenbrainz_enabled: Optional[bool] = None
    lastfm_enabled: Optional[bool] = None


class LastfmSessionBody(BaseModel):
    token: str = Field(..., min_length=1, max_length=200)


class ScrobbleBody(BaseModel):
    videoId: Optional[str] = None
    title: str
    artist: str
    album: Optional[str] = None
    durationSeconds: Optional[float] = None
    timestamp: Optional[int] = None
    type: Literal["nowplaying", "scrobble"] = "scrobble"


@router.get("/scrobbling")
def scrobbling_status():
    return scrobble.status(current_user())


@router.put("/scrobbling")
def scrobbling_update(body: ScrobblingSettings):
    try:
        return scrobble.update(current_user(), body.model_dump(exclude_none=True))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/scrobbling/lastfm/auth-url")
def lastfm_auth_url(callback: str = Query(..., max_length=2000)):
    try:
        return {"url": scrobble.lastfm_auth_url(callback)}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/scrobbling/lastfm/session")
def lastfm_session(body: LastfmSessionBody):
    try:
        return scrobble.lastfm_session(current_user(), body.token)
    except (ValueError, KeyError) as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.delete("/scrobbling/lastfm")
def lastfm_disconnect():
    scrobble.lastfm_disconnect(current_user())
    return {"success": True}


@router.post("/scrobble")
def do_scrobble(body: ScrobbleBody):
    services = scrobble.scrobble(current_user(), body.model_dump(), body.type)
    return {"success": all(services.values()) if services else True, "services": services}
