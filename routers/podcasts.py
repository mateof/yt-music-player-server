"""Podcasts y canales de YouTube Music."""

import logging
import re
from typing import Optional

from fastapi import APIRouter, HTTPException, Query

from security import VIDEO_ID_RE
from services import episode_meta
from services.youtube_music import (
    get_channel_episodes_paginated,
    get_channel_info,
    get_channel_subscription,
    get_library_channels_list,
    get_library_podcasts_list,
    get_podcast_details,
    get_podcast_saved,
    get_show_related,
    set_channel_subscription,
    set_podcast_saved,
)

logger = logging.getLogger(__name__)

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


_CHANNEL_ID = re.compile(r"^UC[A-Za-z0-9_-]{22}$")


def _channel_id(channel_id: str) -> str:
    if not _CHANNEL_ID.match(channel_id):
        raise HTTPException(status_code=400, detail="channelId inválido")
    return channel_id


@router.get("/channel/{channel_id}/subscription")
def channel_subscription(channel_id: str):
    """¿Suscrito? (None sin sesión) y número de suscriptores. Vale para artistas y canales."""
    return get_channel_subscription(_channel_id(channel_id))


@router.put("/channel/{channel_id}/subscription")
def subscribe_channel(channel_id: str):
    """Suscribirse al canal en YouTube (requiere autenticación)."""
    return set_channel_subscription(_channel_id(channel_id), True)


@router.delete("/channel/{channel_id}/subscription")
def unsubscribe_channel(channel_id: str):
    return set_channel_subscription(_channel_id(channel_id), False)


_PODCAST_ID = re.compile(r"^MPSP[A-Za-z0-9_-]{10,60}$")
_SHOW_ID = re.compile(r"^(MPSP[A-Za-z0-9_-]{10,60}|UC[A-Za-z0-9_-]{22})$")


def _podcast_id(podcast_id: str) -> str:
    if not _PODCAST_ID.match(podcast_id):
        raise HTTPException(status_code=400, detail="podcastId inválido")
    return podcast_id


@router.get("/podcast/{podcast_id}/library")
def podcast_saved(podcast_id: str):
    """¿Está el podcast en la biblioteca? (`saved` None sin sesión de YouTube Music)."""
    return get_podcast_saved(_podcast_id(podcast_id))


@router.put("/podcast/{podcast_id}/library")
def save_podcast(podcast_id: str):
    """Añadir el podcast a la biblioteca de YouTube Music (requiere autenticación)."""
    return set_podcast_saved(_podcast_id(podcast_id), True)


@router.delete("/podcast/{podcast_id}/library")
def unsave_podcast(podcast_id: str):
    return set_podcast_saved(_podcast_id(podcast_id), False)


@router.get("/related/{show_id}")
def show_related(show_id: str, video_id: Optional[str] = Query(None, alias="videoId")):
    """Podcasts y episodios relacionados con un podcast o canal. `videoId`: un episodio suyo
    (si no se da, se usa el último)."""
    if not _SHOW_ID.match(show_id):
        raise HTTPException(status_code=400, detail="id inválido")
    if video_id and not VIDEO_ID_RE.match(video_id):
        raise HTTPException(status_code=400, detail="videoId inválido")
    try:
        return get_show_related(show_id, video_id)
    except Exception as e:  # sin relacionados la página sigue funcionando
        logger.info("Relacionados de %s: %s", show_id, e)
        return {"podcasts": [], "episodes": []}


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
