"""SNMP Monitoring / Health Dashboard API.

Read endpoints (latest reading, history, health summaries, alerts feed) are
open to any authenticated user, same as the rest of the dashboard/read
surface. Triggering an on-demand poll is gated the same way manual
rollback/inventory-management is, since it reaches out and talks to the
device over the network.
"""
import datetime
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app.core import vm_client
from app.core.database import get_db
from app.core.deps import get_current_user, get_tenant_scope, require_roles
from app.models.device import Device
from app.models.user import User, UserRole
from app.schemas.metrics import (
    DeviceHealthSummary,
    DeviceMetricRead,
    FleetAvailabilitySummary,
    FleetHealthSummary,
    InterfaceMetricRead,
    InterfaceTrafficRead,
    UnstableDevice,
)
from app.services import metrics_service

router = APIRouter(tags=["metrics"])

POLL_NOW_ROLES = require_roles(UserRole.NETWORK_ADMIN)


def _get_device(db: Session, device_id: uuid.UUID, tenant_id: uuid.UUID | None = None) -> Device:
    device = db.get(Device, device_id)
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")
    # Same tenant-ownership check as app.api.devices.get_device -- without
    # it, any authenticated user could pull another tenant's per-device
    # health/metrics just by guessing/enumerating a device_id.
    if tenant_id is not None and device.tenant_id != tenant_id:
        raise HTTPException(status_code=404, detail="Device not found")
    return device


# --- Fleet-wide (Health Dashboard) ---


@router.get("/metrics/health-summary", response_model=FleetHealthSummary)
def get_fleet_health_summary(
    vendor: str | None = Query(None, description="Scope the rollup to one vendor, e.g. 'juniper'"),
    db: Session = Depends(get_db),
    _=Depends(get_current_user),
):
    """Top-of-dashboard rollup: how many SNMP-monitored devices are
    currently green/yellow/red. Optionally scoped to a single vendor
    (e.g. ?vendor=juniper) so the UI's vendor fleet tabs can reuse this
    endpoint instead of a separate one."""
    return metrics_service.fleet_health_summary(db, vendor=vendor)


@router.get("/metrics/fleet-availability", response_model=FleetAvailabilitySummary)
def get_fleet_availability(
    hours: int = Query(24, ge=1, le=8760, description="Rollup window in hours"),
    db: Session = Depends(get_db),
    _=Depends(get_current_user),
):
    """Classic NOC "how many nines" fleet uptime number, time-weighted
    from DeviceStatusHistory over the requested window (default 24h).
    Also returns the 10 worst-availability devices in the window so the
    dashboard can show what's dragging the number down."""
    return metrics_service.fleet_availability_summary(db, hours=hours)


@router.get("/metrics/unstable-devices", response_model=list[UnstableDevice])
def get_unstable_devices(
    hours: int = Query(24, ge=1, le=8760, description="Rollup window in hours"),
    limit: int = Query(10, ge=1, le=100),
    db: Session = Depends(get_db),
    _=Depends(get_current_user),
):
    """"Top flapping devices" widget: combines reachability flaps +
    interface flaps + config drift events into one ranked instability
    list (see app.services.metrics_service.unstable_devices)."""
    return metrics_service.unstable_devices(db, hours=hours, limit=limit)


@router.get("/metrics/health", response_model=list[DeviceHealthSummary])
def list_all_device_health(
    vendor: str | None = Query(None, description="Only include devices of this vendor, e.g. 'juniper'"),
    db: Session = Depends(get_db),
    _=Depends(get_current_user),
    tenant_id=Depends(get_tenant_scope),
):
    """One card per SNMP-enabled device for the Health Dashboard grid.
    ?vendor=juniper (etc.) narrows the grid to that vendor's fleet --
    handy for spot-checking a vendor that's had OID/parsing issues
    without hunting for its devices in the full mixed-vendor grid."""
    query = db.query(Device).filter(Device.supports_snmp.is_(True))
    if tenant_id is not None:
        query = query.filter(Device.tenant_id == tenant_id)
    if vendor:
        from app.models.device import DeviceVendor

        try:
            query = query.filter(Device.vendor == DeviceVendor(vendor.lower()))
        except ValueError:
            return []
    return [metrics_service.device_health(db, d) for d in query.all()]


@router.get("/devices/{device_id}/health", response_model=DeviceHealthSummary)
def get_device_health(device_id: uuid.UUID, db: Session = Depends(get_db), _=Depends(get_current_user), tenant_id=Depends(get_tenant_scope)):
    """Latest health snapshot for one device (Health Dashboard device
    detail view)."""
    device = _get_device(db, device_id, tenant_id)
    return metrics_service.device_health(db, device)


@router.get("/devices/{device_id}/metrics/latest", response_model=DeviceMetricRead)
def get_latest_metric(device_id: uuid.UUID, db: Session = Depends(get_db), _=Depends(get_current_user), tenant_id=Depends(get_tenant_scope)):
    device = _get_device(db, device_id, tenant_id)
    latest = vm_client.latest_device_metrics(device.id)
    if latest is None:
        raise HTTPException(status_code=404, detail="No metrics recorded yet for this device")
    return latest


@router.get("/devices/{device_id}/metrics/history", response_model=list[DeviceMetricRead])
def get_metric_history(
    device_id: uuid.UUID,
    hours: int = Query(24, ge=1, le=24 * 30),
    limit: int = Query(500, ge=1, le=2000),
    start_at: datetime.datetime | None = Query(None, description="Custom window start (ISO-8601)."),
    end_at: datetime.datetime | None = Query(None, description="Custom window end (ISO-8601)."),
    db: Session = Depends(get_db),
    _=Depends(get_current_user),
    tenant_id=Depends(get_tenant_scope),
):
    """Historical charts for a preset lookback or an exact custom window."""
    device = _get_device(db, device_id, tenant_id)
    if (start_at is None) != (end_at is None):
        raise HTTPException(status_code=422, detail="Provide both start_at and end_at for a custom range.")

    if start_at is not None and end_at is not None:
        start = start_at if start_at.tzinfo else start_at.replace(tzinfo=datetime.timezone.utc)
        end = end_at if end_at.tzinfo else end_at.replace(tzinfo=datetime.timezone.utc)
        now = datetime.datetime.now(datetime.timezone.utc)
        if start >= end:
            raise HTTPException(status_code=422, detail="start_at must be earlier than end_at.")
        if end > now:
            raise HTTPException(status_code=422, detail="end_at cannot be in the future.")
        if start < now - datetime.timedelta(days=30) or end - start > datetime.timedelta(days=30):
            raise HTTPException(status_code=422, detail="Custom metric history is limited to the last 30 days.")
        return metrics_service.metric_history(
            db, device.id, hours=hours, limit=limit, start_at=start, end_at=end
        )

    return metrics_service.metric_history(db, device.id, hours=hours, limit=limit)


@router.get("/devices/{device_id}/interfaces/metrics/history", response_model=list[InterfaceMetricRead])
def get_interface_metric_history(
    device_id: uuid.UUID,
    if_descr: str = Query(..., description="The physical interface if_descr"),
    hours: int = Query(24, ge=1, le=24 * 30),
    limit: int = Query(500, ge=1, le=2000),
    db: Session = Depends(get_db),
    _=Depends(get_current_user),
    tenant_id=Depends(get_tenant_scope),
):
    device = _get_device(db, device_id, tenant_id)
    return metrics_service.interface_metric_history(db, device.id, if_descr, hours=hours, limit=limit)


@router.get("/devices/{device_id}/interfaces/traffic", response_model=InterfaceTrafficRead)
def get_interface_traffic(
    device_id: uuid.UUID,
    if_descr: str = Query(..., min_length=1, description="The interface's if_descr (SNMP ifDescr)"),
    hours: int = Query(24, ge=1, le=24 * 30),
    limit: int = Query(500, ge=10, le=2000),
    db: Session = Depends(get_db),
    _=Depends(get_current_user),
    tenant_id=Depends(get_tenant_scope),
):
    """Per-interface traffic detail: current Rx/Tx rate and utilization,
    a time series for the window, and avg/peak/95th-percentile/total
    aggregates -- what the Interfaces tab shows when an interface is
    clicked. Returns an empty series (not 404) for an interface that has
    no recorded samples yet.
    """
    device = _get_device(db, device_id, tenant_id)
    # A gNMI-streaming device has sub-minute samples worth showing; SNMP-only
    # devices poll about once a minute, so a finer step would only repeat
    # the same reading.
    min_step = 15 if getattr(device, "supports_gnmi", False) else 60
    return metrics_service.interface_traffic(
        db, device.id, if_descr, hours=hours, limit=limit, min_step_seconds=min_step
    )


@router.get("/devices/{device_id}/metrics/interfaces", response_model=list[InterfaceMetricRead])
def get_latest_interface_metrics(device_id: uuid.UUID, db: Session = Depends(get_db), _=Depends(get_current_user), tenant_id=Depends(get_tenant_scope)):
    """Latest per-interface bandwidth/error reading for every interface
    with at least one recorded poll -- the Interfaces tab's utilization
    breakdown (see app.models.interface_metric.InterfaceMetric). Works
    identically for Cisco and Juniper: both are read via the standard
    IF-MIB ifTable/ifXTable, with no vendor-specific OID handling
    needed here.

    Returns [] rather than 404 when nothing's been polled yet -- an
    unpolled device's Interfaces tab should render an empty state, not
    an error.
    """
    device = _get_device(db, device_id, tenant_id)
    rows = vm_client.latest_interface_metrics(device.id)
    return metrics_service.merge_interface_rows_by_descr(rows)


@router.post("/devices/{device_id}/metrics/poll", response_model=DeviceMetricRead)
def poll_device_now(device_id: uuid.UUID, db: Session = Depends(get_db), current_user: User = Depends(POLL_NOW_ROLES), tenant_id=Depends(get_tenant_scope)):
    """On-demand SNMP poll (outside the regular Celery interval) -- e.g. a
    "Refresh now" button on the device's health detail view."""
    device = _get_device(db, device_id, tenant_id)
    try:
        return metrics_service.poll_device_via_gateway_or_inprocess(db, device, requested_by=current_user.email)
    except metrics_service.SnmpNotConfiguredError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except metrics_service.credential_service.CredentialNotFoundError as exc:
        raise HTTPException(status_code=409, detail=str(exc))