"""Reconocer la canción que suena (AcoustID)."""

from fastapi import APIRouter, File, HTTPException, UploadFile

from services import recognize as service

router = APIRouter(prefix="/api", tags=["recognize"])

MAX_BYTES = 8 * 1024 * 1024


@router.post("/recognize")
def recognize(audio: UploadFile = File(...)):
    if not service.available():
        raise HTTPException(status_code=501, detail="Reconocimiento no disponible (falta ACOUSTID_API_KEY o Chromaprint)")
    data = audio.file.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise HTTPException(status_code=413, detail="Audio demasiado grande (máx. 8 MB)")
    if not data:
        raise HTTPException(status_code=400, detail="Audio vacío")
    try:
        return service.recognize(data, audio.filename)
    except service.RecognizeError as e:
        raise HTTPException(status_code=e.status, detail=e.detail)
