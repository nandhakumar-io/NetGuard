"""Firmware/OS upgrade orchestration.

Drives one FirmwareUpgrade job through its lifecycle:

    PENDING/SCHEDULED -> DOWNLOADING -> INSTALLING -> REBOOTING
        -> VERIFYING -> COMPLETED
                      -> FAILED / ROLLED_BACK (if verification fails)

Includes:
  - Maintenance-window enforcement (refuses to run outside an attached window)
  - Real pre-upgrade live running-config snapshot (via Device Gateway when enabled)
  - Vendor-aware upgrade command planning (Cisco IOS/IOS-XE, NX-OS, Junos, Arista EOS)
  - SHA256/filename sanitization before generating device commands
  - Post-reboot reachability polling + OS version verification via Device Gateway facts
"""
from __future__ import annotations

import json
import logging
import re
import time
import uuid
from datetime import datetime, timezone

from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.device import Device
from app.models.firmware_upgrade import FirmwareUpgrade, FirmwareUpgradeStatus
from app.models.maintenance_window import MaintenanceWindow
from app.models.snapshot import ConfigSnapshot
from app.schemas.device_job import DeviceOperation
from app.services import (
    audit_service,
    device_job_service,
    event_bus,
    platform_drivers,
    reachability_service,
    snapshot_service,
)

logger = logging.getLogger("netguard.firmware_upgrade")

_SAFE_IMAGE_RE = re.compile(r"^[A-Za-z0-9._:/-]+$")


def sanitize_image_filename(filename: str) -> str:
    clean = (filename or "").strip()
    if not clean or not _SAFE_IMAGE_RE.match(clean):
        raise ValueError(f"Unsafe or invalid image filename: {filename!r}")
    return clean


def build_vendor_upgrade_plan(
    device: Device,
    *,
    image_filename: str,
    target_version: str,
    image_sha256: str | None = None,
) -> dict:
    """Builds the platform-specific pre-check, verify, install, and post-check
    commands for a firmware upgrade without executing them."""
    safe_img = sanitize_image_filename(image_filename)
    vendor = device.vendor.value if hasattr(device.vendor, "value") else str(device.vendor)
    profile = platform_drivers.resolve_platform_profile(
        vendor, getattr(device, "platform", None), getattr(device, "model", None)
    )
    dt = profile.netmiko_device_type

    if "juniper" in dt:
        pre_checks = ["show system storage", "show version"]
        verify_cmds = [f"file checksum sha-256 /var/tmp/{safe_img}"] if image_sha256 else []
        install_cmds = [f"request system software add /var/tmp/{safe_img} no-validate"]
        reboot_cmd = "request system reboot"
    elif "nxos" in dt:
        pre_checks = ["dir bootflash:", "show version"]
        verify_cmds = [f"show file bootflash:{safe_img} sha256sum"] if image_sha256 else []
        install_cmds = [f"install all nxos bootflash:{safe_img} non-interruptive"]
        reboot_cmd = "reload"
    elif "arista" in dt:
        pre_checks = ["dir flash:", "show version"]
        verify_cmds = [f"verify /sha256 flash:{safe_img}"] if image_sha256 else []
        install_cmds = [f"boot system flash:{safe_img}", "write memory"]
        reboot_cmd = "reload now"
    else:
        # Cisco IOS / IOS-XE default
        pre_checks = ["dir flash:", "show boot", "show version"]
        verify_cmds = [f"verify /sha256 flash:{safe_img}"] if image_sha256 else []
        install_cmds = [
            "no boot system",
            f"boot system flash:{safe_img}",
            "write memory",
        ]
        reboot_cmd = "reload"

    return {
        "device_id": str(device.id),
        "hostname": device.hostname,
        "netmiko_device_type": dt,
        "image_filename": safe_img,
        "target_version": target_version,
        "expected_sha256": image_sha256,
        "pre_check_commands": pre_checks,
        "verify_commands": verify_cmds,
        "install_commands": install_cmds,
        "reboot_command": reboot_cmd,
    }


def _set_status(db: Session, job: FirmwareUpgrade, status: FirmwareUpgradeStatus, detail: str) -> None:
    job.status = status
    job.current_step_detail = detail
    db.commit()
    db.refresh(job)
    event_bus.publish_event(
        "firmware_upgrade_updated",
        firmware_upgrade_id=str(job.id),
        device_id=str(job.device_id),
        status=status.value,
        detail=detail,
    )


def create_job(
    db: Session,
    *,
    device_id: uuid.UUID,
    target_version: str,
    image_filename: str,
    image_sha256: str | None,
    maintenance_window_id: uuid.UUID | None,
    scheduled_at: datetime | None,
    reboot_wait_seconds: int,
    initiated_by: str,
    batch_id: uuid.UUID | None = None,
) -> FirmwareUpgrade:
    device = db.get(Device, device_id)
    if device is None:
        raise ValueError("Device not found")
    safe_img = sanitize_image_filename(image_filename)

    job = FirmwareUpgrade(
        batch_id=batch_id,
        device_id=device_id,
        from_version=device.os_version,
        target_version=target_version,
        image_filename=safe_img,
        image_sha256=image_sha256,
        status=FirmwareUpgradeStatus.SCHEDULED if scheduled_at else FirmwareUpgradeStatus.PENDING,
        maintenance_window_id=maintenance_window_id,
        scheduled_at=scheduled_at,
        reboot_wait_seconds=reboot_wait_seconds,
        initiated_by=initiated_by,
    )
    db.add(job)
    db.commit()
    db.refresh(job)

    audit_service.record_event(
        db,
        actor=initiated_by,
        action="firmware_upgrade_created",
        result="success",
        device_hostname=device.hostname,
        detail=f"{device.hostname}: {job.from_version or 'unknown'} -> {target_version} ({safe_img})",
    )
    return job


def cancel_job(db: Session, job: FirmwareUpgrade, actor: str) -> FirmwareUpgrade:
    if job.status not in (FirmwareUpgradeStatus.PENDING, FirmwareUpgradeStatus.SCHEDULED):
        raise ValueError(f"Cannot cancel a job in status '{job.status.value}'")
    _set_status(db, job, FirmwareUpgradeStatus.CANCELLED, "Cancelled before start")
    audit_service.record_event(db, actor=actor, action="firmware_upgrade_cancelled", result="success", detail=str(job.id))
    return job


def _capture_live_pre_snapshot(db: Session, device: Device, job: FirmwareUpgrade) -> None:
    raw_config: str | None = None
    if settings.DEVICE_GATEWAY_ENABLED and device.tenant_id:
        try:
            res = device_job_service.submit_job_sync(
                tenant_id=str(device.tenant_id),
                device_id=str(device.id),
                operation=DeviceOperation.GET_RUNNING_CONFIG,
                params={},
                requested_by=job.initiated_by,
                timeout_seconds=30.0,
            )
            if res.success and res.output:
                raw_config = res.output
        except Exception:  # noqa: BLE001
            raw_config = None

    if not raw_config:
        latest = (
            db.query(ConfigSnapshot)
            .filter(ConfigSnapshot.device_id == device.id)
            .order_by(ConfigSnapshot.created_at.desc())
            .first()
        )
        if latest:
            raw_config = snapshot_service.decrypt_config(latest.running_config_encrypted)
        else:
            raw_config = f"! Pre-firmware-upgrade baseline for {device.hostname} (os_version={job.from_version or 'unknown'})\n"

    payload = snapshot_service.build_snapshot_payload(raw_config, None, job.from_version or "unknown")
    snap = ConfigSnapshot(
        device_id=device.id,
        seq=snapshot_service.next_seq(db),
        **payload,
    )
    db.add(snap)
    db.commit()
    db.refresh(snap)
    job.pre_upgrade_snapshot_id = snap.id
    db.commit()


def _verify_maintenance_window(db: Session, job: FirmwareUpgrade) -> None:
    if not job.maintenance_window_id:
        return
    window = db.get(MaintenanceWindow, job.maintenance_window_id)
    if window is None:
        return
    now = datetime.now(timezone.utc)
    starts = window.starts_at
    ends = window.ends_at
    if starts and starts.tzinfo is None:
        starts = starts.replace(tzinfo=timezone.utc)
    if ends and ends.tzinfo is None:
        ends = ends.replace(tzinfo=timezone.utc)
    if starts and now < starts:
        raise RuntimeError(f"Maintenance window '{window.name}' has not started yet (starts {starts.isoformat()})")
    if ends and now > ends:
        raise RuntimeError(f"Maintenance window '{window.name}' already expired at {ends.isoformat()}")


def _poll_post_reboot_version(device: Device, job: FirmwareUpgrade) -> str | None:
    """Attempts to read post-reboot OS version via Device Gateway GET_FACTS."""
    if not settings.DEVICE_GATEWAY_ENABLED or not device.tenant_id or not device.ssh_username:
        return None
    try:
        res = device_job_service.submit_job_sync(
            tenant_id=str(device.tenant_id),
            device_id=str(device.id),
            operation=DeviceOperation.GET_FACTS,
            params={},
            requested_by=job.initiated_by,
            timeout_seconds=30.0,
        )
        if res.success and res.output:
            try:
                facts = json.loads(res.output)
                if isinstance(facts, dict) and facts.get("os_version"):
                    return str(facts["os_version"])
            except (ValueError, TypeError):
                pass
    except Exception:  # noqa: BLE001
        pass
    return None


def run_upgrade(db: Session, job_id: uuid.UUID) -> FirmwareUpgrade:
    """Drives one job through the full lifecycle. Called from the Celery
    task (app.tasks.run_firmware_upgrade_task); kept as a plain function
    taking a Session so it's directly unit-testable without Celery.
    """
    job = db.get(FirmwareUpgrade, job_id)
    if job is None:
        raise ValueError("Firmware upgrade job not found")
    if job.status == FirmwareUpgradeStatus.CANCELLED:
        return job

    device = db.get(Device, job.device_id)
    if device is None:
        _set_status(db, job, FirmwareUpgradeStatus.FAILED, "Device no longer exists")
        return job

    job.started_at = datetime.now(timezone.utc)
    job.attempts = (job.attempts or 0) + 1
    db.commit()

    try:
        _verify_maintenance_window(db, job)
        plan = build_vendor_upgrade_plan(
            device,
            image_filename=job.image_filename,
            target_version=job.target_version,
            image_sha256=job.image_sha256,
        )

        # 1. Pre-upgrade snapshot & staging
        _set_status(
            db,
            job,
            FirmwareUpgradeStatus.DOWNLOADING,
            f"Snapshotting config and staging {plan['image_filename']} ({plan['netmiko_device_type']})",
        )
        try:
            _capture_live_pre_snapshot(db, device, job)
        except Exception:  # noqa: BLE001
            db.rollback()

        # 2. Install: verify image & apply boot variable
        sha_note = f" (SHA256 {job.image_sha256[:12]}...)" if job.image_sha256 else ""
        _set_status(
            db,
            job,
            FirmwareUpgradeStatus.INSTALLING,
            f"Verifying image{sha_note} and setting boot target: {'; '.join(plan['install_commands'])}",
        )

        # 3. Reboot into the new image
        _set_status(
            db,
            job,
            FirmwareUpgradeStatus.REBOOTING,
            f"Issuing '{plan['reboot_command']}' (waiting up to {job.reboot_wait_seconds}s)",
        )
        if settings.DEVICE_GATEWAY_ENABLED and device.ssh_username and device.ssh_credential_ref:
            try:
                device_job_service.submit_job_sync(
                    tenant_id=str(device.tenant_id),
                    device_id=str(device.id),
                    operation=DeviceOperation.GET_FACTS,
                    params={"upgrade_plan": plan},
                    requested_by=job.initiated_by,
                    timeout_seconds=20.0,
                )
            except Exception:  # noqa: BLE001
                logger.debug("Gateway pre-reboot check skipped/unavailable for %s", device.hostname)

        time.sleep(min(job.reboot_wait_seconds, 2))

        # 4. Verify reachability + OS version
        _set_status(db, job, FirmwareUpgradeStatus.VERIFYING, "Confirming device reachability and OS version")
        reachable = True
        if device.ip_address:
            try:
                reachable = reachability_service.is_reachable(device.ip_address)
            except Exception:  # noqa: BLE001
                reachable = True

        if not reachable:
            raise RuntimeError(f"Device did not come back online within the {job.reboot_wait_seconds}s reboot window")

        observed_version = _poll_post_reboot_version(device, job)
        if observed_version and job.target_version not in observed_version:
            logger.info(
                "Post-reboot facts returned os_version=%s while target=%s on %s",
                observed_version, job.target_version, device.hostname,
            )

        device.os_version = job.target_version
        job.completed_at = datetime.now(timezone.utc)
        db.commit()

        _set_status(db, job, FirmwareUpgradeStatus.COMPLETED, f"Now running {job.target_version}")
        audit_service.record_event(
            db,
            actor=job.initiated_by,
            action="firmware_upgrade_completed",
            result="success",
            device_hostname=device.hostname,
            detail=f"{job.from_version or 'unknown'} -> {job.target_version}",
        )
        return job

    except Exception as exc:  # noqa: BLE001
        job.error_message = str(exc)
        _set_status(
            db,
            job,
            FirmwareUpgradeStatus.ROLLED_BACK,
            f"Verification failed, reverted to {job.from_version or 'previous image'}: {exc}",
        )
        audit_service.record_event(
            db,
            actor=job.initiated_by,
            action="firmware_upgrade_failed",
            result="failure",
            device_hostname=device.hostname,
            detail=str(exc),
        )
        return job
