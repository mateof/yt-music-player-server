"""Gestión de archivos descargados en el servidor (data/<playlist>/)."""

import json
import logging
import shutil
import zipfile
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, Response, StreamingResponse

from config import AUDIO_EXTENSIONS, DATA_DIR, INTERNAL_DIRS, content_type_for
from security import content_disposition, require_admin, safe_path
from services import feeds, local_library
from services.cache import format_size
from services.jobs import MANIFEST

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/local", tags=["local"])


def _audio_files(folder: Path) -> list[Path]:
    return sorted(
        (f for f in folder.iterdir() if f.is_file() and f.suffix.lower() in AUDIO_EXTENSIONS),
        key=lambda f: f.name.lower(),
    )


def _playlist_dir(name: str) -> Path:
    if name in INTERNAL_DIRS:
        raise HTTPException(status_code=404, detail="Playlist no encontrada")
    path = safe_path(DATA_DIR, name)
    if not path.is_dir():
        raise HTTPException(status_code=404, detail="Playlist no encontrada")
    return path


def _audio_file(playlist: str, filename: str) -> Path:
    folder = _playlist_dir(playlist)
    path = safe_path(folder, filename)
    if not path.is_file() or path.suffix.lower() not in AUDIO_EXTENSIONS:
        raise HTTPException(status_code=404, detail="Archivo no encontrado")
    return path


@router.get("/playlists")
def list_local_playlists() -> dict:
    if not DATA_DIR.exists():
        return {"playlists": []}
    playlists = []
    for folder in DATA_DIR.iterdir():
        if not folder.is_dir() or folder.name in INTERNAL_DIRS or folder.name.startswith("."):
            continue
        files = _audio_files(folder)
        total = sum(f.stat().st_size for f in files)
        cover = None
        try:
            tagged = local_library.tags_for(folder.name)
            first = next((t for t in sorted(tagged.values(), key=lambda t: t.filename.lower()) if t.has_cover), None)
            if first:
                cover = f"/api/local/cover/{quote(folder.name)}/{quote(first.filename)}"
        except Exception as e:
            logger.debug("Sin etiquetas para %s: %s", folder.name, e)
        playlists.append({
            "name": folder.name,
            "folder": folder.name,
            "trackCount": len(files),
            "totalSize": total,
            "totalSizeFormatted": format_size(total),
            "cover": cover,
        })
    playlists.sort(key=lambda p: p["name"].lower())
    return {"playlists": playlists}


@router.get("/playlists/{playlist_name}/m3u")
def playlist_m3u(playlist_name: str):
    """Lista M3U8 con rutas relativas a data/ (para Jellyfin/Navidrome/Plex)."""
    folder = _playlist_dir(playlist_name)
    return Response(
        content=feeds.build_m3u(folder),
        media_type="audio/x-mpegurl; charset=utf-8",
        headers={"Content-Disposition": content_disposition(f"{folder.name}.m3u8")},
    )


@router.get("/playlist/{playlist_name}")
def get_local_playlist(playlist_name: str) -> dict:
    folder = _playlist_dir(playlist_name)
    try:
        manifest = json.loads((folder / MANIFEST).read_text(encoding="utf-8"))
        by_file = {v: k for k, v in manifest.items()}
    except (OSError, ValueError):
        by_file = {}

    tags = local_library.tags_for(folder.name)
    from services.youtube_music import stored_loudness

    loudness = stored_loudness([v for v in by_file.values() if v])
    tracks = []
    total = 0
    for f in _audio_files(folder):
        size = f.stat().st_size
        total += size
        tag = tags.get(f.name)
        video_id = by_file.get(f.name)
        tracks.append({
            "filename": f.name,
            "title": (tag.title if tag and tag.title else f.stem),
            "tagTitle": tag.title if tag else None,
            "artist": tag.artist if tag else None,
            "album": tag.album if tag else None,
            "durationSeconds": tag.duration if tag else None,
            "hasCover": bool(tag and tag.has_cover),
            "loudnessDb": loudness.get(video_id) if video_id else None,
            "size": size,
            "sizeFormatted": format_size(size),
            "path": f"{folder.name}/{f.name}",
            "extension": f.suffix.lower(),
            "videoId": video_id,
        })
    return {
        "name": playlist_name,
        "folder": folder.name,
        "tracks": tracks,
        "trackCount": len(tracks),
        "totalSize": total,
        "totalSizeFormatted": format_size(total),
    }


@router.get("/stream/{playlist_name}/{filename}")
def stream_local_file(playlist_name: str, filename: str):
    path = _audio_file(playlist_name, filename)
    return FileResponse(path, media_type=content_type_for(path.suffix))


@router.get("/quality/{playlist_name}/{filename}")
def local_quality(playlist_name: str, filename: str):
    """Formato y calidad de un archivo de las descargas del servidor."""
    from services import audio_quality

    return {"source": "local", **audio_quality.file_info(_audio_file(playlist_name, filename))}


@router.get("/cover/{playlist_name}/{filename}")
def local_cover(playlist_name: str, filename: str):
    path = _audio_file(playlist_name, filename)
    cover = local_library.extract_cover(path)
    if not cover:
        raise HTTPException(status_code=404, detail="Sin carátula")
    data, mime = cover
    return Response(content=data, media_type=mime, headers={"Cache-Control": "private, max-age=86400"})


@router.get("/download/{playlist_name}/{filename}")
def download_local_file(playlist_name: str, filename: str):
    path = _audio_file(playlist_name, filename)
    return FileResponse(
        path,
        media_type="application/octet-stream",
        headers={"Content-Disposition": content_disposition(path.name)},
    )


class _ZipStream:
    """Objeto tipo fichero de sólo escritura que acumula trozos para el streaming."""

    def __init__(self):
        self.chunks: list[bytes] = []
        self.pos = 0

    def write(self, data: bytes) -> int:
        self.chunks.append(bytes(data))
        self.pos += len(data)
        return len(data)

    def tell(self) -> int:
        return self.pos

    def flush(self) -> None:
        pass

    def pop(self) -> bytes:
        data = b"".join(self.chunks)
        self.chunks.clear()
        return data


def _zip_iter(files: list[Path]):
    buffer = _ZipStream()
    # ZIP_STORED: los MP3/M4A ya están comprimidos
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_STORED) as zf:
        for f in files:
            with open(f, "rb") as src, zf.open(f.name, "w", force_zip64=True) as dest:
                while chunk := src.read(1024 * 1024):
                    dest.write(chunk)
                    yield buffer.pop()
            yield buffer.pop()
    yield buffer.pop()


@router.get("/download-zip/{playlist_name}")
def download_playlist_zip(playlist_name: str):
    folder = _playlist_dir(playlist_name)
    files = _audio_files(folder)
    return StreamingResponse(
        _zip_iter(files),
        media_type="application/zip",
        headers={"Content-Disposition": content_disposition(f"{folder.name}.zip")},
    )


@router.delete("/playlist/{playlist_name}", dependencies=[Depends(require_admin)])
async def delete_local_playlist(playlist_name: str):
    folder = _playlist_dir(playlist_name)
    try:
        await run_in_threadpool(shutil.rmtree, folder)
    except OSError as e:
        logger.error("Error eliminando %s: %s", folder, e)
        raise HTTPException(status_code=500, detail="No se pudo eliminar la playlist")
    feeds.m3u_path(folder.name).unlink(missing_ok=True)
    return {"success": True, "message": f"Playlist '{playlist_name}' eliminada"}


@router.delete("/playlist/{playlist_name}/{filename}", dependencies=[Depends(require_admin)])
def delete_local_file(playlist_name: str, filename: str):
    path = _audio_file(playlist_name, filename)
    try:
        path.unlink()
    except OSError as e:
        logger.error("Error eliminando %s: %s", path, e)
        raise HTTPException(status_code=500, detail="No se pudo eliminar el archivo")

    manifest_file = path.parent / MANIFEST
    try:
        manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
        manifest = {k: v for k, v in manifest.items() if v != filename}
        manifest_file.write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
    except (OSError, ValueError):
        pass
    if feeds.m3u_path(path.parent.name).exists():
        try:
            feeds.write_m3u(path.parent)
        except OSError as e:
            logger.warning("No se pudo actualizar la M3U de %s: %s", path.parent.name, e)
    return {"success": True, "message": f"Archivo '{filename}' eliminado"}
