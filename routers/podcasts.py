"""Podcasts y canales de YouTube Music."""

from typing import Optional

from fastapi import APIRouter, Query

from services import episode_meta
from services.youtube_music import (
    get_channel_episodes_paginated,
    get_channel_info,
    get_library_channels_list,
    get_library_podcasts_list,
    get_podcast_details,
)

router = APIRouter(prefix="/api/podcasts", tags=["podcasts"])


@router.get("/library")
def get_library_podcasts(limit: int = Query(100, ge=1, le=500)):
    """Podcasts suscritos (requiere autenticación de YT Music)."""
    return {"podcasts": get_library_podcasts_list(limit=limit)}


@router.get("/channels")
def get_library_channels(limit: int = Query(100, ge=1, le=500)):
    """Canales suscritos (requiere autenticación de YT Music)."""
    return {"channels": get_library_channels_list(limit=limit)}


@router.get("/channel/{channel_id}")
def get_channel(channel_id: str):
    return get_channel_info(channel_id)


@router.get("/channel/{channel_id}/episodes")
def get_channel_episodes(channel_id: str, continuation: Optional[str] = Query(None)):
    data = get_channel_episodes_paginated(channel_id, continuation)
    return {**data, "episodes": episode_meta.enrich_all(data.get("episodes") or [], wait=30)}


@router.get("/podcast/{podcast_id}")
def get_podcast(podcast_id: str):
    return with_episode_meta(get_podcast_details(podcast_id))


def with_episode_meta(detail: dict) -> dict:
    """Fecha, duración exacta y visualizaciones de los episodios (las 20 primeras al momento)."""
    return {**detail, "episodes": episode_meta.enrich_all(detail.get("episodes") or [], wait=20)}
