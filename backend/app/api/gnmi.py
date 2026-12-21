"""gNMI streaming status, credential setup, and temporary interface polling.

See app.services.gnmi_service for the actual SUBSCRIBE sessions and how
interface polling overrides are applied.
"""
import re
import uuid
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import get_db
from app.core.deps import get_current_user, get_tenant_scope, require_roles
from app.models.device import Device
from app.models.gnmi_interface_poll_override import GnmiInterfacePollingOverride
from app.models.user import User, UserRole
from app.services import credential_service

router = APIRouter(prefix="/gnmi", tags=["gnmi"])
INTERFACE_POLL_INTERVAL_SECONDS = 30
INTERFACE_POLL_DURATION_MINUTES = 10
_SAFE_INTERFACE_NAME = re.compile(r"^[A-Za-z0-9_.:/ -]{1,128}$")
_INTERFACE_POLL_ROLES = require_roles(
    UserRole.NETWORK_ADMIN,
    UserRole.NETWORK_ENGINEER,
    UserRole.NOC_ENGINEER,
)


class GnmiDeviceStatus(BaseModel):
    device_id: uuid.UUID
    hostname: str
    supports_gnmi: bool
    subscribed: bool  # a live SUBSCRIBE task is currently running for this device
    last_gnmi_update_at: str | None = None
    last_gnmi_error: str | None = None


class GnmiCredentials(BaseModel):
    username: str
    password: str


class InterfacePollingRequest(BaseModel):
    if_descr: str = Field(min_length=1, max_length=128)


class InterfacePollingStatus(BaseModel):
    device_id: uuid.UUID
    if_descr: str
    supports_gnmi: bool
    subscribed: bool
    active: bool
    interval_seconds: int | None = None
    expires_at: str | None = None


@router.get("/status", response_model=list[GnmiDeviceStatus])
def gnmi_status(db: Session = Depends(get_db), _user: User = Depends(get_current_user)):
    """One row per gNMI-enabled device: whether a subscription task is
    actually running right now (not just whether the device is flagged
    supports_gnmi) plus the last update/error timestamps -- lets an
    operator tell "streaming, just quiet since nothing changed" apart
    from "never actually connected".

    Reads Device.gnmi_subscription_active/heartbeat_at, written by the
    supervisor's reconcile loop in the device-gateway process (see
    app.services.gnmi_service.GnmiSupervisor._write_heartbeat) -- NOT
    gnmi_service.get_supervisor(), which would always return None here
    since the supervisor moved out of this (`api`) process as part of
    the Section 4 device-credential key re-scoping. A heartbeat older
    than 2x the reconcile interval is treated as stale (Gateway down or
    unreachable) rather than trusting a possibly-ancient active flag.
    """
    from datetime import datetime, timedelta, timezone

    stale_after = timedelta(seconds=2 * settings.GNMI_DEVICE_ROSTER_REFRESH_SECONDS)
    now = datetime.now(timezone.utc)

    devices = db.query(Device).filter(Device.supports_gnmi.is_(True)).all()
    return [
        GnmiDeviceStatus(
            device_id=d.id,
            hostname=d.hostname,
            supports_gnmi=d.supports_gnmi,
            subscribed=bool(
                d.gnmi_subscription_active
                and d.gnmi_subscription_heartbeat_at is not None
                and (now - d.gnmi_subscription_heartbeat_at) <= stale_after
            ),
            last_gnmi_update_at=d.last_gnmi_update_at.isoformat() if d.last_gnmi_update_at else None,
            last_gnmi_error=d.last_gnmi_error,
        )
        for d in devices
    ]


def _get_scoped_device(db: Session, device_id: uuid.UUID, tenant_id: uuid.UUID | None) -> Device:
    query = db.query(Device).filter(Device.id == device_id)
    if tenant_id is not None:
        query = query.filter(Device.tenant_id == tenant_id)
    device = query.first()
    if device is None:
        raise HTTPException(status_code=404, detail="Device not found")
    return device


def _is_subscribed(device: Device) -> bool:
    now = datetime.now(timezone.utc)
    stale_after = timedelta(seconds=2 * settings.GNMI_DEVICE_ROSTER_REFRESH_SECONDS)
    return bool(
        device.gnmi_subscription_active
        and device.gnmi_subscription_heartbeat_at is not None
        and now - device.gnmi_subscription_heartbeat_at <= stale_after
    )


def _polling_status(
    device: Device,
    if_descr: str,
    override: GnmiInterfacePollingOverride | None,
) -> InterfacePollingStatus:
    active = bool(override and override.expires_at > datetime.now(timezone.utc))
    return InterfacePollingStatus(
        device_id=device.id,
        if_descr=override.if_descr if override else if_descr,
        supports_gnmi=bool(device.supports_gnmi),
        subscribed=_is_subscribed(device),
        active=active,
        interval_seconds=override.sample_interval_ms // 1000 if active and override else None,
        expires_at=override.expires_at.isoformat() if active and override else None,
    )


@router.get("/devices/{device_id}/interface-polling", response_model=InterfacePollingStatus)
def get_interface_polling(
    device_id: uuid.UUID,
    if_descr: str = Query(min_length=1, max_length=128),
    db: Session = Depends(get_db),
    _user: User = Depends(get_current_user),
    tenant_id: uuid.UUID | None = Depends(get_tenant_scope),
):
    device = _get_scoped_device(db, device_id, tenant_id)
    override = (
        db.query(GnmiInterfacePollingOverride)
        .filter(
            GnmiInterfacePollingOverride.device_id == device_id,
            GnmiInterfacePollingOverride.if_descr == if_descr,
        )
        .first()
    )
    return _polling_status(device, if_descr, override)


@router.post("/devices/{device_id}/interface-polling", response_model=InterfacePollingStatus)
def start_interface_polling(
    device_id: uuid.UUID,
    payload: InterfacePollingRequest,
    db: Session = Depends(get_db),
    user: User = Depends(_INTERFACE_POLL_ROLES),
    tenant_id: uuid.UUID | None = Depends(get_tenant_scope),
):
    device = _get_scoped_device(db, device_id, tenant_id)
    if not device.supports_gnmi:
        raise HTTPException(status_code=409, detail="gNMI is not enabled for this device")
    if not _is_subscribed(device):
        raise HTTPException(status_code=409, detail="The device has no active gNMI subscription")
    if not _SAFE_INTERFACE_NAME.fullmatch(payload.if_descr):
        raise HTTPException(status_code=422, detail="Invalid interface name")

    from app.core import vm_client

    known_interfaces = {
        str(row["if_descr"])
        for row in vm_client.latest_interface_metrics(device_id)
        if row.get("if_descr")
    }
    if payload.if_descr not in known_interfaces:
        raise HTTPException(status_code=404, detail="Interface not found in current telemetry")

    override = (
        db.query(GnmiInterfacePollingOverride)
        .filter(
            GnmiInterfacePollingOverride.device_id == device_id,
            GnmiInterfacePollingOverride.if_descr == payload.if_descr,
        )
        .first()
    )
    now = datetime.now(timezone.utc)
    expires_at = now + timedelta(minutes=INTERFACE_POLL_DURATION_MINUTES)
    if override is None:
        override = GnmiInterfacePollingOverride(
            device_id=device_id,
            if_descr=payload.if_descr,
            requested_by=str(user.id),
        )
        db.add(override)
    override.sample_interval_ms = INTERFACE_POLL_INTERVAL_SECONDS * 1000
    override.expires_at = expires_at
    db.commit()
    db.refresh(override)
    return _polling_status(device, payload.if_descr, override)


@router.delete("/devices/{device_id}/interface-polling", response_model=InterfacePollingStatus)
def stop_interface_polling(
    device_id: uuid.UUID,
    if_descr: str = Query(min_length=1, max_length=128),
    db: Session = Depends(get_db),
    _user: User = Depends(_INTERFACE_POLL_ROLES),
    tenant_id: uuid.UUID | None = Depends(get_tenant_scope),
):
    device = _get_scoped_device(db, device_id, tenant_id)
    override = (
        db.query(GnmiInterfacePollingOverride)
        .filter(
            GnmiInterfacePollingOverride.device_id == device_id,
            GnmiInterfacePollingOverride.if_descr == if_descr,
        )
        .first()
    )
    if override is not None:
        db.delete(override)
        db.commit()
    return _polling_status(device, if_descr, None)


@router.post("/devices/{device_id}/credentials")
def set_gnmi_credentials(
    device_id: uuid.UUID,
    payload: GnmiCredentials,
    db: Session = Depends(get_db),
    _user: User = Depends(get_current_user),
):
    device = db.query(Device).filter(Device.id == device_id).first()
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")
    device.gnmi_username = payload.username
    credential_service.set_gnmi_password(device, payload.password)
    db.commit()
    return {"status": "ok"}
