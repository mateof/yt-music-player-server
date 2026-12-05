"""Administración del servidor: estado, actualizar yt-dlp, reinicio y copias de seguridad."""

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse
from starlette.datastructures import UploadFile

from security import content_disposition, require_admin
from services import activity, backups, status

router = APIRouter(prefix="/api/admin", tags=["admin"], dependencies=[Depends(require_admin)])


def _call(fn, *args):
    try:
        return fn(*args)
    except backups.BackupError as e:
        raise HTTPException(status_code=e.status, detail=e.detail)


@router.get("/status")
def server_status():
    return status.status()


@router.get("/activity")
def ytdlp_activity():
    """Operaciones de yt-dlp en curso (con progreso) y las últimas terminadas."""
    return activity.snapshot()


@router.post("/ytdlp/update", status_code=202)
def ytdlp_update():
    return status.start_ytdlp_update()


@router.get("/ytdlp/update")
def ytdlp_update_status():
    return status.ytdlp_update_status()


@router.get("/audit")
def audit_log(limit: int = 200, failures: bool = False):
    """Registro de seguridad: accesos fallidos, bloqueos, registros y acciones de administración."""
    from services import audit

    return {"entries": audit.recent(limit, failures)}


@router.post("/sessions/revoke")
def revoke_sessions():
    """Cierra todas las sesiones de passkey (de todos los usuarios)."""
    import db

    n = db.execute("DELETE FROM sessions").rowcount
    return {"success": True, "revoked": n}


@router.post("/security/unblock")
def unblock_ips():
    """Desbloquea las IP bloqueadas por intentos fallidos."""
    from services import hardening

    hardening.auth_guard.reset()
    return {"success": True}


@router.post("/security/admin-key")
def rotate_admin_key():
    """Genera una clave de administrador nueva (sustituye a API_TOKEN sin reiniciar).

    La anterior deja de valer al momento y se cierran las sesiones del admin. Si se pierde,
    cambiar API_TOKEN en el entorno y reiniciar la recupera."""
    from services import admin_key

    return {"success": True, "token": admin_key.rotate()}


@router.delete("/security/admin-key")
def restore_env_admin_key():
    """Deja de usar la clave generada y vuelve a API_TOKEN del entorno."""
    from services import admin_key

    if not admin_key.restore_env():
        raise HTTPException(status_code=409, detail="No hay API_TOKEN en el entorno: la API quedaría abierta")
    return {"success": True}


@router.post("/restart", status_code=202)
def restart():
    status.schedule_restart()
    return {"success": True, "message": "Reiniciando el servidor…"}


# ---------- copias de seguridad ----------


@router.get("/backups")
def list_backups():
    return backups.list_backups()


@router.post("/backups", status_code=201)
def create_backup():
    return backups.create_backup()


@router.post("/backups/restore")
async def restore_upload(request: Request):
    """Sube un .zip de copia (multipart, cualquier nombre de campo) y lo deja preparado."""
    form = await request.form()
    upload = next((v for v in form.values() if isinstance(v, UploadFile)), None)
    if upload is None:
        raise HTTPException(status_code=400, detail="Adjunta el fichero .zip de la copia")
    from fastapi.concurrency import run_in_threadpool

    try:
        return await run_in_threadpool(backups.prepare_restore_upload, upload.file)
    except backups.BackupError as e:
        raise HTTPException(status_code=e.status, detail=e.detail)
    finally:
        await upload.close()


@router.delete("/backups/restore")
def cancel_restore():
    return {"success": backups.cancel_restore()}


@router.get("/backups/{name}")
def download_backup(name: str):
    path = _call(backups.path_of, name)
    return FileResponse(path, media_type="application/zip",
                        headers={"Content-Disposition": content_disposition(path.name)})


@router.delete("/backups/{name}")
def delete_backup(name: str):
    _call(backups.delete_backup, name)
    return {"success": True}


@router.post("/backups/{name}/restore")
def restore_backup(name: str):
    return _call(lambda: backups.prepare_restore(backups.path_of(name)))
