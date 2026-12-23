"""Retention & archival for device metrics and terminal session recordings.

Two data kinds, each with one RetentionPolicy row (see
app.models.retention_policy) and a history of ArchiveJob rows (see
app.models.archive_job):

* ``device_metrics`` -- the VictoriaMetrics time series (SNMP / gNMI /
  wireless AP / cloud) that back the Health Dashboard. VictoriaMetrics
  enforces its own live retention via ``-retentionPeriod`` (a process flag,
  not something the app can change at runtime, and its delete API removes
  whole series rather than a time range), so the app's job here is the
  part VictoriaMetrics cannot do: **export each closed time window to a
  compressed archive before it ages out of the TSDB**, keep those archives
  locally for ``retention_days``, and optionally push each one to the same
  off-site destinations database backups use (S3 / Azure Blob / SFTP). The
  archive is VictoriaMetrics' native JSON-lines export, so it can be
  restored through ``/api/v1/import``.

* ``terminal_recordings`` -- privileged session transcripts. Per policy:
  compress finished recordings in place (gzip or zip), bundle not-yet-
  archived recordings plus a manifest into one archive and push it
  off-site, and delete recordings older than ``retention_days`` -- never
  one that has no off-site copy yet while remote archiving is on and
  ``require_archive_before_purge`` is set.

Everything destructive is opt-in (``purge_enabled`` defaults off), and an
off-site failure never turns a good local archive into a failed run -- it
is recorded in ``offsite_results`` and notified, same posture as
app.services.backup_service. Uploads reuse
app.services.backup_destination_service unchanged.
"""
from __future__ import annotations

import datetime
import gzip
import io
import json
import logging
import os
import tarfile
import uuid
import zipfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from sqlalchemy import case, func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core import vm_client
from app.core.config import settings
from app.models.archive_job import ArchiveJob
from app.models.backup_destination import BackupDestination
from app.models.retention_policy import RetentionPolicy
from app.models.terminal_session_recording import TerminalSessionRecording
from app.services import (
    audit_service,
    backup_destination_service,
    notification_service,
    session_recording_service,
)

logger = logging.getLogger(__name__)

KIND_DEVICE_METRICS = "device_metrics"
KIND_TERMINAL_RECORDINGS = "terminal_recordings"
KINDS = (KIND_DEVICE_METRICS, KIND_TERMINAL_RECORDINGS)

COMPRESSION_FORMATS = ("gzip", "zip")
FREQUENCIES = ("daily", "weekly", "interval")

# A running job older than this is assumed dead (worker killed mid-run).
_STUCK_JOB_AFTER = datetime.timedelta(hours=3)
# A recording with no ended_at this old is an orphan from a crashed
# session, not a live one -- safe to compress/purge.
_STALE_OPEN_SESSION = datetime.timedelta(hours=48)
_MAX_RECORDINGS_PER_RUN = 5000
_COPY_CHUNK = 1024 * 1024


class RetentionError(Exception):
    """A run could not proceed (bad config, unknown kind, ...)."""


class JobAlreadyRunningError(RetentionError):
    """An archive job of this kind is already running."""


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def _aware(ts: datetime.datetime | None) -> datetime.datetime | None:
    if ts is None:
        return None
    return ts if ts.tzinfo is not None else ts.replace(tzinfo=datetime.timezone.utc)


def archive_dir() -> Path:
    path = Path(settings.ARCHIVE_STORAGE_DIR)
    path.mkdir(parents=True, exist_ok=True)
    return path


def _check_kind(kind: str) -> None:
    if kind not in KINDS:
        raise ValueError(f"Unknown retention kind: {kind}")


def _safe_notify(event: str, message: str, severity: str) -> None:
    # Archival runs in the background; a notifier hiccup must never turn a
    # finished run into a crashed one.
    try:
        notification_service.notify(event=event, message=message[:500], severity=severity)
    except Exception:  # noqa: BLE001
        logger.warning("Could not send notification %r", event, exc_info=True)


def _safe_audit(db: Session, **kwargs: Any) -> None:
    try:
        audit_service.record_event(db, **kwargs)
    except Exception:  # noqa: BLE001
        db.rollback()
        logger.warning("Could not record audit event %r", kwargs.get("action"), exc_info=True)


# ---------------------------------------------------------------------------
# Compression
# ---------------------------------------------------------------------------
def archive_suffix(fmt: str, *, bundle: bool) -> str:
    """File suffix for an archive: single JSONL streams are `.jsonl.gz` /
    `.zip`; multi-file bundles are `.tar.gz` / `.zip`."""
    if fmt == "zip":
        return ".zip"
    return ".tar.gz" if bundle else ".jsonl.gz"


def media_type_for(path: str | Path) -> str:
    return "application/zip" if str(path).endswith(".zip") else "application/gzip"


@contextmanager
def compressed_writer(dest: Path, fmt: str, arcname: str) -> Iterator[Any]:
    """Yields a binary writer whose bytes land compressed in `dest`
    (gzip, or a single-member zip named `arcname`). Written to `dest` +
    `.part` and renamed on success, so a crash or exception never leaves a
    truncated archive under the real name. The caller streams straight
    into it -- no uncompressed temp file."""
    if fmt not in COMPRESSION_FORMATS:
        raise ValueError(f"Unsupported compression format: {fmt}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    try:
        if fmt == "gzip":
            with gzip.open(part, "wb", compresslevel=6) as fh:
                yield fh
        else:
            with zipfile.ZipFile(part, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6, allowZip64=True) as zf:
                with zf.open(arcname, "w", force_zip64=True) as fh:
                    yield fh
        os.chmod(part, 0o600)  # transcripts/metrics can be sensitive
        os.replace(part, dest)
    except BaseException:
        part.unlink(missing_ok=True)
        raise


def compress_file(src: Path, dest: Path, fmt: str) -> int:
    """Compresses `src` into `dest` (see compressed_writer) and returns the
    compressed size. `src` is left in place -- the caller deletes it once
    it has recorded the new location."""
    with open(src, "rb") as fin, compressed_writer(dest, fmt, src.name) as fout:
        while True:
            chunk = fin.read(_COPY_CHUNK)
            if not chunk:
                break
            fout.write(chunk)
    return dest.stat().st_size


def build_bundle(dest: Path, fmt: str, members: list[tuple[str, Path]], extras: dict[str, bytes]) -> int:
    """Writes `members` ((name inside archive, file on disk)) plus in-memory
    `extras` (e.g. manifest.json) into one `.tar.gz` (gzip) or `.zip`
    archive at `dest`. Returns the total size of the member payloads."""
    if fmt not in COMPRESSION_FORMATS:
        raise ValueError(f"Unsupported compression format: {fmt}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    payload = 0
    try:
        if fmt == "gzip":
            with tarfile.open(part, "w:gz", compresslevel=6) as tar:
                for arcname, path in members:
                    tar.add(path, arcname=arcname, recursive=False)
                    payload += path.stat().st_size
                for name, data in extras.items():
                    info = tarfile.TarInfo(name)
                    info.size = len(data)
                    info.mtime = int(_now().timestamp())
                    tar.addfile(info, io.BytesIO(data))
        else:
            with zipfile.ZipFile(part, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6, allowZip64=True) as zf:
                for arcname, path in members:
                    zf.write(path, arcname)
                    payload += path.stat().st_size
                for name, data in extras.items():
                    zf.writestr(name, data)
        os.chmod(part, 0o600)
        os.replace(part, dest)
    except BaseException:
        part.unlink(missing_ok=True)
        raise
    return payload


# ---------------------------------------------------------------------------
# Policy storage
# ---------------------------------------------------------------------------
def _defaults(kind: str) -> dict[str, Any]:
    base: dict[str, Any] = {
        "enabled": False,
        "frequency": "daily",
        "hour_utc": 2,
        "interval_hours": 24,
        "day_of_week": 0,
        "compression": "gzip",
        "compress_local": True,
        "compress_after_days": 7,
        "archive_enabled": False,
        "destination_ids": None,
        "purge_enabled": False,
        "retention_days": 90,
        "require_archive_before_purge": True,
    }
    if kind == KIND_TERMINAL_RECORDINGS:
        base["hour_utc"] = 4
        base["retention_days"] = int(settings.TERMINAL_RECORDING_RETENTION_DAYS)
    return base


def get_policy(db: Session, kind: str) -> RetentionPolicy:
    """Returns the policy row for `kind`, creating it with defaults (all
    destructive switches off) on first access."""
    _check_kind(kind)
    policy = db.query(RetentionPolicy).filter(RetentionPolicy.kind == kind).first()
    if policy is not None:
        return policy
    policy = RetentionPolicy(id=uuid.uuid4(), kind=kind, **_defaults(kind))
    db.add(policy)
    try:
        db.commit()
    except IntegrityError:  # another process created it first
        db.rollback()
        policy = db.query(RetentionPolicy).filter(RetentionPolicy.kind == kind).one()
    else:
        db.refresh(policy)
    return policy


def policy_destination_ids(policy: RetentionPolicy) -> list[str] | None:
    """None = every enabled destination; a list = just those."""
    if not policy.destination_ids:
        return None
    try:
        value = json.loads(policy.destination_ids)
    except (ValueError, TypeError):
        return None
    return [str(v) for v in value] if isinstance(value, list) and value else None


def _int_between(name: str, lo: int, hi: int):
    def check(value: Any) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
            raise ValueError(f"{name} must be an integer between {lo} and {hi}")
        return value

    return check


def _boolean(name: str):
    def check(value: Any) -> bool:
        if not isinstance(value, bool):
            raise ValueError(f"{name} must be a boolean")
        return value

    return check


def _one_of(name: str, allowed: tuple[str, ...]):
    def check(value: Any) -> str:
        if value not in allowed:
            raise ValueError(f"{name} must be one of {allowed}")
        return value

    return check


_VALIDATORS = {
    "enabled": _boolean("enabled"),
    "frequency": _one_of("frequency", FREQUENCIES),
    "hour_utc": _int_between("hour_utc", 0, 23),
    "interval_hours": _int_between("interval_hours", 1, 720),
    "day_of_week": _int_between("day_of_week", 0, 6),
    "compression": _one_of("compression", COMPRESSION_FORMATS),
    "compress_local": _boolean("compress_local"),
    "compress_after_days": _int_between("compress_after_days", 0, 3650),
    "archive_enabled": _boolean("archive_enabled"),
    "purge_enabled": _boolean("purge_enabled"),
    "retention_days": _int_between("retention_days", 1, 3650),
    "require_archive_before_purge": _boolean("require_archive_before_purge"),
}


def update_policy(db: Session, kind: str, updates: dict[str, Any], actor: str | None) -> RetentionPolicy:
    """Applies validated `updates` (only keys present are touched).
    `destination_ids` may be None/[] (= every enabled destination) or a
    list of destination UUIDs. Raises ValueError on any invalid value."""
    policy = get_policy(db, kind)
    for key, value in updates.items():
        if key == "destination_ids":
            if value in (None, []):
                policy.destination_ids = None
            else:
                if not isinstance(value, list):
                    raise ValueError("destination_ids must be a list of destination ids")
                try:
                    cleaned = [str(uuid.UUID(str(v))) for v in value]
                except ValueError as exc:
                    raise ValueError("destination_ids must be valid destination ids") from exc
                policy.destination_ids = json.dumps(sorted(set(cleaned)))
        elif key in _VALIDATORS:
            setattr(policy, key, _VALIDATORS[key](value))
        # unknown keys (including last_run_*/last_exported_until) are ignored: callers can't forge state
    policy.updated_by = actor
    db.commit()
    db.refresh(policy)
    return policy


# ---------------------------------------------------------------------------
# Scheduling
# ---------------------------------------------------------------------------
def _latest_slot(policy: RetentionPolicy, now: datetime.datetime) -> datetime.datetime:
    """Most recent scheduled slot at or before `now` (daily/weekly)."""
    slot = now.replace(hour=policy.hour_utc, minute=0, second=0, microsecond=0)
    if policy.frequency == "weekly":
        slot -= datetime.timedelta(days=(slot.weekday() - policy.day_of_week) % 7)
        if slot > now:
            slot -= datetime.timedelta(days=7)
    elif slot > now:
        slot -= datetime.timedelta(days=1)
    return slot


def is_due(policy: RetentionPolicy, now: datetime.datetime | None = None) -> bool:
    """True when the scheduled sweep should start a run for this policy.
    A newly-enabled policy with no previous run is due immediately."""
    if not policy.enabled:
        return False
    now = now or _now()
    last = _aware(policy.last_run_at)
    if policy.frequency == "interval":
        return last is None or now - last >= datetime.timedelta(hours=policy.interval_hours)
    return last is None or last < _latest_slot(policy, now)


def next_run_at(policy: RetentionPolicy, now: datetime.datetime | None = None) -> datetime.datetime | None:
    if not policy.enabled:
        return None
    now = now or _now()
    if is_due(policy, now):
        return now
    last = _aware(policy.last_run_at)
    if policy.frequency == "interval":
        return (last or now) + datetime.timedelta(hours=policy.interval_hours)
    slot = _latest_slot(policy, now)
    return slot + datetime.timedelta(days=7 if policy.frequency == "weekly" else 1)


# ---------------------------------------------------------------------------
# Job lifecycle
# ---------------------------------------------------------------------------
def reconcile_stuck_jobs(db: Session) -> None:
    """Marks `running` jobs that have outlived any plausible run as failed
    (worker killed mid-run), so one dead job can't block the kind forever."""
    cutoff = _now() - _STUCK_JOB_AFTER
    changed = False
    for job in db.query(ArchiveJob).filter(ArchiveJob.status == "running").all():
        started = _aware(job.started_at)
        if started is not None and started < cutoff:
            job.status = "failed"
            job.error_message = "Run did not finish (worker likely restarted or crashed mid-run)."
            job.completed_at = _now()
            changed = True
    if changed:
        db.commit()


def create_job(db: Session, kind: str, triggered_by: str) -> ArchiveJob:
    """Registers a `running` job and stamps the policy's last_run_at (so a
    long run can't be re-triggered by the next sweep tick). Raises
    JobAlreadyRunningError if this kind already has a live run."""
    _check_kind(kind)
    reconcile_stuck_jobs(db)
    if db.query(ArchiveJob).filter(ArchiveJob.kind == kind, ArchiveJob.status == "running").first():
        raise JobAlreadyRunningError(f"A {kind.replace('_', ' ')} archive run is already in progress.")
    policy = get_policy(db, kind)
    job = ArchiveJob(
        id=uuid.uuid4(), kind=kind, status="running", triggered_by=triggered_by,
        started_at=_now(), compression=policy.compression,
    )
    policy.last_run_at = job.started_at
    db.add(job)
    db.commit()
    db.refresh(job)
    return job


def _finish_job(db: Session, policy: RetentionPolicy, job: ArchiveJob, *, error: str | None = None) -> None:
    now = _now()
    started = _aware(job.started_at) or now
    job.status = "failed" if error else "completed"
    job.error_message = error
    job.completed_at = now
    job.duration_seconds = int((now - started).total_seconds())
    policy.last_run_status = job.status
    policy.last_error = error
    db.commit()

    actor = job.triggered_by or "system"
    label = "Device Metrics" if job.kind == KIND_DEVICE_METRICS else "Terminal Recordings"
    if error:
        logger.warning("%s archive run failed: %s", label, error)
        _safe_audit(
            db, actor=actor, action=f"{label} Archive Failed", result="Failed", detail=error[:500],
        )
        _safe_notify(f"{label} Archive Failed", error, "critical")
        _safe_alert(
            db,
            severity="critical",
            category=f"{label} Archive Failed",
            message=f"{label} archive run failed: {error[:400]}",
        )
        return

    offsite = _load_offsite(job)
    failed = [r for r in offsite if r.get("status") == "failed"]
    detail = (
        f"items={job.item_count or 0} size={job.size_bytes or 0}B compressed={job.compressed_count or 0} "
        f"purged={job.purged_count or 0}"
    )
    if offsite:
        detail += f"; off-site {len(offsite) - len(failed)}/{len(offsite)} ok"
    _safe_audit(
        db, actor=actor, action=f"{label} Archive Run",
        result="Success" if not failed else "Partial Failure", detail=detail,
    )
    if failed:
        err_summary = "; ".join(f"{r.get('name')}: {r.get('error') or 'upload failed'}" for r in failed[:3])
        _safe_alert(
            db,
            severity="critical",
            category=f"{label} Archive Failed",
            message=f"{label} off-site archive failed for {len(failed)}/{len(offsite)} destination(s): {err_summary[:350]}",
        )
    else:
        _safe_resolve_alert(db, category=f"{label} Archive Failed", note=f"{label} archive run completed cleanly.")


def _safe_alert(db: Session, *, severity: str, category: str, message: str) -> None:
    try:
        from app.models.alert import AlertSource
        from app.services import alert_service

        alert_service.raise_alert(
            db,
            device_id=None,
            severity=severity,
            source=AlertSource.PROTOCOL_FAILURE,
            category=category,
            message=message,
        )
    except Exception:  # noqa: BLE001
        logger.warning("Failed to raise archive alert (%s)", category, exc_info=True)


def _safe_resolve_alert(db: Session, *, category: str, note: str) -> None:
    try:
        from app.services import alert_service

        alert_service.auto_resolve(db, device_id=None, category=category, note=note)
    except Exception:  # noqa: BLE001
        logger.warning("Failed to auto-resolve archive alert (%s)", category, exc_info=True)


def _load_offsite(job: ArchiveJob) -> list[dict]:
    if not job.offsite_results:
        return []
    try:
        data = json.loads(job.offsite_results)
    except (ValueError, TypeError):
        return []
    return data if isinstance(data, list) else []


def offsite_succeeded(job: ArchiveJob) -> bool:
    return any(r.get("status") == "success" for r in _load_offsite(job))


def execute_job(db: Session, job_id: uuid.UUID | str) -> ArchiveJob:
    """Runs the job previously registered by create_job. Never raises for
    a run failure -- it lands on the row as status="failed"."""
    job = db.get(ArchiveJob, uuid.UUID(str(job_id)))
    if job is None:
        raise RetentionError(f"Archive job {job_id} not found")
    policy = get_policy(db, job.kind)
    try:
        if job.kind == KIND_DEVICE_METRICS:
            error = _run_device_metrics(db, policy, job)
        else:
            error = _run_terminal_recordings(db, policy, job)
        _finish_job(db, policy, job, error=error)
    except Exception as exc:  # noqa: BLE001 - anything else must still resolve the job
        logger.exception("Unexpected error during %s archive run", job.kind)
        db.rollback()
        job = db.get(ArchiveJob, job.id)
        policy = get_policy(db, job.kind)
        _finish_job(db, policy, job, error=f"Unexpected error: {exc}")
    db.refresh(job)
    return job


def run_policy_now(db: Session, kind: str, triggered_by: str) -> ArchiveJob:
    """Register and execute synchronously (used by the scheduled sweep)."""
    job = create_job(db, kind, triggered_by)
    return execute_job(db, job.id)


def run_due_policies(db: Session, now: datetime.datetime | None = None) -> dict[str, str]:
    """Scheduled-sweep entry point: runs every enabled policy whose
    schedule says it is due. Returns {kind: job status}."""
    results: dict[str, str] = {}
    for kind in KINDS:
        if not is_due(get_policy(db, kind), now):
            continue
        try:
            results[kind] = run_policy_now(db, kind, "system").status
        except JobAlreadyRunningError:
            continue
    return results


# ---------------------------------------------------------------------------
# Off-site push
# ---------------------------------------------------------------------------
def resolve_destinations(db: Session, policy: RetentionPolicy) -> list[BackupDestination]:
    query = db.query(BackupDestination).filter(BackupDestination.enabled.is_(True))
    ids = policy_destination_ids(policy)
    if ids is not None:
        parsed = []
        for raw in ids:
            try:
                parsed.append(uuid.UUID(raw))
            except ValueError:
                continue
        query = query.filter(BackupDestination.id.in_(parsed))
    return query.all()


def _push(db: Session, policy: RetentionPolicy, path: Path, label: str) -> tuple[list[dict], bool]:
    """Uploads `path` to every destination the policy targets. Returns
    (per-destination results, whether at least one upload succeeded).
    Never raises."""
    destinations = resolve_destinations(db, policy)
    if not destinations:
        message = "No enabled backup destination matches this policy."
        _safe_notify("Off-Site Archive Upload Failed", f"{label}: {message}", "warning")
        return [{"destination_id": None, "name": "(none)", "type": None, "status": "failed", "error": message}], False

    results: list[dict] = []
    now = _now()
    for dest in destinations:
        entry = {"destination_id": str(dest.id), "name": dest.name, "type": dest.type, "status": "success", "error": None}
        try:
            config = backup_destination_service.decrypt_config(dest.config_encrypted)
            backup_destination_service.upload_to_destination(dest.type, config, path, path.name)
            dest.last_run_status = "success"
            dest.last_error = None
        except backup_destination_service.DestinationError as exc:
            entry["status"] = "failed"
            entry["error"] = str(exc)[:500]
            dest.last_run_status = "failed"
            dest.last_error = str(exc)[:500]
            logger.warning("Archive upload of %s to %s (%s) failed: %s", path.name, dest.name, dest.type, exc)
            _safe_notify(
                "Off-Site Archive Upload Failed",
                f"{label} {path.name} failed to reach '{dest.name}' ({dest.type}): {str(exc)[:300]}",
                "warning",
            )
        except Exception as exc:  # noqa: BLE001 - e.g. a decrypt problem; same outcome for the operator
            entry["status"] = "failed"
            entry["error"] = f"Unexpected error: {exc}"[:500]
            dest.last_run_status = "failed"
            dest.last_error = entry["error"]
            logger.warning("Archive upload of %s to %s failed unexpectedly", path.name, dest.name, exc_info=True)
        dest.last_run_at = now
        results.append(entry)
    db.commit()
    return results, any(r["status"] == "success" for r in results)


# ---------------------------------------------------------------------------
# device_metrics
# ---------------------------------------------------------------------------
def live_retention_days() -> int | None:
    return vm_client.parse_retention_period_days(settings.VM_RETENTION_PERIOD)


def _metrics_window(policy: RetentionPolicy, now: datetime.datetime) -> tuple[datetime.datetime, datetime.datetime]:
    """The next un-archived window. Starts at the watermark (or, on a first
    run, at the oldest data VictoriaMetrics still holds), stops short of
    "now" by the configured lag, and is capped at ARCHIVE_MAX_WINDOW_DAYS so
    a long backlog catches up over successive runs, oldest (= soonest to
    expire) first."""
    end = (now - datetime.timedelta(minutes=settings.ARCHIVE_EXPORT_LAG_MINUTES)).replace(second=0, microsecond=0)
    floor = now - datetime.timedelta(days=live_retention_days() or 30)
    start = _aware(policy.last_exported_until) or floor
    if start < floor:
        start = floor  # whatever sat between the watermark and here has already expired from the TSDB
    start = start.replace(microsecond=0)
    end = min(end, start + datetime.timedelta(days=max(1, settings.ARCHIVE_MAX_WINDOW_DAYS)))
    return start, end


def _run_device_metrics(db: Session, policy: RetentionPolicy, job: ArchiveJob) -> str | None:
    """Returns an error string for a failed run, else None."""
    now = _now()
    fmt = policy.compression
    job.compression = fmt

    # Archives first shipped by this run's retry are spared from this run's
    # purge, so a late upload is never followed by an immediate local delete.
    retried = _retry_failed_uploads(db, policy) if policy.archive_enabled else set()

    start, end = _metrics_window(policy, now)
    job.window_start, job.window_end = start, end
    if end - start < datetime.timedelta(minutes=1):
        job.item_count = 0  # nothing new since the last export
        _apply_metrics_retention(db, policy, job, keep=retried)
        return None

    stamp = "%Y%m%dT%H%M%SZ"
    base = f"netguard-device-metrics_{start.strftime(stamp)}_{end.strftime(stamp)}"
    dest = archive_dir() / (base + archive_suffix(fmt, bundle=False))

    try:
        with compressed_writer(dest, fmt, base + ".jsonl") as sink:
            _series, samples, raw_bytes = vm_client.export_range(start, end, sink)
    except vm_client.VMExportError as exc:
        return str(exc)

    job.item_count = samples
    job.raw_bytes = raw_bytes
    if samples == 0:
        dest.unlink(missing_ok=True)  # no data in the window: nothing worth keeping
    else:
        job.file_path = str(dest)
        job.size_bytes = dest.stat().st_size
        if policy.archive_enabled:
            results, _ok = _push(db, policy, dest, "Device metrics archive")
            job.offsite_results = json.dumps(results)

    # The window's data is now safe in a local archive (or was empty), so
    # the watermark advances even if every off-site upload failed -- those
    # are retried from the stored file next run rather than re-exported.
    policy.last_exported_until = end
    db.commit()

    _apply_metrics_retention(db, policy, job, keep=retried)
    return None


def _retry_failed_uploads(db: Session, policy: RetentionPolicy, limit: int = 20) -> set[uuid.UUID]:
    """Re-pushes recent local metric archives whose every earlier upload
    attempt failed. Archives that were never attempted (remote archiving
    was off at the time) are deliberately left alone."""
    retried: set[uuid.UUID] = set()
    jobs = (
        db.query(ArchiveJob)
        .filter(ArchiveJob.kind == KIND_DEVICE_METRICS, ArchiveJob.status == "completed", ArchiveJob.file_path.isnot(None))
        .order_by(ArchiveJob.started_at.desc())
        .limit(limit)
        .all()
    )
    for old in jobs:
        attempts = _load_offsite(old)
        if not attempts or offsite_succeeded(old):
            continue
        path = Path(old.file_path)
        if not path.exists():
            continue
        results, _ok = _push(db, policy, path, "Device metrics archive (retry)")
        old.offsite_results = json.dumps(results)
        db.commit()
        retried.add(old.id)
    return retried


def _apply_metrics_retention(
    db: Session, policy: RetentionPolicy, job: ArchiveJob, *, keep: set[uuid.UUID] = frozenset()
) -> None:
    """Deletes local archive files (and their history rows) older than
    retention_days. The live TSDB is untouched -- see module docstring."""
    job.purged_count = 0
    if not policy.purge_enabled:
        return
    cutoff = _now() - datetime.timedelta(days=policy.retention_days)
    stale = (
        db.query(ArchiveJob)
        .filter(
            ArchiveJob.kind == KIND_DEVICE_METRICS,
            ArchiveJob.id != job.id,
            ArchiveJob.status != "running",
            ArchiveJob.started_at < cutoff,
        )
        .all()
    )
    purged = 0
    for old in stale:
        if old.id in keep:
            continue
        if (
            old.file_path
            and policy.archive_enabled
            and policy.require_archive_before_purge
            and not offsite_succeeded(old)
        ):
            continue  # its only copy outside the TSDB -- keep until it reaches a destination
        if old.file_path:
            try:
                Path(old.file_path).unlink(missing_ok=True)
            except OSError:
                logger.warning("Could not delete archive file %s", old.file_path, exc_info=True)
                continue
        db.delete(old)
        purged += 1
    job.purged_count = purged
    db.commit()


# ---------------------------------------------------------------------------
# terminal_recordings
# ---------------------------------------------------------------------------
def _recording_path(row: TerminalSessionRecording) -> Path | None:
    return session_recording_service.resolve_recording_path(row)


def _is_finished(row: TerminalSessionRecording, now: datetime.datetime) -> bool:
    if row.ended_at is not None:
        return True
    started = _aware(row.started_at)
    return started is not None and now - started > _STALE_OPEN_SESSION


def compress_recordings(db: Session, policy: RetentionPolicy, now: datetime.datetime | None = None) -> int:
    """Compresses finished recordings older than compress_after_days in
    place (`<id>.jsonl` -> `<id>.jsonl.gz` or `<id>.zip`), updating the
    row to point at the new file. Playback and download keep working (see
    session_recording_service). Returns how many were compressed."""
    now = now or _now()
    cutoff = now - datetime.timedelta(days=policy.compress_after_days)
    rows = (
        db.query(TerminalSessionRecording)
        .filter(
            TerminalSessionRecording.compressed.is_(False),
            TerminalSessionRecording.file_path.isnot(None),
            TerminalSessionRecording.started_at < cutoff,
        )
        .order_by(TerminalSessionRecording.started_at)
        .limit(_MAX_RECORDINGS_PER_RUN)
        .all()
    )
    done = 0
    for row in rows:
        if not _is_finished(row, now):
            continue
        src = _recording_path(row)
        if src is None:
            continue
        if src.suffix in (".gz", ".zip"):  # already compressed by an earlier, interrupted run
            row.compressed = True
            row.compressed_bytes = src.stat().st_size
            row.file_path = str(src)
            db.commit()
            continue
        dest = src.with_name(src.name + ".gz") if policy.compression == "gzip" else src.with_suffix(".zip")
        try:
            size = compress_file(src, dest, policy.compression)
        except Exception:  # noqa: BLE001 - one bad file must not stop the rest
            logger.warning("Could not compress recording %s", row.id, exc_info=True)
            continue
        row.file_path = str(dest)
        row.compressed = True
        row.compressed_bytes = size
        db.commit()  # point the row at the new file *before* removing the original
        try:
            src.unlink(missing_ok=True)
        except OSError:
            logger.warning("Compressed %s but could not remove the original %s", row.id, src, exc_info=True)
        done += 1
    return done


def _manifest_entry(row: TerminalSessionRecording, member: str) -> dict:
    def iso(ts):
        return ts.isoformat() if ts else None

    return {
        "file": member,
        "recording_id": str(row.id),
        "device_id": str(row.device_id),
        "device_hostname": row.device_hostname,
        "actor_email": row.actor_email,
        "jit_elevation_id": str(row.jit_elevation_id) if row.jit_elevation_id else None,
        "protocol": row.protocol,
        "byte_count": row.byte_count,
        "redacted": bool(row.redacted),
        "started_at": iso(row.started_at),
        "ended_at": iso(row.ended_at),
        "close_reason": row.close_reason,
    }


def archive_recordings(db: Session, policy: RetentionPolicy, job: ArchiveJob, now: datetime.datetime) -> None:
    """Bundles finished recordings that have no off-site copy yet (plus a
    manifest.json naming who/what/when for each file) into one archive,
    uploads it, and marks the recordings archived if at least one
    destination accepted it. If no destination did, the bundle is dropped
    and the same recordings are tried again next run -- they are all still
    on disk, so keeping a duplicate bundle would only waste space."""
    rows = (
        db.query(TerminalSessionRecording)
        .filter(TerminalSessionRecording.archived_at.is_(None), TerminalSessionRecording.file_path.isnot(None))
        .order_by(TerminalSessionRecording.started_at)
        .limit(_MAX_RECORDINGS_PER_RUN)
        .all()
    )
    members: list[tuple[str, Path]] = []
    included: list[TerminalSessionRecording] = []
    manifest: list[dict] = []
    for row in rows:
        if not _is_finished(row, now):
            continue
        path = _recording_path(row)
        if path is None:
            continue
        member = f"recordings/{path.name}"
        members.append((member, path))
        included.append(row)
        manifest.append(_manifest_entry(row, member))

    job.item_count = len(included)
    if not included:
        return

    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    dest = archive_dir() / f"netguard-terminal-recordings_{stamp}{archive_suffix(policy.compression, bundle=True)}"
    extras = {"manifest.json": json.dumps({"generated_at": now.isoformat(), "recordings": manifest}, indent=2).encode()}
    job.raw_bytes = build_bundle(dest, policy.compression, members, extras)
    job.size_bytes = dest.stat().st_size

    results, ok = _push(db, policy, dest, "Terminal recordings archive")
    job.offsite_results = json.dumps(results)
    dest.unlink(missing_ok=True)  # recordings themselves stay on disk; the bundle only existed to ship them
    if ok:
        for row in included:
            row.archived_at = now
    db.commit()


def purge_recordings(db: Session, policy: RetentionPolicy, actor: str, now: datetime.datetime | None = None) -> int:
    """Deletes recordings (row + file) older than retention_days. With
    remote archiving on and require_archive_before_purge set, a recording
    whose file still exists but has no off-site copy is kept. Writes one
    audit event listing what was removed -- these are compliance artifacts."""
    now = now or _now()
    cutoff = now - datetime.timedelta(days=policy.retention_days)
    rows = (
        db.query(TerminalSessionRecording)
        .filter(TerminalSessionRecording.started_at < cutoff)
        .order_by(TerminalSessionRecording.started_at)
        .limit(_MAX_RECORDINGS_PER_RUN)
        .all()
    )
    guard = policy.archive_enabled and policy.require_archive_before_purge
    doomed: list[TerminalSessionRecording] = []
    skipped = 0
    for row in rows:
        if not _is_finished(row, now):
            continue
        if guard and row.archived_at is None and _recording_path(row) is not None:
            skipped += 1
            continue
        doomed.append(row)
    if not doomed:
        return 0

    ids = [str(r.id) for r in doomed]
    shown = ", ".join(ids[:200]) + (f", ... +{len(ids) - 200} more" if len(ids) > 200 else "")
    _safe_audit(
        db, actor=actor, action="Terminal Recordings Purged by Retention Policy", result="Deleted",
        detail=(
            f"count={len(doomed)} older_than_days={policy.retention_days} "
            f"skipped_without_offsite_copy={skipped} recording_ids=[{shown}]"
        ),
    )
    return session_recording_service.delete_recordings(db, doomed)


def _run_terminal_recordings(db: Session, policy: RetentionPolicy, job: ArchiveJob) -> str | None:
    now = _now()
    job.compression = policy.compression
    job.compressed_count = compress_recordings(db, policy, now) if policy.compress_local else 0
    if policy.archive_enabled:
        archive_recordings(db, policy, job, now)
    else:
        job.item_count = 0
    job.purged_count = purge_recordings(db, policy, job.triggered_by or "system", now) if policy.purge_enabled else 0
    return None


# ---------------------------------------------------------------------------
# Read side (API)
# ---------------------------------------------------------------------------
def delete_job(db: Session, job: ArchiveJob) -> None:
    if job.file_path:
        Path(job.file_path).unlink(missing_ok=True)
    db.delete(job)
    db.commit()


def usage(db: Session, kind: str) -> dict[str, Any]:
    _check_kind(kind)
    if kind == KIND_DEVICE_METRICS:
        count, size = (
            db.query(func.count(ArchiveJob.id), func.coalesce(func.sum(ArchiveJob.size_bytes), 0))
            .filter(ArchiveJob.kind == kind, ArchiveJob.status == "completed", ArchiveJob.file_path.isnot(None))
            .one()
        )
        return {"archive_files": int(count), "archive_bytes": int(size)}
    stored = case((TerminalSessionRecording.compressed.is_(True), TerminalSessionRecording.compressed_bytes), else_=TerminalSessionRecording.byte_count)
    total, compressed, raw, on_disk, archived = db.query(
        func.count(TerminalSessionRecording.id),
        func.coalesce(func.sum(case((TerminalSessionRecording.compressed.is_(True), 1), else_=0)), 0),
        func.coalesce(func.sum(TerminalSessionRecording.byte_count), 0),
        func.coalesce(func.sum(stored), 0),
        func.coalesce(func.sum(case((TerminalSessionRecording.archived_at.isnot(None), 1), else_=0)), 0),
    ).one()
    return {
        "recordings": int(total),
        "compressed": int(compressed),
        "archived_offsite": int(archived),
        "raw_bytes": int(raw),
        "stored_bytes": int(on_disk),
    }


def policy_warnings(policy: RetentionPolicy) -> list[str]:
    """Plain-language problems with the current settings, for the UI."""
    warnings: list[str] = []
    if policy.kind == KIND_DEVICE_METRICS and policy.enabled:
        live = live_retention_days()
        if live:
            period_h = {"interval": policy.interval_hours, "weekly": 168}.get(policy.frequency, 24)
            lag_h = settings.ARCHIVE_EXPORT_LAG_MINUTES / 60
            if period_h + lag_h >= live * 24:
                warnings.append(
                    f"This schedule runs about every {period_h}h but live metrics are only kept {live}d "
                    "(VM_RETENTION_PERIOD); samples can expire before they are archived."
                )
    if policy.purge_enabled and policy.kind == KIND_TERMINAL_RECORDINGS and policy.retention_days < 365:
        warnings.append(
            "Terminal recordings are privileged-access audit evidence, and several compliance regimes "
            "(PCI DSS, for one) expect about 12 months of audit history -- check this meets yours."
        )
    return warnings


def serialize_policy(db: Session, policy: RetentionPolicy) -> dict[str, Any]:
    now = _now()
    out: dict[str, Any] = {
        "kind": policy.kind,
        "enabled": policy.enabled,
        "frequency": policy.frequency,
        "hour_utc": policy.hour_utc,
        "interval_hours": policy.interval_hours,
        "day_of_week": policy.day_of_week,
        "compression": policy.compression,
        "compress_local": policy.compress_local,
        "compress_after_days": policy.compress_after_days,
        "archive_enabled": policy.archive_enabled,
        "destination_ids": policy_destination_ids(policy),
        "purge_enabled": policy.purge_enabled,
        "retention_days": policy.retention_days,
        "require_archive_before_purge": policy.require_archive_before_purge,
        "last_exported_until": policy.last_exported_until,
        "last_run_at": policy.last_run_at,
        "last_run_status": policy.last_run_status,
        "last_error": policy.last_error,
        "next_run_at": next_run_at(policy, now),
        "usage": usage(db, policy.kind),
        "warnings": policy_warnings(policy),
        "updated_by": policy.updated_by,
    }
    if policy.kind == KIND_DEVICE_METRICS:
        out["live_retention"] = {"period": settings.VM_RETENTION_PERIOD, "days": live_retention_days()}
    return out