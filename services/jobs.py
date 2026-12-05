"""Descargas al servidor en segundo plano: progreso, cancelación y persistencia.

Los trabajos se guardan en SQLite; al arrancar se reanudan los que quedaron
en cola o a medias (las pistas ya descargadas se saltan por el manifiesto).
"""

import json
import logging
import shutil
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import db
from config import AUDIO_EXTENSIONS, DATA_DIR
from services.downloader import cleanup_temp, download_track, sanitize_filename

logger = logging.getLogger(__name__)

MANIFEST = ".tracks.json"
MAX_JOBS_KEPT = 100

# Un trabajo a la vez; dentro de él, varias pistas en paralelo (ver _run).
_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="download-job")
_jobs: dict[str, "Job"] = {}
_tracks: dict[str, list["Track"]] = {}
_cancel: dict[str, threading.Event] = {}
_lock = threading.Lock()
_loaded = False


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
    user: str | None = None
    source: dict = field(default_factory=lambda: {"type": "manual"})
    # «audio» o «video» (1.4.9)
    media: str = "audio"
    # 1.4.22: id del usuario (se descarga con su cuenta/Premium y cuenta para sus límites)
    user_id: str | None = None


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def sanitize_folder_name(name: str) -> str:
    name = sanitize_filename(name, max_len=100)
    if name.startswith("_"):
        name = "playlist" + name  # no colisionar con carpetas internas (_cache, _tmp)
    return name or "playlist"


# ---------- manifiesto ----------


def load_manifest(folder: Path) -> dict[str, str]:
    try:
        data = json.loads((folder / MANIFEST).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


_load_manifest = load_manifest  # compatibilidad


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


# ---------- persistencia ----------


def _persist(job: Job) -> None:
    try:
        db.execute(
            "INSERT INTO jobs(id, data, tracks, created_at) VALUES(?,?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET data=excluded.data",
            (job.id, json.dumps(asdict(job), ensure_ascii=False),
             json.dumps([asdict(t) for t in _tracks.get(job.id, [])], ensure_ascii=False), job.created_at),
        )
    except Exception:
        logger.exception("No se pudo guardar el job %s", job.id)


def _load_from_db() -> None:
    global _loaded
    with _lock:
        if _loaded:
            return
        _loaded = True
        rows = db.query("SELECT data, tracks FROM jobs ORDER BY created_at DESC LIMIT ?", (MAX_JOBS_KEPT,))
        for row in rows:
            try:
                data = json.loads(row["data"])
                job = Job(**{k: v for k, v in data.items() if k in Job.__dataclass_fields__})
                _jobs[job.id] = job
                _tracks[job.id] = [Track(**t) for t in json.loads(row["tracks"])]
                _cancel[job.id] = threading.Event()
            except (ValueError, TypeError):
                continue


def resume_pending() -> int:
    """Reanuda los trabajos interrumpidos por un reinicio. Devuelve cuántos."""
    _load_from_db()
    pending = sorted(
        (j for j in _jobs.values() if j.status in ("queued", "running")), key=lambda j: j.created_at
    )
    for job in pending:
        logger.info("Reanudando descarga %s (%s)", job.id, job.playlist_name)
        job.status = "queued"
        job.current = None
        # Se recorre otra vez la lista entera; lo ya descargado se salta por el manifiesto
        job.done = job.success = job.failed = job.skipped = 0
        job.errors = []
        _persist(job)
        _executor.submit(_run, job, _tracks.get(job.id, []))
    return len(pending)


# ---------- ejecución ----------


def _store_loudness(video_id: str) -> None:
    try:
        from services.youtube_music import get_loudness

        get_loudness(video_id)  # se guarda en track_meta
    except Exception as e:
        logger.debug("Loudness de %s no disponible: %s", video_id, e)


def _parallel_downloads() -> int:
    try:
        from services.sponsorblock import MAX_PARALLEL_DOWNLOADS, server_settings

        return max(1, min(MAX_PARALLEL_DOWNLOADS, int(server_settings()["parallel_downloads"])))
    except Exception:
        return 1


def _run(job: Job, tracks: list[Track]) -> None:
    """Descarga las pistas del trabajo, varias a la vez (ajuste «parallel_downloads»).

    Casi todo el tiempo de cada pista es espera (YouTube no sirve el audio hasta pasados unos
    segundos), así que solaparlas acelera mucho; más de 3-4 a la vez arriesga bloqueos por IP.
    """
    cancel = _cancel[job.id]
    if cancel.is_set():
        job.status = "cancelled"
        job.finished_at = _now()
        _persist(job)
        return
    from services.users import reset_current_user, set_current_user, user_by_id

    # Con la cuenta (y el Premium propio) de quien la pidió, y contando para sus límites
    owner = user_by_id(job.user_id) if job.user_id else None
    ctx = set_current_user(owner) if owner else None
    try:
        _run_as_owner(job, tracks, cancel)
    finally:
        if ctx is not None:
            reset_current_user(ctx)


def _run_as_owner(job: Job, tracks: list[Track], cancel: threading.Event) -> None:
    from services import limits
    from services.users import with_current_user

    folder = Path(job.folder)
    job.status = "running"
    _persist(job)
    state = threading.Lock()
    running: list[str] = []
    try:
        folder.mkdir(parents=True, exist_ok=True)
        manifest = load_manifest(folder)

        def one(track: Track) -> None:
            if cancel.is_set():
                return
            with state:
                known = manifest.get(track.videoId)
                legacy = None if known and (folder / known).exists() else _legacy_exists(folder, track)
                if known and (folder / known).exists() or legacy:
                    if legacy:
                        manifest[track.videoId] = legacy
                        _save_manifest(folder, manifest)
                    job.skipped += 1
                    job.done += 1
                    return
                # Límites del usuario (por día / mes): lo que falte se marca como fallido
                limit_msg = limits.blocked(job.user_id, len(running))
                if limit_msg:
                    job.failed += 1
                    job.done += 1
                    job.errors.append({"track": track.title, "videoId": track.videoId, "error": limit_msg})
                    _persist(job)
                    return
                running.append(track.title)
                job.current = " · ".join(running)
            ok = False
            try:
                if job.media == "video":
                    path, filename = download_track(track.videoId, media="video")
                else:
                    path, filename = download_track(track.videoId)
                try:
                    with state:
                        dest = folder / filename
                        counter = 1
                        while dest.exists():
                            dest = folder / f"{Path(filename).stem}_{counter}{Path(filename).suffix}"
                            counter += 1
                        shutil.move(path, dest)
                        manifest[track.videoId] = dest.name
                        _save_manifest(folder, manifest)
                    try:
                        limits.record(job.user_id, dest.stat().st_size)
                    except Exception as e:
                        logger.warning("No se pudo apuntar lo descargado por %s: %s", job.user, e)
                finally:
                    cleanup_temp(path)
                _store_loudness(track.videoId)
                ok = True
                logger.info("Job %s: guardado %s", job.id, dest.name)
            except Exception as e:
                logger.warning("Job %s: error en %s: %s", job.id, track.title, e)
                with state:
                    job.failed += 1
                    job.errors.append({"track": track.title, "videoId": track.videoId, "error": str(e)[:300]})
            finally:
                with state:
                    if ok:
                        job.success += 1
                    job.done += 1
                    if track.title in running:
                        running.remove(track.title)
                    job.current = " · ".join(running) or None
                    _persist(job)

        workers = min(_parallel_downloads(), max(1, len(tracks)))
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix=f"job-{job.id[:6]}") as pool:
            for future in [pool.submit(with_current_user(one), t) for t in tracks]:
                future.result()
        if cancel.is_set():
            job.status = "cancelled"
        else:
            job.status = "completed" if job.failed < job.total or job.total == 0 else "failed"
    except Exception as e:  # error inesperado (disco lleno, permisos…)
        logger.exception("Job %s falló", job.id)
        job.status = "failed"
        job.errors.append({"track": None, "error": str(e)[:300]})
    finally:
        job.current = None
        job.finished_at = _now()
        _persist(job)
        _after_finish(job)


def _after_finish(job: Job) -> None:
    if job.success:
        try:
            from services import feeds

            if feeds.write_m3u_enabled():
                feeds.write_m3u(Path(job.folder))
        except Exception as e:
            logger.warning("No se pudo escribir la M3U de %s: %s", job.playlist_name, e)
    if job.source.get("type") == "schedule":
        from services import schedules

        schedules.record_result(job)
    if job.success or job.failed:
        from services import notify

        notify.send_event(
            "job_finished",
            f"Descarga {'completada' if job.status == 'completed' else job.status}: {job.playlist_name}",
            f"{job.success} nuevas, {job.skipped} ya existían, {job.failed} fallidas.",
        )


def _trim() -> None:
    if len(_jobs) <= MAX_JOBS_KEPT:
        return
    finished = sorted((j for j in _jobs.values() if j.finished_at), key=lambda j: j.created_at)
    for j in finished[: len(_jobs) - MAX_JOBS_KEPT]:
        _jobs.pop(j.id, None)
        _tracks.pop(j.id, None)
        _cancel.pop(j.id, None)
        db.execute("DELETE FROM jobs WHERE id=?", (j.id,))


def submit(
    playlist_name: str,
    tracks: list[Track],
    job_type: str = "download",
    source: dict | None = None,
    user: str | None = None,
    media: str = "audio",
    user_id: str | None = None,
) -> Job:
    _load_from_db()
    if user is None:
        from services.users import current_user

        me = current_user()
        user, user_id = me.name, me.id
    seen: set[str] = set()
    unique = [t for t in tracks if t.videoId and not (t.videoId in seen or seen.add(t.videoId))]
    folder = DATA_DIR / sanitize_folder_name(playlist_name)
    job = Job(
        id=uuid.uuid4().hex[:12],
        type=job_type,
        playlist_name=playlist_name,
        folder=str(folder),
        total=len(unique),
        user=user,
        user_id=user_id,
        source=source or {"type": "manual"},
        media=media if media in ("audio", "video") else "audio",
    )
    with _lock:
        _jobs[job.id] = job
        _tracks[job.id] = unique
        _cancel[job.id] = threading.Event()
        _trim()
    _persist(job)
    _executor.submit(_run, job, unique)
    return job


def _public(job: Job) -> dict:
    data = asdict(job)
    data["folder"] = Path(job.folder).name
    return data


def get(job_id: str) -> dict | None:
    _load_from_db()
    job = _jobs.get(job_id)
    return _public(job) if job else None


def active_count(user_id: str) -> int:
    """Descargas en cola o en curso de un usuario."""
    _load_from_db()
    return sum(1 for j in _jobs.values() if j.user_id == user_id and j.status in ("queued", "running"))


def list_jobs() -> list[dict]:
    _load_from_db()
    return [_public(j) for j in sorted(_jobs.values(), key=lambda j: j.created_at, reverse=True)]


def cancel(job_id: str) -> bool:
    job = _jobs.get(job_id)
    if not job or job.finished_at:
        return False
    _cancel[job_id].set()
    if job.status == "queued":
        job.status = "cancelled"
        _persist(job)
    return True


def known_video_ids(folder_name: str) -> set[str]:
    folder = DATA_DIR / sanitize_folder_name(folder_name)
    return set(load_manifest(folder)) if folder.exists() else set()


def reset_state() -> None:
    """Sólo para tests."""
    global _loaded
    with _lock:
        _jobs.clear()
        _tracks.clear()
        _cancel.clear()
        _loaded = False
