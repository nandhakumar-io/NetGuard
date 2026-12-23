"""MSP Network Admin API for retention policies and archive jobs."""
import datetime
import logging
import uuid
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse
from kombu.exceptions import OperationalError
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.deps import require_roles
from app.models.archive_job import ArchiveJob
from app.models.user import User, UserRole
from app.schemas.retention import RetentionPolicyUpdate
from app.services import retention_archive_service

router = APIRouter(prefix="/retention", tags=["retention"])
logger = logging.getLogger(__name__)

_network_admin = require_roles(UserRole.NETWORK_ADMIN)


def _msp_admin_only(user: User = Depends(_network_admin)) -> User:
    if not user.is_msp_staff:
        raise HTTPException(status_code=403, detail="Retention settings are only available to MSP staff")
    return user


def _archive_file(job: ArchiveJob) -> Path | None:
    if not job.file_path:
        return None
    path = Path(job.file_path).resolve()
    archive_root = retention_archive_service.archive_dir().resolve()
    try:
        path.relative_to(archive_root)
    except ValueError:
        return None
    return path


def _serialize_job(job: ArchiveJob) -> dict:
    archive = _archive_file(job)
    return {
        "id": str(job.id),
        "kind": job.kind,
        "status": job.status,
        "started_at": job.started_at,
        "completed_at": job.completed_at,
        "duration_seconds": job.duration_seconds,
        "triggered_by": job.triggered_by,
        "item_count": job.item_count,
        "size_bytes": job.size_bytes,
        "file_name": archive.name if archive else None,
        "storage_location": str(archive) if archive else None,
        "downloadable": bool(archive and archive.is_file()),
        "offsite_results": (
            retention_archive_service._load_offsite(job) if job.offsite_results else None
        ),
        "error_message": job.error_message,
    }


@router.get("/policies")
def list_policies(
    db: Session = Depends(get_db),
    _current_user: User = Depends(_msp_admin_only),
):
    policies = [
        retention_archive_service.get_policy(db, kind)
        for kind in retention_archive_service.KINDS
    ]
    return {
        "policies": [
            retention_archive_service.serialize_policy(db, policy)
            for policy in policies
        ]
    }


@router.put("/policies/{kind}")
def update_policy(
    kind: str,
    payload: RetentionPolicyUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(_msp_admin_only),
):
    try:
        policy = retention_archive_service.update_policy(
            db,
            kind,
            payload.model_dump(exclude_unset=True),
            current_user.email,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return retention_archive_service.serialize_policy(db, policy)


@router.post("/policies/{kind}/run", status_code=202)
def run_policy(
    kind: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(_msp_admin_only),
):
    try:
        job = retention_archive_service.create_job(db, kind, current_user.email)
    except retention_archive_service.JobAlreadyRunningError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    from app.tasks import run_retention_job_task

    try:
        run_retention_job_task.delay(str(job.id))
    except OperationalError as exc:
        logger.exception("Could not queue retention job %s", job.id)
        job.status = "failed"
        job.completed_at = datetime.datetime.now(datetime.timezone.utc)
        job.error_message = "Could not queue the retention job."
        policy = retention_archive_service.get_policy(db, kind)
        policy.last_run_status = "failed"
        policy.last_error = job.error_message
        db.commit()
        raise HTTPException(status_code=503, detail=job.error_message) from exc
    return {"id": str(job.id), "status": job.status}


@router.get("/jobs")
def list_jobs(
    limit: int = Query(100, ge=1, le=500),
    db: Session = Depends(get_db),
    _current_user: User = Depends(_msp_admin_only),
):
    jobs = (
        db.query(ArchiveJob)
        .order_by(ArchiveJob.started_at.desc())
        .limit(limit)
        .all()
    )
    return [_serialize_job(job) for job in jobs]


@router.get("/jobs/{job_id}/download")
def download_job(
    job_id: uuid.UUID,
    db: Session = Depends(get_db),
    _current_user: User = Depends(_msp_admin_only),
):
    job = db.get(ArchiveJob, job_id)
    archive = _archive_file(job) if job else None
    if not archive or not archive.is_file():
        raise HTTPException(status_code=404, detail="Archive not found")
    return FileResponse(archive, filename=archive.name)


@router.delete("/jobs/{job_id}", status_code=204)
def delete_job(
    job_id: uuid.UUID,
    db: Session = Depends(get_db),
    _current_user: User = Depends(_msp_admin_only),
):
    job = db.get(ArchiveJob, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Archive job not found")
    if job.status == "running":
        raise HTTPException(status_code=409, detail="A running archive job cannot be deleted")
    archive = _archive_file(job)
    if job.file_path and archive is None:
        raise HTTPException(status_code=400, detail="Archive path is outside the retention archive directory")
    retention_archive_service.delete_job(db, job)
