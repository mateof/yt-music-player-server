"""Búsqueda y navegación pública: canciones, podcasts, artistas, álbumes, radio y letras."""

from typing import Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from security import VIDEO_ID_RE, validate_video_id
from services import youtube_music as yt
from services.youtube_music import (
    get_album,
    get_artist,
    get_home,
    get_lyrics,
    get_podcast_details,
    get_radio,
    search_by_genre,
    search_episodes,
    search_podcasts,
    search_songs,
)

router = APIRouter(prefix="/api", tags=["search"])


@router.get("/search")
def search(
    q: str = Query(..., min_length=1, max_length=200, description="Término de búsqueda"),
    type: Literal["songs", "podcasts", "episodes"] = Query("songs"),
):
    if type == "podcasts":
        results = search_podcasts(q)
    elif type == "episodes":
        results = search_episodes(q)
    else:
        results = search_songs(q)
    return {"results": results, "query": q, "type": type}


@router.get("/search/genre/{genre}")
def search_genre(genre: str):
    return {"results": search_by_genre(genre), "genre": genre}


@router.get("/podcasts")
def podcasts(q: str = Query(..., min_length=1, max_length=200)):
    return {"results": search_podcasts(q), "query": q}


@router.get("/podcast/{podcast_id}")
def podcast_detail(podcast_id: str):
    from routers.podcasts import with_episode_meta

    return with_episode_meta(get_podcast_details(podcast_id))


@router.get("/podcast/{podcast_id}/episodes")
def podcast_episodes(podcast_id: str, continuation: str | None = Query(None, max_length=32)):
    """Siguiente página de episodios (la primera va en /podcast/{id}, con su `continuation`)."""
    from routers.podcasts import with_episode_meta

    return with_episode_meta(yt.get_show_episodes_page(podcast_id, continuation))


@router.get("/episodes")
def episodes(q: str = Query(..., min_length=1, max_length=200)):
    return {"results": search_episodes(q), "query": q}


@router.get("/home")
def home():
    return {"results": get_home()}


@router.get("/artist/{channel_id}")
def artist(channel_id: str):
    return get_artist(channel_id)


@router.get("/artist/{channel_id}/{kind}")
def artist_releases(channel_id: str, kind: Literal["albums", "singles"]):
    """Todos los álbumes o sencillos y EP del artista (la ficha solo trae los primeros)."""
    return {"results": yt.get_artist_releases(channel_id, kind)}


@router.get("/album/{browse_id}")
def album(browse_id: str):
    return get_album(browse_id)


@router.get("/radio/{video_id}")
def radio(video_id: str, limit: int = Query(50, ge=1, le=100)):
    validate_video_id(video_id)
    return {"tracks": get_radio(video_id, limit=limit)}


@router.get("/lyrics/{video_id}")
def lyrics(video_id: str):
    validate_video_id(video_id)
    result = get_lyrics(video_id)
    if not result:
        raise HTTPException(status_code=404, detail="Letra no disponible")
    return result


# ---------- v1.2: explorar, búsqueda unificada, volumen y SponsorBlock ----------


@router.get("/search/category/{category}")
def search_by_category(
    category: Literal["songs", "videos", "albums", "artists", "playlists", "podcasts", "episodes", "channels"],
    q: str = Query(..., min_length=1, max_length=200),
    offset: int = Query(0, ge=0, le=yt.SEARCH_MAX),
):
    """Resultados de una categoría paginados de 20 en 20 (`nextOffset` para la siguiente)."""
    return yt.search_category(q, category, offset)


@router.get("/search/suggestions")
def search_suggestions(q: str = Query(..., min_length=1, max_length=200)):
    return {"suggestions": yt.get_search_suggestions(q)}


@router.get("/search/all")
def search_everything(q: str = Query(..., min_length=1, max_length=200)):
    return yt.search_all(q)


@router.get("/explore")
def explore():
    return yt.get_explore()


@router.get("/explore/mood/{params}")
def explore_mood(params: str):
    """Secciones (canciones, playlists, álbumes, artistas) y, para clientes antiguos, `playlists`."""
    page = yt.get_mood_page(params)
    playlists = [i for s in page["sections"] if s["kind"] == "playlists" for i in s["items"]]
    return {"playlists": playlists, "sections": page["sections"]}


@router.get("/charts")
def charts(country: str | None = Query(None, min_length=2, max_length=2)):
    from services.sponsorblock import server_settings

    return yt.get_charts(country or server_settings()["default_country"])


class SongStatsRequest(BaseModel):
    ids: list[str] = Field(..., max_length=100)


@router.post("/songs/stats")
def songs_stats(body: SongStatsRequest):
    """Reproducciones de la comunidad (YouTube) y duración de cada canción, para las listas que no
    las traen (episodios de la búsqueda, inicio, explorar…).
    Se guardan en la base de datos: solo la primera vez cuesta (~1 s por canción, en paralelo)."""
    from services import episode_meta

    ids = [v for v in body.ids if VIDEO_ID_RE.match(v)]
    return {"stats": episode_meta.stats(ids)}


@router.get("/song/{video_id}/credits")
def song_credits(video_id: str):
    """Año, intérpretes, autores, productores y sello (vacío para vídeos sin créditos)."""
    from services import song_credits as credits

    validate_video_id(video_id)
    return credits.get(video_id)


@router.get("/song/{video_id}/album")
def song_album(video_id: str):
    """Álbum de la canción ({name, id} o null) para las que llegan sin él (charts, radios, vídeos…)."""
    from services import song_album as albums

    validate_video_id(video_id)
    return {"album": albums.get(video_id)}


@router.get("/song/{video_id}/versions")
def song_versions(video_id: str):
    """Versiones de otros artistas, remixes, directos, acústicos e instrumentales de la canción, por grupos."""
    from services import song_versions as versions

    validate_video_id(video_id)
    return versions.get(video_id)


@router.post("/songs/years")
def songs_years(body: SongStatsRequest):
    """Año de cada canción para las listas (los de los créditos; se guardan: solo la primera vez cuesta)."""
    from services import song_credits as credits

    ids = [v for v in body.ids if VIDEO_ID_RE.match(v)]
    return {"years": credits.years(ids)}


@router.get("/song/{video_id}/loudness")
def song_loudness(video_id: str):
    validate_video_id(video_id)
    try:
        return yt.get_loudness(video_id)
    except Exception:
        return {"loudnessDb": None, "lkfs": None}


@router.get("/segments/{video_id}")
def segments(video_id: str, categories: str | None = Query(None, max_length=200)):
    from services.sponsorblock import get_segments

    validate_video_id(video_id)
    cats = [c.strip() for c in categories.split(",")] if categories else None
    return {"segments": get_segments(video_id, cats)}
