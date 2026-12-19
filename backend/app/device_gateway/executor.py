"""Executes a validated DeviceJobRequest against the real device.

Only ever called after validator.validate() has succeeded -- this module
assumes the job is already authorized and just does the work. It reuses
app.services.protocol_manager (the existing, working NETCONF/RESTCONF/SSH
dispatch + audit-record logic) rather than reimplementing device protocol
handling -- the thing that changed is WHERE this code runs (a network-
isolated Gateway process instead of inside the API), not the protocol
logic itself.
"""
from __future__ import annotations

import logging
import time

from sqlalchemy.orm import Session

from app.models.device import Device
from app.schemas.device_job import DeviceJobRequest, DeviceJobResult, DeviceOperation
from app.services import protocol_manager, redis_cache

logger = logging.getLogger("netguard.device_gateway.executor")


def _acquire_device_exec_lock(lock_name: str, wait_seconds: float = 8.0) -> bool:
    deadline = time.monotonic() + wait_seconds
    while True:
        if redis_cache.acquire_inflight_lock(lock_name, ttl_seconds=120):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.25)


def _backfill_blank_identity(
    db: Session,
    device: Device,
    *,
    platform: str | None = None,
    model: str | None = None,
    serial_number: str | None = None,
    os_version: str | None = None,
) -> None:
    changed = False
    if not device.platform and platform:
        device.platform = str(platform)
        changed = True
    if not device.model and model:
        device.model = str(model)
        changed = True
    if not device.serial_number and serial_number:
        device.serial_number = str(serial_number)
        changed = True
    if not device.os_version and os_version:
        device.os_version = str(os_version)
        changed = True
    if changed:
        db.commit()


def execute(job: DeviceJobRequest, device: Device, db: Session) -> DeviceJobResult:
    from datetime import datetime, timezone

    if job.operation == DeviceOperation.SNMP_POLL:
        # SNMP polling doesn't go through ProtocolManager (SSH/NETCONF/
        # RESTCONF) at all -- it's app.services.metrics_service.poll_device.
        import json

        from app.services import credential_service, metrics_service, snmp_service

        try:
            sample = metrics_service.poll_device(db, device)
            if not (device.platform and device.model and device.serial_number and device.os_version):
                try:
                    auth = metrics_service.build_snmp_auth(device)
                    ident = snmp_service.detect_device_identity(
                        device.ip_address,
                        auth,
                        timeout=3.0,
                        vendor=device.vendor.value if device.vendor else None,
                    )
                    _backfill_blank_identity(
                        db,
                        device,
                        platform=ident.get("detected_platform"),
                        model=ident.get("detected_model"),
                        serial_number=ident.get("detected_serial_number"),
                        os_version=ident.get("detected_os_version"),
                    )
                except Exception:  # noqa: BLE001 - best-effort backfill must never fail poll
                    logger.debug("device_gateway: identity backfill skipped on %s", device.hostname, exc_info=True)
            return DeviceJobResult(
                job_id=job.job_id,
                success=True,
                output=json.dumps(sample, default=str),
                error=None,
                executed_at=datetime.now(timezone.utc).isoformat(),
            )
        except (metrics_service.SnmpNotConfiguredError, credential_service.CredentialNotFoundError) as exc:
            return DeviceJobResult(
                job_id=job.job_id,
                success=False,
                error=str(exc),
                executed_at=datetime.now(timezone.utc).isoformat(),
            )

    # Guard switch VTY lines & config-mode locks from overlapping CLI/NETCONF jobs
    exec_lock = f"device:exec:{device.id}"
    if not _acquire_device_exec_lock(exec_lock):
        return DeviceJobResult(
            job_id=job.job_id,
            success=False,
            error=f"Device '{device.hostname}' is busy executing another control operation; retry shortly",
            executed_at=datetime.now(timezone.utc).isoformat(),
        )

    try:
        pm = protocol_manager.ProtocolManager(db, device, operator=f"device-gateway:{job.requested_by}")
        if job.operation == DeviceOperation.GET_RUNNING_CONFIG:
            result = pm.get_running_config()
        elif job.operation == DeviceOperation.GET_STARTUP_CONFIG:
            result = pm.backup_config() if hasattr(pm, "backup_config") else pm.get_running_config()
        elif job.operation == DeviceOperation.DEPLOY_CONFIG:
            config_text = job.params.get("config_text", "")
            confirm_mins = job.params.get("confirm_timer_minutes")
            result = (
                pm.deploy_config(config_text, confirm_timer_minutes=confirm_mins)
                if hasattr(pm, "deploy_config")
                else None
            )
        elif job.operation == DeviceOperation.CONFIRM_COMMIT:
            result = pm.confirm_commit() if hasattr(pm, "confirm_commit") else None
        elif job.operation == DeviceOperation.VALIDATE_CANDIDATE:
            config_text = job.params.get("config_text", "")
            result = pm.validate_candidate(config_text) if hasattr(pm, "validate_candidate") else None
        elif job.operation == DeviceOperation.POE_CYCLE_PORT:
            iface = job.params.get("interface_name", "")
            result = pm.poe_cycle_port(iface) if hasattr(pm, "poe_cycle_port") else None
        elif job.operation == DeviceOperation.ROLLBACK_CONFIG:
            config_text = job.params.get("config_text", "")
            result = pm.restore_config(config_text) if hasattr(pm, "restore_config") else None
        elif job.operation == DeviceOperation.REBOOT:
            result = pm.reboot() if hasattr(pm, "reboot") else None
        elif job.operation == DeviceOperation.GET_FACTS:
            result = pm.get_facts()
            if result is not None and result.success and result.output:
                try:
                    import json

                    facts = json.loads(result.output)
                    if isinstance(facts, dict):
                        _backfill_blank_identity(
                            db,
                            device,
                            model=facts.get("model"),
                            serial_number=facts.get("serial_number"),
                            os_version=facts.get("os_version"),
                        )
                except Exception:  # noqa: BLE001
                    pass
        elif job.operation == DeviceOperation.GET_BGP_NEIGHBORS:
            result = pm.get_bgp_neighbors()
        elif job.operation == DeviceOperation.GET_OSPF_NEIGHBORS:
            result = pm.get_ospf_neighbors()
        elif job.operation == DeviceOperation.GET_VPN_STATUS:
            result = pm.get_vpn_status()
        else:
            return DeviceJobResult(
                job_id=job.job_id,
                success=False,
                error=f"operation {job.operation} has no executor mapping",
                executed_at=datetime.now(timezone.utc).isoformat(),
            )

        if result is None:
            return DeviceJobResult(
                job_id=job.job_id,
                success=False,
                error=f"operation {job.operation} not available on protocol_manager in this build",
                executed_at=datetime.now(timezone.utc).isoformat(),
            )

        return DeviceJobResult(
            job_id=job.job_id,
            success=result.success,
            output=result.output or "",
            error=result.error,
            executed_at=datetime.now(timezone.utc).isoformat(),
            correlation_id=result.correlation_id,
            protocol=getattr(result.protocol, "value", result.protocol) if hasattr(result, "protocol") else None,
            execution_time_ms=getattr(result, "execution_time_ms", None),
        )
    except Exception as exc:  # noqa: BLE001 - a device-execution failure must produce a
        # result message, not crash the Gateway's consume loop
        logger.exception("device_gateway: execution failed for job %s", job.job_id)
        return DeviceJobResult(
            job_id=job.job_id,
            success=False,
            error=f"execution error: {exc}",
            executed_at=datetime.now(timezone.utc).isoformat(),
        )
    finally:
        redis_cache.release_inflight_lock(exec_lock)
