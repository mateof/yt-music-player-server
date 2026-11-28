"""Importar playlists de otros servicios y emparejarlas con YouTube Music."""

from typing import List, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from services import importer
from services.users import current_user

router = APIRouter(prefix="/api/import", tags=["import"])


class ParseBody(BaseModel):
    url: Optional[str] = Field(None, max_length=2000)
    text: Optional[str] = Field(None, max_length=2_000_000)


class SourceTrack(BaseModel):
    title: str = Field(..., min_length=1, max_length=300)
    artist: Optional[str] = Field("", max_length=300)
    album: Optional[str] = Field(None, max_length=300)
    duration: Optional[float] = Field(None, ge=0)


class MatchBody(BaseModel):
    tracks: List[SourceTrack] = Field(..., min_length=1, max_length=importer.MAX_TRACKS)


@router.post("/parse")
def parse(body: ParseBody):
    try:
        return importer.parse(body.url, body.text)
    except importer.ImportFailed as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/match", status_code=202)
def match(body: MatchBody):
    tracks = [t.model_dump(exclude_none=True) for t in body.tracks]
    return {"job_id": importer.start_match(tracks, current_user())}


@router.get("/match/{job_id}")
def match_status(job_id: str):
    job = importer.get_match(job_id, current_user())
    if job is None:
        raise HTTPException(status_code=404, detail="Trabajo de importación no encontrado")
    return job
