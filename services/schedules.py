"""Sincronización programada de playlists y podcasts, y tareas periódicas."""

import logging
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone

import db
from services import jobs
from services.users import ADMIN_USER, DEFAULT_USER, User, all_known_users, set_current_user

logger = logging.getLogger(__name__)

TICK_SECONDS = 60
COOKIE_CHECK_HOURS = 6
MAINTENANCE_MINUTES = 10
_FIELDS = ("type", "source_id", "name", "interval_hours", "enabled", "max_episodes", "media")

_stop = threading.Event()
_thread: threading.Thread | None = None
_running: set[str] = set()


def _parse(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts)
    except ValueError:
        return None


def _to_dict(row) -> dict:
    last = _parse(row["last_run"])
    next_run = (last + timedelta(hours=row["interval_hours"])) if last else datetime.now(timezone.utc)
    return {
        "id": row["id"],
        "type": row["type"],
        "source_id": row["source_id"],
        "name": row["name"],
        "interval_hours": row["interval_hours"],
        "enabled": bool(row["enabled"]),
        "max_episodes": row["max_episodes"],
        "media": row["media"] or "audio",
        "owner": row["owner"],
        "last_run": row["last_run"],
        "next_run": next_run.isoformat(timespec="seconds") if row["enabled"] else None,
        "last_job_id": row["last_job_id"],
        "last_result": row["last_result"],
    }


def _validate(data: dict) -> dict:
    out = {}
    if "type" in data:
        if data["type"] not in ("playlist", "podcast"):
            raise ValueError("type debe ser 'playlist' o 'podcast'")
        out["type"] = data["type"]
    if "source_id" in data:
        if not str(data["source_id"]).strip():
            raise ValueError("source_id requerido")
        out["source_id"] = str(data["source_id"]).strip()
    if "name" in data:
        if not str(data["name"]).strip():
            raise ValueError("name requerido")
        out["name"] = str(data["name"]).strip()[:200]
    if "interval_hours" in data:
        out["interval_hours"] = max(1, min(168, int(data["interval_hours"])))
    if "enabled" in data:
        out["enabled"] = int(bool(data["enabled"]))
    if "max_episodes" in data:
        out["max_episodes"] = max(1, min(100, int(data["max_episodes"])))
    if "media" in data:
        if data["media"] not in ("audio", "video"):
            raise ValueError("media debe ser 'audio' o 'video'")
        out["media"] = data["media"]
    return out


def list_schedules() -> list[dict]:
    return [_to_dict(r) for r in db.query("SELECT * FROM schedules ORDER BY name COLLATE NOCASE")]


def get(schedule_id: str) -> dict | None:
    row = db.query_one("SELECT * FROM schedules WHERE id=?", (schedule_id,))
    return _to_dict(row) if row else None


def create(data: dict, owner: str) -> dict:
    values = _validate({"enabled": True, "max_episodes": 5, "media": "audio", **data})
    for required in ("type", "source_id", "name", "interval_hours"):
        if required not in values:
            raise ValueError(f"{required} requerido")
    sid = uuid.uuid4().hex[:12]
    db.execute(
        "INSERT INTO schedules(id, type, source_id, name, interval_hours, enabled, max_episodes, media, owner) "
        "VALUES(?,?,?,?,?,?,?,?,?)",
        (sid, values["type"], values["source_id"], values["name"], values["interval_hours"],
         values["enabled"], values["max_episodes"], values["media"], owner),
    )
    return get(sid)


def update(schedule_id: str, data: dict) -> dict:
    if not get(schedule_id):
        raise KeyError(schedule_id)
    values = _validate({k: v for k, v in data.items() if k in _FIELDS and v is not None})
    if values:
        sets = ", ".join(f"{k}=?" for k in values)
        db.execute(f"UPDATE schedules SET {sets} WHERE id=?", (*values.values(), schedule_id))
    return get(schedule_id)


def delete(schedule_id: str) -> None:
    if not get(schedule_id):
        raise KeyError(schedule_id)
    db.execute("DELETE FROM schedules WHERE id=?", (schedule_id,))


def _owner_user(owner: str | None) -> User:
    for user in all_known_users():
        if user.id == owner:
            return user
    return ADMIN_USER if any(u.id == ADMIN_USER.id for u in all_known_users()) else DEFAULT_USER


def _pending_tracks(schedule: dict) -> list[jobs.Track]:
    from services.youtube_music import get_playlist, get_podcast_details

    known = jobs.known_video_ids(schedule["name"])
    if schedule["type"] == "podcast":
        podcast = get_podcast_details(schedule["source_id"])
        episodes = [e for e in podcast.get("episodes", []) if e.get("videoId")][: schedule["max_episodes"]]
        items = episodes
    else:
        items = get_playlist(schedule["source_id"], limit=10000)["tracks"]
    return [
        jobs.Track(t["videoId"], t.get("title") or t["videoId"], t.get("artist"))
        for t in items
        if t.get("videoId") and t["videoId"] not in known
    ]


def run_now(schedule_id: str) -> dict:
    """Lanza la sincronización inmediatamente. Devuelve el job creado."""
    schedule = get(schedule_id)
    if not schedule:
        raise KeyError(schedule_id)
    user = _owner_user(schedule["owner"])
    token = set_current_user(user)
    try:
        pending = _pending_tracks(schedule)
    finally:
        from services.users import reset_current_user

        reset_current_user(token)
    job = jobs.submit(
        schedule["name"], pending, job_type="sync",
        source={"type": "schedule", "schedule_id": schedule_id}, user=user.name, user_id=user.id,
        media=schedule["media"],
    )
    db.execute("UPDATE schedules SET last_run=?, last_job_id=? WHERE id=?", (db.now_iso(), job.id, schedule_id))
    if job.total == 0:
        db.execute("UPDATE schedules SET last_result=? WHERE id=?", ("Sin novedades", schedule_id))
    return {"job_id": job.id, "total": job.total}


def record_result(job) -> None:
    sid = job.source.get("schedule_id")
    if not sid:
        return
    summary = f"{job.status}: {job.success} nuevas, {job.skipped} existentes, {job.failed} fallidas"
    db.execute("UPDATE schedules SET last_result=? WHERE id=?", (summary, sid))


def _due() -> list[dict]:
    now = datetime.now(timezone.utc)
    due = []
    for s in list_schedules():
        if not s["enabled"] or s["id"] in _running:
            continue
        last = _parse(s["last_run"])
        if last is None or now - last >= timedelta(hours=s["interval_hours"]):
            due.append(s)
    return due


def tick() -> None:
    for schedule in _due():
        _running.add(schedule["id"])
        try:
            logger.info("Programación %s (%s): sincronizando", schedule["name"], schedule["type"])
            run_now(schedule["id"])
        except Exception as e:
            logger.warning("Programación %s falló: %s", schedule["name"], e)
            db.execute(
                "UPDATE schedules SET last_run=?, last_result=? WHERE id=?",
                (db.now_iso(), f"error: {str(e)[:200]}", schedule["id"]),
            )
        finally:
            _running.discard(schedule["id"])


def maintenance() -> None:
    """Tareas periódicas: copia de seguridad automática y limpieza de fiestas caducadas y de vídeos temporales."""
    from services import backups, party

    try:
        backups.maybe_auto_backup()
    except Exception:
        logger.exception("Copia de seguridad automática fallida")
    try:
        from services import video_cache

        video_cache.cleanup()
    except Exception:
        logger.exception("Limpieza de vídeos temporales fallida")
    try:
        removed = party.cleanup_expired()
        if removed:
            logger.info("Eliminadas %d fiestas caducadas", removed)
    except Exception:
        logger.exception("Limpieza de fiestas fallida")


def _loop() -> None:
    from services.auth import check_all_users

    last_cookie_check = 0.0
    last_maintenance = 0.0
    while not _stop.is_set():
        try:
            if time.time() - last_cookie_check >= COOKIE_CHECK_HOURS * 3600:
                last_cookie_check = time.time()
                check_all_users()
            if time.time() - last_maintenance >= MAINTENANCE_MINUTES * 60:
                last_maintenance = time.time()
                maintenance()
            tick()
        except Exception:
            logger.exception("Error en el planificador")
        _stop.wait(TICK_SECONDS)


def start() -> None:
    global _thread
    if _thread and _thread.is_alive():
        return
    _stop.clear()
    _thread = threading.Thread(target=_loop, daemon=True, name="scheduler")
    _thread.start()


def stop() -> None:
    _stop.set()
