"""Administración: usuarios, programaciones y ajustes del servidor."""

from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from security import require_admin
from services import invites, limits, notify, schedules, sponsorblock, users

router = APIRouter(tags=["admin"])
admin_only = [Depends(require_admin)]


# ---------- usuarios ----------


class CreateUserBody(BaseModel):
    name: str = Field(..., min_length=1, max_length=50)
    is_admin: bool = False


@router.get("/api/users", dependencies=admin_only)
def list_users():
    out = []
    for u in users.list_users():
        builtin_admin = u["builtin"] or u["is_admin"]
        out.append({**u, "usage": limits.usage(u["id"]),
                    "limits": None if builtin_admin else {**limits.defaults(), **limits.overrides(u["id"])},
                    "limit_overrides": {} if builtin_admin else limits.overrides(u["id"])})
    return {"users": out, "multi_user_available": users.config.API_TOKEN != "",
            "registration": invites.mode(), "limit_defaults": limits.defaults()}


# ---------- límites ----------


class LimitsBody(BaseModel):
    active_jobs: Optional[int] = Field(None, ge=0)
    tracks_day: Optional[int] = Field(None, ge=0)
    gb_month: Optional[int] = Field(None, ge=0)


@router.put("/api/limits", dependencies=admin_only)
def put_limit_defaults(body: LimitsBody):
    """Límites por defecto de los usuarios que no son administradores (0 = sin límite)."""
    return limits.save_defaults(body.model_dump(exclude_none=True))


@router.put("/api/users/{user_id}/limits", dependencies=admin_only)
def put_user_limits(user_id: str, body: dict):
    """Cambia los límites de un usuario; un campo a null vuelve al valor por defecto."""
    if not users.user_by_id(user_id) or user_id in (users.ADMIN_ID, users.DEFAULT_ID):
        raise HTTPException(status_code=404, detail="Usuario no encontrado")
    try:
        return {"overrides": limits.save_overrides(user_id, {k: body.get(k) for k in limits.DEFAULTS if k in body})}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


# ---------- registro e invitaciones ----------


class RegistrationBody(BaseModel):
    mode: Literal["invite", "open"]


@router.put("/api/settings/registration", dependencies=admin_only)
def put_registration(body: RegistrationBody):
    return {"mode": invites.set_mode(body.mode)}


class InviteBody(BaseModel):
    note: str = Field("", max_length=80)
    days: int = Field(7, ge=1, le=invites.MAX_DAYS)
    max_uses: int = Field(1, ge=0, le=1000)


@router.get("/api/invites", dependencies=admin_only)
def list_invites():
    return {"invites": invites.list_all(), "mode": invites.mode(), "available": invites.available()}


@router.post("/api/invites", dependencies=admin_only, status_code=201)
def create_invite(body: InviteBody):
    """El código solo se devuelve ahora: la app arma con él el enlace y el QR."""
    try:
        invite, code = invites.create(body.note, body.days, body.max_uses, users.current_user().id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"invite": invite, "code": code}


@router.post("/api/invites/{invite_id}/revoke", dependencies=admin_only)
def revoke_invite(invite_id: str):
    try:
        invites.revoke(invite_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="Invitación no encontrada")
    return {"success": True}


@router.delete("/api/invites/{invite_id}", dependencies=admin_only)
def delete_invite(invite_id: str):
    try:
        invites.delete(invite_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="Invitación no encontrada")
    return {"success": True}


@router.post("/api/users", dependencies=admin_only, status_code=201)
def create_user(body: CreateUserBody):
    try:
        user, token = users.create_user(body.name, body.is_admin)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"user": user, "token": token}


@router.post("/api/users/{user_id}/token", dependencies=admin_only)
def regenerate_token(user_id: str):
    try:
        return {"token": users.regenerate_token(user_id)}
    except KeyError:
        raise HTTPException(status_code=404, detail="Usuario no encontrado")


@router.delete("/api/users/{user_id}", dependencies=admin_only)
def delete_user(user_id: str):
    if user_id == users.current_user().id:
        raise HTTPException(status_code=400, detail="No puedes borrar tu propio usuario")
    try:
        users.delete_user(user_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="Usuario no encontrado")
    return {"success": True}


# ---------- programaciones ----------


class ScheduleBody(BaseModel):
    type: Literal["playlist", "podcast"]
    source_id: str = Field(..., min_length=1, max_length=200)
    name: str = Field(..., min_length=1, max_length=200)
    interval_hours: int = Field(24, ge=1, le=168)
    enabled: bool = True
    max_episodes: int = Field(5, ge=1, le=100)
    media: Literal["audio", "video"] = "audio"


class SchedulePatch(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=200)
    interval_hours: Optional[int] = Field(None, ge=1, le=168)
    enabled: Optional[bool] = None
    max_episodes: Optional[int] = Field(None, ge=1, le=100)
    source_id: Optional[str] = Field(None, min_length=1, max_length=200)
    media: Optional[Literal["audio", "video"]] = None


@router.get("/api/schedules", dependencies=admin_only)
def list_schedules():
    return {"schedules": schedules.list_schedules()}


@router.post("/api/schedules", dependencies=admin_only, status_code=201)
def create_schedule(body: ScheduleBody):
    try:
        return schedules.create(body.model_dump(), owner=users.current_user().id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.patch("/api/schedules/{schedule_id}", dependencies=admin_only)
def update_schedule(schedule_id: str, body: SchedulePatch):
    try:
        return schedules.update(schedule_id, body.model_dump(exclude_none=True))
    except KeyError:
        raise HTTPException(status_code=404, detail="Programación no encontrada")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.delete("/api/schedules/{schedule_id}", dependencies=admin_only)
def delete_schedule(schedule_id: str):
    try:
        schedules.delete(schedule_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="Programación no encontrada")
    return {"success": True}


@router.post("/api/schedules/{schedule_id}/run", dependencies=admin_only, status_code=202)
def run_schedule(schedule_id: str):
    try:
        return schedules.run_now(schedule_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="Programación no encontrada")


# ---------- notificaciones ----------


class NotificationsBody(BaseModel):
    ntfy_url: Optional[str] = Field(None, max_length=500)
    ntfy_topic: Optional[str] = Field(None, max_length=200)
    telegram_chat_id: Optional[str] = Field(None, max_length=100)
    telegram_bot_token: Optional[str] = Field(None, max_length=200)
    on_job_finished: Optional[bool] = None
    on_cookies_expired: Optional[bool] = None


@router.get("/api/settings/notifications", dependencies=admin_only)
def get_notifications():
    return notify.get_settings()


@router.put("/api/settings/notifications", dependencies=admin_only)
def put_notifications(body: NotificationsBody):
    try:
        return notify.save_settings(body.model_dump(exclude_none=True))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/api/settings/notifications/test", dependencies=admin_only)
def test_notifications():
    results = notify.send("Prueba de YT Music Player", "Las notificaciones funcionan correctamente.")
    if not results:
        return {"success": False, "message": "No hay ningún canal configurado"}
    failed = [k for k, ok in results.items() if not ok]
    if failed:
        return {"success": False, "message": f"Falló: {', '.join(failed)}", "results": results}
    return {"success": True, "message": f"Enviado a: {', '.join(results)}", "results": results}


# ---------- ajustes del servidor ----------


class ServerSettingsBody(BaseModel):
    sponsorblock_downloads: Optional[bool] = None
    default_country: Optional[str] = Field(None, min_length=2, max_length=2)
    write_m3u: Optional[bool] = None
    download_format: Optional[str] = Field(None, max_length=8)
    download_bitrate: Optional[int] = Field(None, ge=32, le=512)
    parallel_downloads: Optional[int] = Field(None, ge=1, le=8)
    download_video_height: Optional[int] = Field(None, ge=144, le=2160)
    stream_format: Optional[str] = Field(None, max_length=8)
    stream_premium: Optional[bool] = None
    premium_own: Optional[bool] = None


class RecognizeSettingsBody(BaseModel):
    api_key: str = Field("", max_length=64)


@router.get("/api/settings/recognize", dependencies=admin_only)
def get_recognize_settings():
    from services import recognize

    return recognize.key_settings()


@router.put("/api/settings/recognize", dependencies=admin_only)
def put_recognize_settings(body: RecognizeSettingsBody):
    from services import recognize

    try:
        return recognize.save_key(body.api_key)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/api/settings/server")
def get_server_settings():
    out = sponsorblock.server_settings()
    if not users.current_user().is_admin:
        # Quién comparte su Premium no es cosa de los demás usuarios
        out = {**out, "stream_premium_user": None}
    return out


@router.get("/api/settings/premium", dependencies=admin_only)
def get_premium_status(refresh: bool = False):
    """Si la cuenta de YouTube Music conectada (la del administrador) tiene Premium: la app solo
    ofrece el audio en alta calidad si es así. Se comprueba como mucho una vez al día."""
    from services import premium
    from services.users import current_user

    user = current_user()
    status = premium.check(user, force=refresh)
    s = sponsorblock.server_settings()
    return {**status, "enabled": bool(s["stream_premium"]), "mine": s["stream_premium_user"] == user.id}


@router.put("/api/settings/server", dependencies=admin_only)
def put_server_settings(body: ServerSettingsBody):
    try:
        return sponsorblock.save_server_settings(body.model_dump(exclude_none=True))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
