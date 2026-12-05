"""Estado de las descargas en segundo plano."""

from fastapi import APIRouter, HTTPException

from services import jobs
from services.users import current_user

router = APIRouter(prefix="/api/jobs", tags=["jobs"])


def _visible(job: dict | None) -> bool:
    """Cada uno ve las suyas (por id; las anteriores a la 1.4.22, por nombre). Sin dueño: solo admins."""
    user = current_user()
    if job is None:
        return False
    if user.is_admin:
        return True
    if job.get("user_id"):
        return job["user_id"] == user.id
    return job.get("user") is not None and job.get("user") == user.name


@router.get("")
def list_jobs():
    return {"jobs": [j for j in jobs.list_jobs() if _visible(j)]}


@router.get("/{job_id}")
def get_job(job_id: str):
    job = jobs.get(job_id)
    if not _visible(job):
        raise HTTPException(status_code=404, detail="Descarga no encontrada")
    return job


@router.delete("/{job_id}")
def cancel_job(job_id: str):
    if not _visible(jobs.get(job_id)):
        raise HTTPException(status_code=404, detail="Descarga no encontrada")
    return {"success": jobs.cancel(job_id)}
