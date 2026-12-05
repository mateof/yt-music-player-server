"""Modo fiesta: rutas del anfitrión (con token) y de los invitados (públicas, sólo con el código)."""

from typing import Literal, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from pydantic import BaseModel, Field

from security import safe_image_url, validate_video_id
from services import party, ratelimit, users

router = APIRouter(prefix="/api/party", tags=["party"])
public_router = APIRouter(prefix="/api/party", tags=["party"])

# Invitados: sondeo cada pocos segundos -> límite generoso; altas y escrituras, más estricto.
_read_limiter = ratelimit.RateLimiter(240, 60)
_write_limiter = ratelimit.RateLimiter(60, 60)
# Muestras: cada una puede lanzar yt-dlp + ffmpeg en el servidor
_preview_limiter = ratelimit.RateLimiter(20, 60)
read_limit = [Depends(ratelimit.limit(_read_limiter))]
write_limit = [Depends(ratelimit.limit(_read_limiter)), Depends(ratelimit.limit(_write_limiter))]
preview_limit = [Depends(ratelimit.limit(_read_limiter)), Depends(ratelimit.limit(_preview_limiter))]


def _call(fn, *args, request: Request | None = None):
    try:
        return fn(*args)
    except party.PartyError as e:
        if e.status == 404 and request is not None:
            from services import hardening
            from services.ratelimit import client_ip

            hardening.record_auth_failure(client_ip(request), "party")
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
def get_party(code: str, request: Request, x_guest_id: Optional[str] = Header(None)):
    return _call(party.get_public, code, x_guest_id, request=request)


@public_router.post("/{code}/join", dependencies=write_limit)
def join_party(code: str, body: JoinBody, request: Request):
    return {"guest_id": _call(party.join, code, body.name, request=request)}


@public_router.get("/{code}/search", dependencies=write_limit)
def search_party(code: str, request: Request, q: str = Query(..., min_length=1, max_length=200)):
    from services import youtube_music as yt

    return _as_owner(code, lambda: yt.search_songs(q, limit=20), request)  # búsqueda con la cuenta del anfitrión


def _as_owner(code: str, fn, request: Request | None = None):
    """Ejecuta `fn` con la cuenta del anfitrión, si la fiesta deja buscar a los invitados.

    Un código que no existe cuenta como intento fallido (para no poder ir probando códigos).
    """
    owner_id, allowed = _call(party.owner_of, code, request=request)
    if not allowed:
        raise HTTPException(status_code=403, detail="El anfitrión no permite buscar")
    owner = users.user_by_id(owner_id)
    if owner is None:
        raise HTTPException(status_code=404, detail="Fiesta no encontrada")
    token = users.set_current_user(owner)
    try:
        return fn()
    finally:
        users.reset_current_user(token)


@public_router.get("/{code}/suggestions", dependencies=read_limit)
def party_suggestions(code: str, request: Request, country: str = Query("ZZ", max_length=2)):
    """Sugerencias para los invitados: parecidas a lo que suena, lo más escuchado y tendencias."""
    from services import party_preview

    data = _call(party.get_public, code, None, request=request)
    seed = (data.get("now_playing") or {}).get("videoId") or next((i["videoId"] for i in data["queue"]), None)
    taken = {i["videoId"] for i in data["queue"]} | ({seed} if seed else set())
    out = _as_owner(code, lambda: party_preview.suggestions(seed, country), request)
    return {**out, "forParty": [s for s in out["forParty"] if s["videoId"] not in taken]}


@public_router.get("/{code}/preview/{video_id}", dependencies=preview_limit)
def party_preview_audio(
    code: str,
    video_id: str,
    request: Request,
    title: str = Query("", max_length=300),
    artist: str = Query("", max_length=300),
    duration: Optional[float] = Query(None, ge=0, le=36000),
    sources: str = Query("", max_length=40, description="deezer,itunes,youtube (vacío: todas)"),
):
    """Muestra corta (20–30 s) para que el invitado compruebe la canción antes de añadirla."""
    validate_video_id(video_id)
    from fastapi.responses import FileResponse

    from config import content_type_for
    from services import party_preview

    try:
        path = _as_owner(code, lambda: party_preview.get_preview(
            video_id, title, artist, duration, party_preview.parse_sources(sources)), request)
    except party_preview.PreviewNotFound:
        raise HTTPException(status_code=404, detail="No hay muestra de esta canción")
    except RuntimeError:
        raise HTTPException(status_code=502, detail="No se pudo preparar la muestra")
    return FileResponse(path, media_type=content_type_for(path.suffix), headers={"Cache-Control": "private, max-age=86400"})


@public_router.post("/{code}/tracks", dependencies=write_limit)
def add_track(code: str, body: AddTrackBody, request: Request, x_guest_id: Optional[str] = Header(None)):
    validate_video_id(body.videoId)
    data = body.model_dump()
    data["thumbnail"] = safe_image_url(data.get("thumbnail"))
    return _call(party.add_track, code, x_guest_id, data, request=request)


@public_router.post("/{code}/tracks/{item_id}/vote", dependencies=write_limit)
def vote_track(code: str, item_id: str, body: VoteBody, request: Request, x_guest_id: Optional[str] = Header(None)):
    return _call(party.vote, code, x_guest_id, item_id, body.value, request=request)
