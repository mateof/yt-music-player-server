"""Modo fiesta: rutas del anfitrión (con token) y de los invitados (públicas, sólo con el código)."""

from typing import Literal, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from pydantic import BaseModel, Field

from security import validate_video_id
from services import party, ratelimit, users

router = APIRouter(prefix="/api/party", tags=["party"])
public_router = APIRouter(prefix="/api/party", tags=["party"])

# Invitados: sondeo cada pocos segundos -> límite generoso; altas y escrituras, más estricto.
_read_limiter = ratelimit.RateLimiter(240, 60)
_write_limiter = ratelimit.RateLimiter(60, 60)
read_limit = [Depends(ratelimit.limit(_read_limiter))]
write_limit = [Depends(ratelimit.limit(_read_limiter)), Depends(ratelimit.limit(_write_limiter))]


def _call(fn, *args):
    try:
        return fn(*args)
    except party.PartyError as e:
        raise HTTPException(status_code=e.status, detail=e.detail)


# ---------- anfitrión ----------


class CreatePartyBody(BaseModel):
    name: Optional[str] = Field(None, max_length=100)
    allow_guests_search: bool = True
    max_per_guest: int = Field(10, ge=1, le=100)


@router.post("")
def create_party(body: CreatePartyBody):
    return _call(party.create, users.current_user().id, body.name, body.allow_guests_search, body.max_per_guest)


@router.get("")
def my_party():
    return _call(party.get_for_owner, users.current_user().id)


@router.delete("/{code}")
def close_party(code: str):
    _call(party.close, code, users.current_user().id)
    return {"success": True}


@router.post("/{code}/next")
def next_track(code: str):
    return {"track": _call(party.next_track, code, users.current_user().id)}


@router.delete("/{code}/tracks/{item_id}")
def remove_track(code: str, item_id: str):
    _call(party.remove_item, code, users.current_user().id, item_id)
    return {"success": True}


# ---------- invitados (PÚBLICAS) ----------


class JoinBody(BaseModel):
    name: str = Field(..., min_length=1, max_length=40)


class AddTrackBody(BaseModel):
    videoId: str
    title: str = Field(..., max_length=300)
    artist: Optional[str] = Field(None, max_length=300)
    thumbnail: Optional[str] = Field(None, max_length=2000)
    duration: Optional[float] = Field(None, ge=0)


class VoteBody(BaseModel):
    value: Literal[1, 0, -1]


@public_router.get("/{code}", dependencies=read_limit)
def get_party(code: str, x_guest_id: Optional[str] = Header(None)):
    return _call(party.get_public, code, x_guest_id)


@public_router.post("/{code}/join", dependencies=write_limit)
def join_party(code: str, body: JoinBody):
    return {"guest_id": _call(party.join, code, body.name)}


@public_router.get("/{code}/search", dependencies=write_limit)
def search_party(code: str, q: str = Query(..., min_length=1, max_length=200)):
    owner_id, allowed = _call(party.owner_of, code)
    if not allowed:
        raise HTTPException(status_code=403, detail="El anfitrión no permite buscar")
    owner = users.user_by_id(owner_id)
    if owner is None:
        raise HTTPException(status_code=404, detail="Fiesta no encontrada")
    from services import youtube_music as yt

    token = users.set_current_user(owner)  # búsqueda con la cuenta del anfitrión
    try:
        return yt.search_songs(q, limit=20)
    finally:
        users.reset_current_user(token)


@public_router.post("/{code}/tracks", dependencies=write_limit)
def add_track(code: str, body: AddTrackBody, x_guest_id: Optional[str] = Header(None)):
    validate_video_id(body.videoId)
    return _call(party.add_track, code, x_guest_id, body.model_dump())


@public_router.post("/{code}/tracks/{item_id}/vote", dependencies=write_limit)
def vote_track(code: str, item_id: str, body: VoteBody, x_guest_id: Optional[str] = Header(None)):
    return _call(party.vote, code, x_guest_id, item_id, body.value)
