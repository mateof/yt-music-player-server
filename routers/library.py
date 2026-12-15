"""Biblioteca de YouTube Music y descargas de playlists al servidor."""

import re
from typing import List, Literal, Optional

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from security import validate_video_id
from services import jobs
from services import youtube_music as yt
from services.youtube_music import (
    add_song_to_playlist,
    create_playlist,
    delete_playlist,
    get_library_playlists,
    get_liked_songs,
    get_playlist,
    rate_song,
    remove_song_from_playlist,
)

router = APIRouter(prefix="/api/library", tags=["library"])


class TrackInfo(BaseModel):
    videoId: str = Field(..., max_length=11)
    title: str = Field(..., max_length=500)
    artist: Optional[str] = Field(None, max_length=500)


class DownloadPlaylistRequest(BaseModel):
    playlist_name: str = Field(..., min_length=1, max_length=200)
    tracks: List[TrackInfo] = Field(..., max_length=5000)
    # Solo audio (por defecto) o vídeo con audio
    media: Literal["audio", "video"] = "audio"


def _check_job_quota() -> None:
    """Límites del usuario (descargas a la vez, canciones por día, GB por mes): ver services/limits."""
    from services import limits
    from services.users import current_user

    me = current_user()
    try:
        limits.check_submit(me, jobs.active_count(me.id))
    except limits.LimitReached as e:
        raise HTTPException(status_code=429, detail=str(e))


class SyncPlaylistRequest(BaseModel):
    playlist_name: Optional[str] = Field(None, max_length=200)
    media: Literal["audio", "video"] = "audio"


class CreatePlaylistRequest(BaseModel):
    title: str = Field(..., max_length=150)
    description: str = Field("", max_length=5000)
    privacy: Literal["PRIVATE", "PUBLIC", "UNLISTED"] = "PRIVATE"
    videoIds: Optional[List[str]] = Field(None, max_length=5000)


class EditPlaylistRequest(BaseModel):
    title: Optional[str] = Field(None, min_length=1, max_length=150)
    description: Optional[str] = Field(None, max_length=5000)
    privacy: Optional[Literal["PRIVATE", "PUBLIC", "UNLISTED"]] = None


class MoveRequest(BaseModel):
    setVideoId: str = Field(..., min_length=1)
    beforeSetVideoId: Optional[str] = None


class AddSongRequest(BaseModel):
    videoId: str


class RateRequest(BaseModel):
    rating: Literal["LIKE", "DISLIKE", "INDIFFERENT"]


@router.get("/playlists")
def library_playlists(limit: int = Query(500, ge=1, le=1000), fresh: bool = Query(False)):
    """Playlists de la biblioteca (guardadas un rato en el servidor; `fresh=true` las vuelve a pedir)."""
    return {"playlists": get_library_playlists(limit=limit, fresh=fresh)}


@router.get("/playlists/containing/{video_id}")
def library_playlists_containing(video_id: str):
    """Para el diálogo «Añadir a playlist»: ids de las playlists que ya tienen la canción y todas
    aquellas en las que se puede guardar (id, título, privacidad; sin portada)."""
    validate_video_id(video_id)
    options = yt.get_add_to_playlist_options(video_id)
    return {
        "playlistIds": [o["playlistId"] for o in options if o["contains"]],
        "playlists": [{k: o[k] for k in ("playlistId", "title", "privacy")} for o in options],
    }


@router.get("/liked-songs")
def library_liked_songs(limit: int = Query(5000, ge=1, le=10000)):
    return get_liked_songs(limit=limit)


@router.get("/playlist/{playlist_id}")
def library_playlist(playlist_id: str, limit: int = Query(5000, ge=1, le=10000)):
    """Detalle de playlist. Las públicas funcionan sin autenticación."""
    data = get_playlist(playlist_id, limit=limit)
    if playlist_id == "RDPN":
        # «New Episodes»: fecha, duración y podcast de cada episodio
        from services import episode_meta

        data = {**data, "tracks": episode_meta.enrich_all(data.get("tracks") or [], wait=30)}
    return data


@router.post("/download-playlist", status_code=202)
def download_playlist_to_server(request: DownloadPlaylistRequest):
    """Encola la descarga de las canciones al servidor (data/<playlist>/)."""
    if not request.tracks:
        raise HTTPException(status_code=400, detail="No hay canciones para descargar")
    for t in request.tracks:
        validate_video_id(t.videoId)
    _check_job_quota()
    job = jobs.submit(
        request.playlist_name,
        [jobs.Track(t.videoId, t.title, t.artist) for t in request.tracks],
        media=request.media,
    )
    return {"job_id": job.id, "status": job.status, "total": job.total}


@router.post("/playlist/{playlist_id}/sync", status_code=202)
def sync_playlist(playlist_id: str, request: Optional[SyncPlaylistRequest] = None):
    """Descarga sólo las canciones de la playlist de YT que aún no están en el servidor."""
    playlist = get_playlist(playlist_id, limit=10000)
    name = (request.playlist_name if request else None) or playlist["title"]
    known = jobs.known_video_ids(name)
    pending = [
        jobs.Track(t["videoId"], t["title"], t.get("artist"))
        for t in playlist["tracks"]
        if t.get("videoId") and t["videoId"] not in known
    ]
    _check_job_quota()
    job = jobs.submit(name, pending, job_type="sync", media=request.media if request else "audio")
    return {"job_id": job.id, "status": job.status, "total": job.total, "playlist_name": name}


@router.post("/playlist")
def create_new_playlist(request: CreatePlaylistRequest):
    title = request.title.strip()
    if not title:
        raise HTTPException(status_code=400, detail="El título de la playlist es requerido")
    if request.videoIds:
        for vid in request.videoIds:
            validate_video_id(vid)
        result = yt.create_playlist_with_items(title, request.description, request.privacy, request.videoIds)
    else:
        result = create_playlist(title=title, description=request.description, privacy=request.privacy)
    return {"success": True, "message": f"Playlist '{title}' creada correctamente", "playlist": result}


@router.patch("/playlist/{playlist_id}")
def edit_user_playlist(playlist_id: str, request: EditPlaylistRequest):
    changes = request.model_dump(exclude_none=True)
    if not changes:
        raise HTTPException(status_code=400, detail="Nada que cambiar")
    result = yt.edit_playlist(playlist_id, **changes)
    if not result["success"]:
        raise HTTPException(status_code=400, detail="YouTube Music rechazó el cambio")
    return result


@router.post("/playlist/{playlist_id}/move")
def move_song(playlist_id: str, request: MoveRequest):
    result = yt.move_playlist_item(playlist_id, request.setVideoId, request.beforeSetVideoId)
    if not result["success"]:
        raise HTTPException(status_code=400, detail="No se pudo mover la canción")
    return result


@router.get("/history")
def library_history():
    """Historial de reproducción de YouTube Music (requiere autenticación)."""
    return {"tracks": yt.get_history()}


@router.post("/playlist/{playlist_id}/add")
def add_song_to_existing_playlist(playlist_id: str, request: AddSongRequest):
    validate_video_id(request.videoId)
    result = add_song_to_playlist(playlist_id, request.videoId)
    if not result.get("success"):
        raise HTTPException(status_code=400, detail=result.get("message", "Error desconocido"))
    return result


@router.delete("/playlist/{playlist_id}/songs/{video_id}")
def remove_song(playlist_id: str, video_id: str, setVideoId: Optional[str] = Query(None)):
    validate_video_id(video_id)
    result = remove_song_from_playlist(playlist_id, video_id, setVideoId)
    if not result.get("success"):
        raise HTTPException(status_code=400, detail=result.get("message", "Error desconocido"))
    return result


_PLAYLIST_ID = re.compile(r"^[A-Za-z0-9_-]{2,64}$")


def _playlist_id(playlist_id: str) -> str:
    if not _PLAYLIST_ID.match(playlist_id):
        raise HTTPException(status_code=400, detail="playlistId inválido")
    return playlist_id


@router.get("/playlist/{playlist_id}/library")
def playlist_saved(playlist_id: str):
    """¿Está la playlist en la biblioteca? (`saved` None sin sesión de YouTube Music; `owned` si es tuya)."""
    return yt.get_playlist_saved(_playlist_id(playlist_id))


@router.put("/playlist/{playlist_id}/library")
def save_playlist(playlist_id: str):
    """Guardar en la biblioteca una playlist de otro (como «Guardar en la biblioteca» de YouTube Music)."""
    try:
        return yt.set_playlist_saved(_playlist_id(playlist_id), True)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


@router.delete("/playlist/{playlist_id}/library")
def unsave_playlist(playlist_id: str):
    try:
        return yt.set_playlist_saved(_playlist_id(playlist_id), False)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


@router.delete("/playlist/{playlist_id}")
def delete_user_playlist(playlist_id: str):
    result = delete_playlist(playlist_id)
    if not result.get("success"):
        raise HTTPException(status_code=400, detail=result.get("message", "Error desconocido"))
    return result


@router.post("/rate/{video_id}")
def rate(video_id: str, request: RateRequest):
    validate_video_id(video_id)
    return rate_song(video_id, request.rating)
