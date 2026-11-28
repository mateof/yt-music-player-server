"""Estado de las descargas en segundo plano."""

from fastapi import APIRouter, HTTPException

from services import jobs

router = APIRouter(prefix="/api/jobs", tags=["jobs"])


@router.get("")
def list_jobs():
    return {"jobs": jobs.list_jobs()}


@router.get("/{job_id}")
def get_job(job_id: str):
    job = jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Descarga no encontrada")
    return job


@router.delete("/{job_id}")
def cancel_job(job_id: str):
    if jobs.get(job_id) is None:
        raise HTTPException(status_code=404, detail="Descarga no encontrada")
    return {"success": jobs.cancel(job_id)}
