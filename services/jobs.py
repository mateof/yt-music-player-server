"""Descargas de playlists al servidor en segundo plano, con progreso y cancelación."""

import json
import logging
import shutil
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from config import AUDIO_EXTENSIONS, DATA_DIR
from services.downloader import cleanup_temp, download_as_mp3, sanitize_filename

logger = logging.getLogger(__name__)

MANIFEST = ".tracks.json"
MAX_JOBS_KEPT = 50

# Una descarga a la vez: yt-dlp + ffmpeg son pesados y YouTube limita por IP.
_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="download-job")
_jobs: dict[str, "Job"] = {}
_cancel: dict[str, threading.Event] = {}
_lock = threading.Lock()


@dataclass
class Track:
    videoId: str
    title: str
    artist: str | None = None


@dataclass
class Job:
    id: str
    type: str
    playlist_name: str
    folder: str
    status: str = "queued"
    total: int = 0
    done: int = 0
    success: int = 0
    failed: int = 0
    skipped: int = 0
    current: str | None = None
    errors: list[dict] = field(default_factory=list)
    created_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    finished_at: str | None = None


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def sanitize_folder_name(name: str) -> str:
    name = sanitize_filename(name, max_len=100)
    if name.startswith("_"):
        name = "playlist" + name  # no colisionar con carpetas internas (_cache, _tmp)
    return name or "playlist"


def _load_manifest(folder: Path) -> dict[str, str]:
    try:
        data = json.loads((folder / MANIFEST).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_manifest(folder: Path, manifest: dict[str, str]) -> None:
    tmp = folder / (MANIFEST + ".tmp")
    tmp.write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(folder / MANIFEST)


def _legacy_exists(folder: Path, track: Track) -> str | None:
    """Ficheros descargados antes del manifiesto (nombrados sólo por título)."""
    candidates = {sanitize_filename(track.title).lower()}
    if track.artist:
        candidates.add(sanitize_filename(f"{track.artist} - {track.title}").lower())
    for f in folder.iterdir():
        if f.is_file() and f.suffix.lower() in AUDIO_EXTENSIONS:
            stem = f.stem.lower()
            if stem in candidates or any(stem.startswith(c + "_") for c in candidates):
                return f.name
    return None


def _run(job: Job, tracks: list[Track]) -> None:
    cancel = _cancel[job.id]
    if cancel.is_set():
        job.status = "cancelled"
        job.finished_at = _now()
        return
    folder = Path(job.folder)
    job.status = "running"
    try:
        folder.mkdir(parents=True, exist_ok=True)
        manifest = _load_manifest(folder)
        for track in tracks:
            if cancel.is_set():
                job.status = "cancelled"
                break
            job.current = track.title
            try:
                known = manifest.get(track.videoId)
                if known and (folder / known).exists():
                    job.skipped += 1
                    continue
                legacy = _legacy_exists(folder, track)
                if legacy:
                    manifest[track.videoId] = legacy
                    _save_manifest(folder, manifest)
                    job.skipped += 1
                    continue

                mp3_path, filename = download_as_mp3(track.videoId)
                try:
                    dest = folder / filename
                    counter = 1
                    while dest.exists():
                        dest = folder / f"{Path(filename).stem}_{counter}.mp3"
                        counter += 1
                    shutil.move(mp3_path, dest)
                finally:
                    cleanup_temp(mp3_path)
                manifest[track.videoId] = dest.name
                _save_manifest(folder, manifest)
                job.success += 1
                logger.info("Job %s: guardado %s", job.id, dest.name)
            except Exception as e:
                logger.warning("Job %s: error en %s: %s", job.id, track.title, e)
                job.failed += 1
                job.errors.append({"track": track.title, "videoId": track.videoId, "error": str(e)[:300]})
            finally:
                job.done += 1
        else:
            job.status = "completed" if job.failed < job.total or job.total == 0 else "failed"
    except Exception as e:  # error inesperado (disco lleno, permisos…)
        logger.exception("Job %s falló", job.id)
        job.status = "failed"
        job.errors.append({"track": None, "error": str(e)[:300]})
    finally:
        job.current = None
        job.finished_at = _now()


def _trim() -> None:
    finished = [j for j in _jobs.values() if j.finished_at]
    if len(_jobs) <= MAX_JOBS_KEPT:
        return
    for j in sorted(finished, key=lambda j: j.created_at)[: len(_jobs) - MAX_JOBS_KEPT]:
        _jobs.pop(j.id, None)
        _cancel.pop(j.id, None)


def submit(playlist_name: str, tracks: list[Track], job_type: str = "download") -> Job:
    # Sin duplicados manteniendo el orden
    seen: set[str] = set()
    unique = [t for t in tracks if t.videoId and not (t.videoId in seen or seen.add(t.videoId))]
    folder = DATA_DIR / sanitize_folder_name(playlist_name)
    job = Job(
        id=uuid.uuid4().hex[:12],
        type=job_type,
        playlist_name=playlist_name,
        folder=str(folder),
        total=len(unique),
    )
    with _lock:
        _jobs[job.id] = job
        _cancel[job.id] = threading.Event()
        _trim()
    _executor.submit(_run, job, unique)
    return job


def get(job_id: str) -> dict | None:
    job = _jobs.get(job_id)
    return asdict(job) if job else None


def list_jobs() -> list[dict]:
    return [asdict(j) for j in sorted(_jobs.values(), key=lambda j: j.created_at, reverse=True)]


def cancel(job_id: str) -> bool:
    job = _jobs.get(job_id)
    if not job or job.finished_at:
        return False
    _cancel[job_id].set()
    if job.status == "queued":
        # Aún no empezó: se marcará al arrancar, pero lo reflejamos ya
        job.status = "cancelled"
    return True


def known_video_ids(folder_name: str) -> set[str]:
    folder = DATA_DIR / sanitize_folder_name(folder_name)
    return set(_load_manifest(folder)) if folder.exists() else set()
