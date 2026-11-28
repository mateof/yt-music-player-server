"""Gestión de la caché de audio."""

from fastapi import APIRouter
from pydantic import BaseModel, Field

from services.cache import (
    cleanup_cache,
    clear_cache,
    get_cache_settings,
    get_cache_stats,
    save_cache_settings,
)

router = APIRouter(prefix="/api/cache", tags=["cache"])


class CacheSettingsRequest(BaseModel):
    retention_days: int = Field(10, ge=1, le=365)
    enabled: bool = True
    max_size_mb: int | None = Field(None, ge=0, le=1_000_000)


@router.get("/settings")
def get_settings():
    return get_cache_settings()


@router.post("/settings")
def update_settings(request: CacheSettingsRequest):
    return {"success": True, "settings": save_cache_settings(request.model_dump(exclude_none=True))}


@router.get("/stats")
def get_stats():
    return {**get_cache_stats(), "settings": get_cache_settings()}


@router.post("/cleanup")
def run_cleanup():
    result = cleanup_cache()
    return {"success": True, "message": f"Limpieza completada: {result['deleted']} archivos eliminados", **result}


@router.delete("/clear")
def run_clear():
    result = clear_cache()
    return {"success": True, "message": f"Caché limpiada: {result['deleted']} archivos eliminados", **result}
