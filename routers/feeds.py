"""Feeds RSS de las carpetas descargadas (la clave del feed es el secreto)."""

from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, Response

from config import AUDIO_EXTENSIONS, DATA_DIR, INTERNAL_DIRS, content_type_for
from security import safe_path
from services import feeds, ratelimit
from services.users import current_user, user_by_id

router = APIRouter(prefix="/api/feeds", tags=["feeds"])
public_router = APIRouter(prefix="/feeds", tags=["feeds"])

_limiter = ratelimit.RateLimiter(600, 60)


def _base(request: Request) -> str:
    return str(request.base_url)


@router.get("")
def list_feeds(request: Request):
    key = feeds.get_key(current_user().id)
    base = _base(request)
    return {
        "feed_key": key,
        "feeds": [{"name": n, "url": f"{base}feeds/{quote(key)}/{quote(n)}.xml"} for n in feeds.list_folders()],
    }


@router.post("/regenerate")
def regenerate(request: Request):
    feeds.regenerate_key(current_user().id)
    return list_feeds(request)


def _folder(key: str, name: str):
    owner = feeds.user_for_key(key)
    if owner is None or user_by_id(owner) is None:
        raise HTTPException(status_code=404, detail="Feed no encontrado")
    if name in INTERNAL_DIRS:
        raise HTTPException(status_code=404, detail="Feed no encontrado")
    folder = safe_path(DATA_DIR, name)
    if not folder.is_dir():
        raise HTTPException(status_code=404, detail="Feed no encontrado")
    return folder


@public_router.get("/{feed_key}/{name}.xml", dependencies=[Depends(ratelimit.limit(_limiter))])
def feed_xml(feed_key: str, name: str, request: Request):
    folder = _folder(feed_key, name)
    return Response(feeds.build_rss(folder, _base(request), feed_key),
                    media_type="application/rss+xml; charset=utf-8")


@public_router.get("/{feed_key}/{name}/{filename}", dependencies=[Depends(ratelimit.limit(_limiter))])
def feed_file(feed_key: str, name: str, filename: str):
    folder = _folder(feed_key, name)
    path = safe_path(folder, filename)
    if not path.is_file() or path.suffix.lower() not in AUDIO_EXTENSIONS:
        raise HTTPException(status_code=404, detail="Archivo no encontrado")
    # FileResponse gestiona Range/206
    return FileResponse(path, media_type=content_type_for(path.suffix))
