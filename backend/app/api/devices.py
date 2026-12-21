import asyncio
import datetime
import json
import logging
import uuid
from concurrent.futures import ThreadPoolExecutor

from fastapi import APIRouter, Depends, HTTPException, Query, UploadFile
from fastapi.responses import StreamingResponse
from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.core import vm_client
from app.core.database import get_db
from app.core.deps import (
    get_current_user,
    get_tenant_scope,
    require_opa_authz,
    require_pin_step_up,
    require_roles,
)
from app.models.alert import Alert
from app.models.alert_snooze import AlertSnooze
from app.models.audit_log import AuditLog
from app.models.change_request import ChangeRequest
from app.models.config_drift import ConfigDrift
from app.models.deployment import Deployment, DeploymentLog, HealthCheckResult
from app.models.device import Device, DeviceStatus
from app.models.device_status_history import DeviceStatusHistory
from app.models.discovered_neighbor import DiscoveredNeighbor
from app.models.firmware_upgrade import FirmwareUpgrade
from app.models.flow_record import FlowRecord
from app.models.golden_config import GoldenConfig
from app.models.interface_alert_config import InterfaceAlertConfig
from app.models.interface_status import InterfaceStatus
from app.models.maintenance_window import MaintenanceWindow
from app.models.network_discovery import DiscoveredHost
from app.models.path_trace import PathHop, PathTrace
from app.models.physical_location import PhysicalLocation
from app.models.protocol_operation import ProtocolOperation
from app.models.recurring_maintenance_schedule import RecurringMaintenanceSchedule
from app.models.snapshot import ConfigSnapshot
from app.models.syslog_message import SyslogMessage
from app.models.terminal_session_recording import TerminalSessionRecording
from app.models.user import User, UserRole
from app.schemas.device import (
    BulkDeviceAction,
    BulkDeviceActionRequest,
    BulkDeviceActionResult,
    BulkDiagnosticDeviceResult,
    BulkDiagnosticOperation,
    BulkDiagnosticRequest,
    BulkDiagnosticResponse,
    CloudCredentialsUpdate,
    ConnectionDiagnosticStep,
    ConnectionTestAndFixResult,
    DeviceCreate,
    DeviceCsvImportResult,
    DeviceDiscoveryResult,
    DeviceRead,
    DeviceUpdate,
    SnmpCredentialsUpdate,
    SnmpTestResult,
    SshCredentialsUpdate,
    SshTestResult,
)
from app.schemas.interface_status import InterfaceCurrentStatus, InterfaceStatusRead
from app.schemas.physical_location import (
    PhysicalLocationBlockCreate,
    PhysicalLocationDataCenterCreate,
    PhysicalLocationRackCreate,
    PhysicalLocationRename,
)
from app.schemas.rollback import (
    PartialRollbackPreviewResponse,
    PartialRollbackRequest,
    RollbackPreviewResponse,
    RollbackRequest,
    RollbackResponse,
    RollbackSection,
    SnapshotSummary,
)
from app.services import (
    audit_service,
    credential_service,
    device_csv_service,
    device_overview_service,
    eol_service,
    event_bus,
    metrics_service,
    netbox_service,
    protocol_manager,
    reachability_service,
    rollback_service,
    snmp_service,
)
from app.services.health_monitor import ALL_CHECKS
from app.tasks import run_deployment_pipeline_task

router = APIRouter(prefix="/devices", tags=["devices"])
logger = logging.getLogger(__name__)

# Only Network Administrators manage inventory (FR-2 + RBAC); everyone authenticated can read it.
INVENTORY_MANAGER_ROLES = require_roles(UserRole.NETWORK_ADMIN)


def _poll_snmp_best_effort(db: Session, device: Device) -> None:
    """Fire an immediate SNMP poll via the Celery worker (instead of
    blocking the API thread). This ensures that dashboard telemetry is
    updated smoothly without delaying the device create/update response.
    """
    try:
        from app.tasks import snmp_poll_task
        snmp_poll_task.delay(str(device.id))
    except Exception:
        pass


def _persist_discovered_neighbors(db: Session, device_id: uuid.UUID, discovery_result: dict) -> None:
    """Writes LLDP/CDP neighbor rows from a discovery result into the
    ``discovered_neighbors`` table so topology_service.build_topology() can
    emit confirmed link edges on the Topology page.

    A fresh discovery run replaces all prior rows for this device (this table
    is a live snapshot of *current* adjacency, not an audit trail -- see the
    DiscoveredNeighbor model docstring). Only neighbors that at least have a
    non-empty identifier are stored; completely empty rows from a partial MIB
    walk are skipped.

    ``neighbor_device_id`` is resolved best-effort by matching the neighbor's
    reported system name against managed Device hostnames and IP addresses --
    the same lookup topology_service would have to do itself. A neighbor that
    isn't in the inventory is still persisted (so the raw name shows in the
    Discovery UI) but has ``neighbor_device_id=NULL``, which means topology
    won't draw an edge for it (we can't connect an unknown device).
    """
    # Build a lookup of all managed devices so neighbour resolution is O(1)
    # rather than one SELECT per neighbor row.
    all_devices = db.query(Device).all()
    by_hostname: dict[str, uuid.UUID] = {
        (d.hostname or "").lower(): d.id for d in all_devices if d.hostname
    }
    by_ip: dict[str, uuid.UUID] = {
        d.ip_address: d.id for d in all_devices if d.ip_address
    }

    def _resolve_neighbor_id(name: str | None) -> uuid.UUID | None:
        if not name:
            return None
        key = name.strip().lower()
        # Try exact hostname match first (most reliable), then IP.
        match = by_hostname.get(key)
        if match:
            return match
        # Some LLDP implementations advertise the management IP as the
        # chassis/system name -- try it as an IP address too.
        match = by_ip.get(key)
        if match:
            return match
        # Some neighbors report an FQDN (e.g. "core-sw1.corp.example.com")
        # while NetGuard's inventory has the short hostname ("core-sw1"),
        # or vice versa -- a real adjacency that was silently dropping to
        # neighbor_device_id=NULL (and therefore no topology edge) purely
        # over a domain-suffix mismatch. Compare short-name-only as a
        # last resort before giving up.
        short_key = key.split(".", 1)[0]
        if short_key != key:
            match = by_hostname.get(short_key)
            if match:
                return match
        for hostname, device_id in by_hostname.items():
            if hostname.split(".", 1)[0] == short_key:
                return device_id
        return None

    # Wipe stale rows for this device before inserting fresh ones.
    db.query(DiscoveredNeighbor).filter(
        DiscoveredNeighbor.device_id == device_id
    ).delete(synchronize_session=False)

    new_rows: list[DiscoveredNeighbor] = []

    for lldp in discovery_result.get("lldp_neighbors") or []:
        name = lldp.get("neighbor_name") or ""
        if not name and not lldp.get("neighbor_chassis_id"):
            continue  # nothing to identify the neighbor -- skip
        neighbor_device_id = _resolve_neighbor_id(name)
        neighbor_port = lldp.get("neighbor_port")
        # The neighbor advertised its port as a bare ifIndex (LLDP
        # PortID subtype local(7), Junos's default) rather than a name
        # -- see snmp_service._discover_lldp_neighbors. That ifIndex is
        # only meaningful *on the neighbor itself*, so if the neighbor
        # is already a managed device with SNMP configured, resolve it
        # by walking that neighbor's own ifDescr table -- this is the
        # same reason local_port needed a same-device ifIndex->name
        # lookup, just against the other end of the link. Best-effort:
        # any failure just leaves the raw ifIndex shown, same as before.
        if lldp.get("neighbor_port_is_ifindex") and neighbor_device_id:
            neighbor_device = next((d for d in all_devices if d.id == neighbor_device_id), None)
            if neighbor_device and neighbor_device.snmp_version:
                try:
                    auth = metrics_service.build_snmp_auth(neighbor_device)
                    neighbor_port = snmp_service.resolve_ifindex_port_name(
                        neighbor_device.ip_address, auth, neighbor_port
                    )
                except Exception:
                    pass
        new_rows.append(
            DiscoveredNeighbor(
                device_id=device_id,
                protocol="lldp",
                # Prefer the resolved real interface name (see
                # snmp_service._resolve_lldp_local_port_names); only
                # falls back to the raw LLDP local-port-number bookkeeping
                # value when that lookup couldn't resolve a name.
                local_port=str(lldp.get("local_port") or lldp.get("local_port_index") or ""),
                neighbor_name=name or lldp.get("neighbor_chassis_id"),
                neighbor_port=neighbor_port,
                neighbor_device_id=neighbor_device_id,
                neighbor_chassis_id=lldp.get("neighbor_chassis_id"),
                neighbor_sys_desc=lldp.get("neighbor_sys_desc"),
            )
        )

    for cdp in discovery_result.get("cdp_neighbors") or []:
        name = cdp.get("neighbor_id") or ""
        if not name:
            continue
        new_rows.append(
            DiscoveredNeighbor(
                device_id=device_id,
                protocol="cdp",
                # Prefer the resolved real interface name (ifDescr lookup
                # in snmp_service._discover_cdp_neighbors); falls back to
                # the raw ifIndex only if that lookup failed.
                local_port=str(cdp.get("local_port") or cdp.get("local_if_index") or ""),
                neighbor_name=name,
                neighbor_port=cdp.get("neighbor_port"),
                neighbor_platform=cdp.get("neighbor_platform"),
                neighbor_device_id=_resolve_neighbor_id(name),
            )
        )

    for row in new_rows:
        db.add(row)


# Rollback carries the same authority as approving a change (both bypass
# the normal validation/approval queue), so it's gated the same way.
ROLLBACK_ROLES = require_roles(UserRole.NETWORK_ADMIN)


@router.get("", response_model=list[DeviceRead])
def list_devices(db: Session = Depends(get_db), _=Depends(get_current_user), tenant_id=Depends(get_tenant_scope)):
    q = db.query(Device)
    # tenant_id is None only for MSP staff (see get_tenant_scope) -- they
    # see every tenant's devices here; everyone else only sees their own.
    if tenant_id is not None:
        q = q.filter(Device.tenant_id == tenant_id)
    devices = q.all()

    # Bulk-fetch health + open-alert counts for the WHOLE fleet in two
    # queries total (not one per device) so the list view can show
    # health/alert state on every row without the per-device API calls
    # the expand-to-see-it pattern used to require -- see
    # DeviceRead.health_score's docstring and metrics_service.fleet_health_summary,
    # which uses the same vm_client.fleet_latest_health() bulk query.
    from sqlalchemy import func as _func

    from app.core.vm_client import fleet_latest_health
    from app.models.alert import Alert, AlertSeverity

    health_by_device = fleet_latest_health()

    alert_rows = (
        db.query(Alert.device_id, Alert.severity, _func.count(Alert.id))
        .filter(
            Alert.resolved.is_(False),
            Alert.ignored_by_rule_id.is_(None),
            Alert.device_id.isnot(None),
        )
        .group_by(Alert.device_id, Alert.severity)
        .all()
    )
    open_counts: dict = {}
    critical_counts: dict = {}
    for device_id, severity, count in alert_rows:
        open_counts[device_id] = open_counts.get(device_id, 0) + count
        if severity == AlertSeverity.CRITICAL:
            critical_counts[device_id] = critical_counts.get(device_id, 0) + count

    return [
        DeviceRead.from_device(
            d,
            health=health_by_device.get(d.id),
            open_alert_count=open_counts.get(d.id, 0),
            critical_alert_count=critical_counts.get(d.id, 0),
        )
        for d in devices
    ]


@router.post("", response_model=DeviceRead, status_code=201)
def create_device(payload: DeviceCreate, db: Session = Depends(get_db), user=Depends(INVENTORY_MANAGER_ROLES), tenant_id=Depends(get_tenant_scope)):
    if db.query(Device).filter(Device.hostname == payload.hostname).first():
        raise HTTPException(status_code=400, detail="Device with this hostname already exists")
    data = payload.model_dump()
    data["tags"] = json.dumps(data["tags"]) if data.get("tags") else None
    data["custom_fields"] = json.dumps(data["custom_fields"]) if data.get("custom_fields") else None
    device = Device(**data)
    # An MSP-staff creator (tenant_id is None from get_tenant_scope) has
    # no implicit tenant to assign -- for now this leaves the device
    # tenant-less rather than guessing, same as any pre-migration device;
    # a real "create device for tenant X" flow for MSP staff is a
    # follow-up UI decision, not something to silently default here.
    if tenant_id is not None:
        device.tenant_id = tenant_id
    db.add(device)
    db.commit()
    db.refresh(device)

    # Don't make the operator wait for the next SNMP_POLL_INTERVAL_SECONDS
    # sweep -- if the device was added with SNMP already configured, poll
    # it right away so the dashboard / device detail page has telemetry as
    # soon as possible.
    if device.supports_snmp:
        _poll_snmp_best_effort(db, device)

    # Same idea for reachability: don't leave a freshly-added device
    # showing UNKNOWN until the next REACHABILITY_POLL_INTERVAL_SECONDS
    # sweep picks it up. Offloaded to Celery like the SNMP poll above --
    # this used to call reachability_service.check_device(db, device)
    # inline, which runs _tcp_probe's up to 4 sequential port timeouts
    # (~4s) followed by an ICMP fallback (~3s) when a device's mgmt ports
    # are ACL-filtered rather than actively refused, so the request could
    # block for 5+ seconds before "Device.create" ever returned.
    try:
        from app.tasks import reachability_task
        reachability_task.delay(str(device.id))
    except Exception:  # noqa: BLE001 - best-effort, same policy as the SNMP poll above
        pass

    # New node for every open Topology tab -- reachability_service already
    # pushes a status event if it changed device.status, but a brand new
    # device needs its node to appear at all, which that event alone
    # wouldn't trigger (nothing "changed" from Topology's point of view
    # until this fires).
    event_bus.publish_event(
        "device_added", channel=event_bus.TOPOLOGY_CHANNEL, device_id=str(device.id), hostname=device.hostname
    )

    return DeviceRead.from_device(device)


@router.get("/health-checks/catalog")
def get_health_checks_catalog(_=Depends(get_current_user)):
    """Available post-deployment verification tests (SRS 6.9)."""
    return [
        {"name": k, "description": v["label"]}
        for k, v in ALL_CHECKS.items()
    ]


@router.get("/fhrp-fleet")
def get_fleet_fhrp_and_poe(
    db: Session = Depends(get_db),
    _=Depends(get_current_user),
    tenant_id=Depends(get_tenant_scope),
):
    """Persisted fleet-wide HSRP/VRRP/GLBP failover pairs, cross-device
    split-brain anomalies, and PoE switch PSE power budgets."""
    from app.services import fhrp_poe_service

    return fhrp_poe_service.get_fleet_fhrp_summary(db, tenant_id=tenant_id)


@router.get("/locate-endpoint")
def locate_endpoint(
    query: str = Query(..., min_length=2),
    include_trunks: bool = False,
    db: Session = Depends(get_db),
    _=Depends(get_current_user),
    tenant_id=Depends(get_tenant_scope),
):
    """End-host switchport tracker: search by IP, MAC (any format), or port
    name to pinpoint which switch and port an endpoint is attached to."""
    from app.services import mac_tracker_service

    return mac_tracker_service.locate_endpoint(
        db, query, tenant_id=tenant_id, include_trunks=include_trunks
    )


@router.get("/advisories/fleet")
def get_fleet_advisories(
    db: Session = Depends(get_db),
    _=Depends(get_current_user),
    tenant_id=Depends(get_tenant_scope),
):
    """Matches all managed devices against curated vendor PSIRT / CVE advisories."""
    from app.services import advisory_service

    q = db.query(Device)
    if tenant_id is not None:
        q = q.filter(Device.tenant_id == tenant_id)
    return advisory_service.evaluate_fleet_advisories(q.all())


@router.get("/eol-summary")
def get_eol_summary(db: Session = Depends(get_db), _=Depends(get_current_user)):
    """Fleet-wide firmware/hardware EOL rollup for the dashboard badge and
    a dedicated audit view -- how many devices are past vendor End-of-
    Support (the operationally meaningful date -- no more fixes/support
    contracts) or End-of-Life, plus the actual per-device list so an
    operator doesn't have to click through the whole inventory to build
    that list by hand.
    """
    devices = db.query(Device).all()
    eos_devices, eol_devices, unknown_hostnames = [], [], []
    for device in devices:
        status = eol_service.check_device_eol(
            vendor=device.vendor.value if device.vendor else None,
            model=device.model,
            os_version=device.os_version,
        )
        if not status.matched:
            unknown_hostnames.append(device.hostname)
            continue
        entry = {
            "device_id": str(device.id),
            "hostname": device.hostname,
            "platform_label": status.platform_label,
            "eos_date": status.eos_date.isoformat() if status.eos_date else None,
            "eol_date": status.eol_date.isoformat() if status.eol_date else None,
            "days_since_eos": status.days_since_eos,
            "note": status.note,
        }
        if status.is_eol:
            eol_devices.append(entry)
        elif status.is_eos:
            eos_devices.append(entry)

    return {
        "total_devices": len(devices),
        "eos_count": len(eos_devices),
        "eol_count": len(eol_devices),
        "unknown_count": len(unknown_hostnames),
        "eos_devices": eos_devices,
        "eol_devices": eol_devices,
        "unknown_hostnames": unknown_hostnames,
    }


@router.get("/upgrade-plan")
def get_upgrade_plan(db: Session = Depends(get_db), _=Depends(get_current_user)):
    """Fleet-wide firmware *upgrade path* view -- distinct from
    /eol-summary above. That endpoint answers "what's already past
    vendor support"; this one answers the earlier, more useful question
    for planning purposes: "what's not on the platform's recommended
    target version yet", regardless of whether it's EOS/EOL. A device
    can be fully supported and still show up here (it's a few releases
    behind), and a device already past EOS is *also* included here if a
    target is known, since it still needs somewhere to go.

    Grouped by (vendor, platform_label, recommended_target_version) so
    an operator sees "23 Catalyst 2960s need to go to 17.9" as one line
    rather than scrolling 23 individual devices.
    """
    devices = db.query(Device).all()
    groups: dict[tuple[str, str, str], dict] = {}
    up_to_date_count = 0
    no_target_hostnames: list[str] = []

    for device in devices:
        status = eol_service.check_device_eol(
            vendor=device.vendor.value if device.vendor else None,
            model=device.model,
            os_version=device.os_version,
        )
        if not status.matched or not status.recommended_target_version:
            no_target_hostnames.append(device.hostname)
            continue
        if not status.needs_upgrade:
            up_to_date_count += 1
            continue

        key = (device.vendor.value if device.vendor else "unknown", status.platform_label, status.recommended_target_version)
        group = groups.setdefault(key, {
            "vendor": key[0],
            "platform_label": key[1],
            "recommended_target_version": key[2],
            "devices": [],
        })
        group["devices"].append({
            "device_id": str(device.id),
            "hostname": device.hostname,
            "current_os_version": device.os_version,
            "is_eos": status.is_eos,
            "is_eol": status.is_eol,
        })

    upgrade_groups = sorted(groups.values(), key=lambda g: len(g["devices"]), reverse=True)
    needs_upgrade_count = sum(len(g["devices"]) for g in upgrade_groups)

    return {
        "total_devices": len(devices),
        "needs_upgrade_count": needs_upgrade_count,
        "up_to_date_count": up_to_date_count,
        "no_target_count": len(no_target_hostnames),
        "upgrade_groups": upgrade_groups,
        "no_target_hostnames": no_target_hostnames,
    }


@router.post("/netbox-sync")
def sync_from_netbox(
    dry_run: bool = Query(False, description="Preview the sync without writing any changes"),
    db: Session = Depends(get_db),
    current_user: User = Depends(INVENTORY_MANAGER_ROLES),
):
    """Pull-syncs the device inventory from NetBox (see
    app.services.netbox_service) -- devices are matched/updated by
    netbox_id (falling back to hostname for a device that predates this
    sync), created if new, and never deleted here (a device removed from
    NetBox stays in NetGuard until someone explicitly removes it, since
    it may still have deployment/drift/audit history worth keeping).
    """
    try:
        result = netbox_service.sync_devices(db, dry_run=dry_run)
    except netbox_service.NetBoxSyncError as exc:
        raise HTTPException(status_code=502, detail=str(exc))

    if not dry_run and (result["created"] or result["updated"]):
        audit_service.record_event(
            db, actor=current_user.email, tenant_id=current_user.tenant_id, action="NetBox Sync", result="Success",
            detail=(
                f"Created {len(result['created'])}, updated {len(result['updated'])}, "
                f"skipped {len(result['skipped'])} (of {result['netbox_devices_seen']} seen)."
            ),
        )
    return result


@router.get("/export")
def export_devices_csv(db: Session = Depends(get_db), _=Depends(get_current_user)):
    """Plain-CSV export of the device inventory -- for orgs that don't
    run NetBox (see /netbox-sync above), or just want a spreadsheet to
    bulk-edit and re-import via POST /devices/import.
    """
    devices = db.query(Device).order_by(Device.hostname).all()
    csv_text = device_csv_service.export_devices_csv(devices)
    return StreamingResponse(
        iter([csv_text]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=devices_export.csv"},
    )


@router.get("/import/template.xlsx")
def download_devices_excel_template(_=Depends(get_current_user)):
    from app.services import excel_import_service

    data = excel_import_service.build_devices_template_xlsx()
    return StreamingResponse(
        iter([data]),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename=netguard_devices_template.xlsx"},
    )


@router.post("/import/excel")
async def import_devices_excel(
    file: UploadFile,
    db: Session = Depends(get_db),
    current_user: User = Depends(INVENTORY_MANAGER_ROLES),
    _opa: User = Depends(require_opa_authz("device:write")),
):
    from app.services import excel_import_service

    if not (file.filename or "").lower().endswith(".xlsx"):
        raise HTTPException(status_code=400, detail="Please upload an .xlsx Excel file.")
    content = await file.read()
    try:
        result = excel_import_service.import_devices_xlsx(db, content)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    audit_service.record_event(
        db,
        actor=current_user.email,
        tenant_id=current_user.tenant_id,
        action="Device Excel Import",
        result="Completed",
        detail=f"created={len(result['created'])} updated={len(result['updated'])} errors={len(result['errors'])}",
    )
    return result


@router.post("/import", response_model=DeviceCsvImportResult)
def import_devices_csv(
    file: UploadFile,
    db: Session = Depends(get_db),
    current_user: User = Depends(INVENTORY_MANAGER_ROLES),
):
    """Bulk CSV import -- creates devices whose hostname doesn't already
    exist, updates ones that do (matched by hostname, same convention as
    /netbox-sync). See app.services.device_csv_service.CSV_FIELDS for the
    accepted columns; only `hostname` (and `ip_address` for new rows) are
    required, everything else is optional and left unchanged on update
    if left blank.
    """
    raw = file.file.read()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise HTTPException(status_code=400, detail="File must be UTF-8 encoded CSV")

    try:
        result = device_csv_service.import_devices_csv(db, text)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    if result["created"] or result["updated"]:
        audit_service.record_event(
            db,
            actor=current_user.email, tenant_id=current_user.tenant_id,
            action="CSV Import",
            result="Success",
            detail=(
                f"Created {len(result['created'])}, updated {len(result['updated'])}, "
                f"{len(result['errors'])} row error(s) (of {result['total_rows']} rows)."
            ),
        )
    return result


@router.post("/bulk/diagnostics", response_model=BulkDiagnosticResponse)
async def bulk_device_diagnostics(
    payload: BulkDiagnosticRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(
        require_roles(UserRole.NETWORK_ADMIN, UserRole.NETWORK_ENGINEER, UserRole.NOC_ENGINEER)
    ),
    tenant_id=Depends(get_tenant_scope),
):
    """Runs an allowlisted read-only Device Gateway operation on up to ten devices."""
    from app.schemas.device_job import DeviceOperation
    from app.services import device_job_service
    from app.services.device_job_service import (
        DeviceJobFailedError,
        DeviceJobTimeoutError,
    )

    operation_map = {
        BulkDiagnosticOperation.GET_FACTS: DeviceOperation.GET_FACTS,
        BulkDiagnosticOperation.GET_BGP_NEIGHBORS: DeviceOperation.GET_BGP_NEIGHBORS,
        BulkDiagnosticOperation.GET_OSPF_NEIGHBORS: DeviceOperation.GET_OSPF_NEIGHBORS,
        BulkDiagnosticOperation.GET_VPN_STATUS: DeviceOperation.GET_VPN_STATUS,
    }
    query = db.query(Device).filter(Device.id.in_(payload.device_ids))
    if tenant_id is not None:
        query = query.filter(Device.tenant_id == tenant_id)
    devices = {device.id: device for device in query.all()}
    semaphore = asyncio.Semaphore(5)

    async def execute(device: Device) -> BulkDiagnosticDeviceResult:
        async with semaphore:
            try:
                job_result = await device_job_service.submit_job(
                    tenant_id=str(device.tenant_id),
                    device_id=str(device.id),
                    operation=operation_map[payload.operation],
                    params={},
                    requested_by=str(current_user.id),
                    timeout_seconds=20,
                )
                output = job_result.output or ""
                output_truncated = len(output) > 20_000
                return BulkDiagnosticDeviceResult(
                    device_id=device.id,
                    hostname=device.hostname,
                    success=job_result.success,
                    output=output[:20_000],
                    error=job_result.error,
                    executed_at=job_result.executed_at,
                    protocol=job_result.protocol,
                    execution_time_ms=job_result.execution_time_ms,
                    output_truncated=output_truncated,
                )
            except DeviceJobTimeoutError as exc:
                error = str(exc) or "Device Gateway timed out"
            except DeviceJobFailedError as exc:
                error = exc.error or "Device operation failed"
            except Exception:
                logger.exception("Bulk diagnostic failed unexpectedly for device %s", device.id)
                error = "Unexpected diagnostic error; see API logs"
            return BulkDiagnosticDeviceResult(
                device_id=device.id,
                hostname=device.hostname,
                success=False,
                error=error,
            )

    async def execute_or_report_missing(device_id: uuid.UUID) -> BulkDiagnosticDeviceResult:
        device = devices.get(device_id)
        if device is None:
            return BulkDiagnosticDeviceResult(
                device_id=device_id,
                success=False,
                error="Device not found or outside your tenant",
            )
        return await execute(device)

    results = await asyncio.gather(*(execute_or_report_missing(device_id) for device_id in payload.device_ids))
    succeeded_count = sum(result.success for result in results)
    failed_count = len(results) - succeeded_count
    audit_service.record_event(
        db,
        actor=current_user.email,
        tenant_id=current_user.tenant_id,
        action=f"Bulk diagnostic: {payload.operation.value}",
        result="Success" if failed_count == 0 else ("Partial" if succeeded_count else "Failed"),
        detail=f"{succeeded_count} succeeded, {failed_count} failed out of {len(results)} selected device(s).",
    )
    return BulkDiagnosticResponse(
        operation=payload.operation,
        requested_count=len(results),
        succeeded_count=succeeded_count,
        failed_count=failed_count,
        results=results,
    )


@router.post("/bulk", response_model=BulkDeviceActionResult)
def bulk_device_action(
    payload: BulkDeviceActionRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(INVENTORY_MANAGER_ROLES),
    tenant_id=Depends(get_tenant_scope),
):
    """Applies one action to many devices at once from the Inventory
    page's multi-select toolbar. See BulkDeviceActionRequest docstring
    for the `params` shape each action expects.
    """
    query = db.query(Device).filter(Device.id.in_(payload.device_ids))
    if tenant_id is not None:
        query = query.filter(Device.tenant_id == tenant_id)
    devices = query.all()
    found = {d.id: d for d in devices}
    missing = set(payload.device_ids) - set(found.keys())
    failed: dict[str, str] = {str(m): "Device not found" for m in missing}
    affected: list[uuid.UUID] = []
    detail: str | None = None
    change_request_id: uuid.UUID | None = None

    if payload.action == BulkDeviceAction.MOVE_GROUP:
        group_id = payload.params.get("group_id")
        if group_id:
            from app.models.device_group import DeviceGroup

            if not db.get(DeviceGroup, group_id):
                raise HTTPException(status_code=400, detail="Target group not found")
        for device in devices:
            device.group_id = group_id
            affected.append(device.id)
        db.commit()
        detail = f"Moved {len(affected)} device(s) to group {group_id or '(none)'}"

    elif payload.action == BulkDeviceAction.ASSIGN_TAGS:
        new_tags = [str(t) for t in payload.params.get("tags", [])]
        mode = payload.params.get("mode", "add")
        for device in devices:
            existing: list[str] = []
            if device.tags:
                try:
                    parsed = json.loads(device.tags)
                    if isinstance(parsed, list):
                        existing = parsed
                except (ValueError, TypeError):
                    existing = []
            merged = sorted(set(new_tags)) if mode == "replace" else sorted(set(existing) | set(new_tags))
            device.tags = json.dumps(merged) if merged else None
            affected.append(device.id)
        db.commit()
        detail = f"{'Replaced' if mode == 'replace' else 'Added'} tags on {len(affected)} device(s)"

    elif payload.action == BulkDeviceAction.SET_LIFECYCLE_STATE:
        from app.models.device import DeviceLifecycleState

        raw_state = payload.params.get("lifecycle_state")
        try:
            state = DeviceLifecycleState(raw_state)
        except ValueError:
            raise HTTPException(status_code=400, detail=f"Invalid lifecycle_state: {raw_state}")
        for device in devices:
            device.lifecycle_state = state
            affected.append(device.id)
        db.commit()
        detail = f"Set lifecycle_state={state.value} on {len(affected)} device(s)"

    elif payload.action == BulkDeviceAction.ADD_MAINTENANCE_WINDOW:
        from app.models.maintenance_window import MaintenanceScope, MaintenanceWindow

        name = payload.params.get("name") or "Bulk maintenance window"
        reason = payload.params.get("reason")
        starts_at_raw = payload.params.get("start") or payload.params.get("starts_at")
        ends_at_raw = payload.params.get("end") or payload.params.get("ends_at")
        if not starts_at_raw or not ends_at_raw:
            raise HTTPException(status_code=400, detail="start and end are required")
        try:
            starts_at = datetime.datetime.fromisoformat(str(starts_at_raw))
            ends_at = datetime.datetime.fromisoformat(str(ends_at_raw))
        except ValueError:
            raise HTTPException(status_code=400, detail="start/end must be ISO 8601 datetimes")
        for device in devices:
            window = MaintenanceWindow(
                name=name,
                reason=reason,
                scope=MaintenanceScope.DEVICE,
                device_id=device.id,
                starts_at=starts_at,
                ends_at=ends_at,
                created_by=current_user.email,
            )
            db.add(window)
            affected.append(device.id)
        db.commit()
        detail = f"Created {len(affected)} maintenance window(s)"

    elif payload.action == BulkDeviceAction.APPLY_CONFIG_TEMPLATE:
        if not devices:
            raise HTTPException(status_code=400, detail="No valid devices selected")
        template_id = payload.params.get("template_id")
        if not template_id:
            raise HTTPException(status_code=400, detail="template_id is required")

        from app.api.change_requests import create_change_request
        from app.api.config_templates import _get_template, _render
        from app.models.change_request import ChangePriority
        from app.schemas.change_request import ChangeRequestCreate

        template = _get_template(db, uuid.UUID(str(template_id)))
        rendered, _version = _render(db, template, payload.params.get("variables", {}), None)

        device_id_list = list(found.keys())
        cr_payload = ChangeRequestCreate(
            device_id=device_id_list[0],
            additional_device_ids=device_id_list[1:],
            priority=ChangePriority(payload.params.get("priority", "medium")),
            description=payload.params.get("description") or f"Bulk apply template '{template.name}'",
            business_justification=payload.params.get("business_justification"),
            proposed_config=rendered,
        )
        cr = create_change_request(cr_payload, db=db, current_user=current_user)
        change_request_id = cr.id
        affected = device_id_list
        detail = f"Created change request {cr.id} covering {len(affected)} device(s)"

    elif payload.action == BulkDeviceAction.ROTATE_CREDENTIALS:
        if not devices:
            raise HTTPException(status_code=400, detail="No valid devices selected")

        ssh_username = payload.params.get("ssh_username")
        ssh_password = payload.params.get("ssh_password")
        snmp_community = payload.params.get("snmp_community")
        snmp_v3_auth_key = payload.params.get("snmp_v3_auth_key")
        snmp_v3_priv_key = payload.params.get("snmp_v3_priv_key")

        if (
            ssh_username is None
            and ssh_password is None
            and snmp_community is None
            and snmp_v3_auth_key is None
            and snmp_v3_priv_key is None
        ):
            raise HTTPException(
                status_code=400,
                detail="At least one of ssh_username, ssh_password, snmp_community, "
                "snmp_v3_auth_key, snmp_v3_priv_key is required",
            )

        rotated_ssh = ssh_username is not None or ssh_password is not None
        rotated_snmp = snmp_community is not None or snmp_v3_auth_key is not None or snmp_v3_priv_key is not None

        for device in devices:
            if ssh_username is not None:
                device.ssh_username = ssh_username
            if ssh_password is not None:
                credential_service.set_ssh_password(device, ssh_password)
            if rotated_snmp:
                credential_service.set_snmp_credentials(
                    device,
                    community=snmp_community,
                    v3_auth_key=snmp_v3_auth_key,
                    v3_priv_key=snmp_v3_priv_key,
                )
            if not rotated_snmp and ssh_password is None and ssh_username is not None:
                # Username-only change still counts as a credential
                # rotation for countdown purposes.
                device.credentials_rotated_at = datetime.datetime.now(datetime.timezone.utc)
            affected.append(device.id)
        db.commit()

        rotated_what = ", ".join(
            filter(None, [rotated_ssh and "SSH", rotated_snmp and "SNMP"])
        )
        detail = f"Rotated {rotated_what} credential(s) on {len(affected)} device(s)"

    else:
        raise HTTPException(status_code=400, detail=f"Unsupported action: {payload.action}")

    if detail:
        audit_service.record_event(
            db, actor=current_user.email, tenant_id=current_user.tenant_id, action=f"Bulk {payload.action.value}", result="Success", detail=detail
        )

    return BulkDeviceActionResult(
        action=payload.action,
        affected_device_ids=affected,
        failed=failed,
        detail=detail,
        change_request_id=change_request_id,
    )


@router.get("/credentials/expiry")
def list_credential_expiry(
    status: str | None = Query(
        None, description="Filter: ok | due_soon | overdue | unknown"
    ),
    policy_days: int = Query(credential_service.DEFAULT_ROTATION_POLICY_DAYS, ge=1, le=3650),
    db: Session = Depends(get_db),
    _=Depends(get_current_user),
):
    """Fleet-wide credential-expiry countdown -- backs the badge shown on
    the device list and a dedicated "credentials due for rotation" view,
    so rotation happens proactively ahead of the policy deadline instead
    of reactively after a lockout. See
    app.services.credential_service.credential_expiry for the per-device
    calculation and status thresholds.
    """
    devices = db.query(Device).order_by(Device.hostname).all()
    results = []
    for device in devices:
        badge = credential_service.credential_expiry(device, policy_days=policy_days)
        if status and badge["status"] != status:
            continue
        results.append(
            {
                "device_id": device.id,
                "hostname": device.hostname,
                **badge,
            }
        )
    return results


@router.get("/{device_id}", response_model=DeviceRead)
def get_device(device_id: uuid.UUID, db: Session = Depends(get_db), _=Depends(get_current_user), tenant_id=Depends(get_tenant_scope)):
    device = db.get(Device, device_id)
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")
    # Same rule as list_devices: a non-MSP-staff user reaching for another
    # tenant's device by ID gets 404, not 403 -- doesn't confirm the
    # device exists at all to someone who shouldn't see it.
    if tenant_id is not None and device.tenant_id != tenant_id:
        raise HTTPException(status_code=404, detail="Device not found")
    return DeviceRead.from_device(device)


@router.get("/{device_id}/overview")
def get_device_overview(
    device_id: uuid.UUID,
    hours: int = Query(72, ge=1, le=24 * 30, description="Lookback window for counts + timeline"),
    db: Session = Depends(get_db),
    _=Depends(get_current_user),
):
    """Unified "why is this device unhealthy" payload for the device
    detail panel: live health, recent per-source counts (alerts, drift,
    notable syslog, deployments), and a single merged timeline built by
    app.services.device_overview_service. Exists so the frontend doesn't
    have to make four separate calls (Health, Drift, Syslog Viewer,
    Deployments) and stitch them together client-side just to answer
    "what happened to this device recently".
    """
    device = db.get(Device, device_id)
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")
    overview = device_overview_service.build_device_overview(db, device, hours=hours)
    overview["credential_expiry"] = credential_service.credential_expiry(device)
    return overview


@router.patch("/{device_id}", response_model=DeviceRead)
def update_device(
    device_id: uuid.UUID,
    payload: DeviceUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(INVENTORY_MANAGER_ROLES),
    _opa: User = Depends(require_opa_authz("device:write")),
    tenant_id=Depends(get_tenant_scope),
):
    """Partial update -- e.g. enabling SNMP monitoring on a device that was
    added before its community string / SNMPv3 credentials were set up, or
    moving a device to a new data center/rack from the Groups page (drag-drop
    or bulk move). Only fields present in the request body are changed.
    """
    device = db.get(Device, device_id)
    if not device or (tenant_id is not None and device.tenant_id != tenant_id):
        raise HTTPException(status_code=404, detail="Device not found")

    updates = payload.model_dump(exclude_unset=True)
    if "hostname" in updates and updates["hostname"] != device.hostname:
        if db.query(Device).filter(Device.hostname == updates["hostname"]).first():
            raise HTTPException(status_code=400, detail="Device with this hostname already exists")

    was_snmp_enabled = device.supports_snmp
    previous_status = device.status
    # Snapshot before-values for every field actually being changed, so the
    # audit entry can say what moved rather than just that "something" did.
    before = {field: getattr(device, field, None) for field in updates}
    hostname_for_log = device.hostname

    for field, value in updates.items():
        if field in ("tags", "custom_fields"):
            # Same reasoning as enabled_health_checks below: these are
            # Text columns storing JSON, but DeviceUpdate exposes them
            # deserialized (list[str] / dict[str,str]) for a sane API
            # shape.
            setattr(device, field, json.dumps(value) if value else None)
        elif field == "enabled_health_checks":
            # Device.enabled_health_checks is a Text column storing a
            # JSON-encoded list (see DeviceRead.from_device / schemas/device.py).
            # `value` here is the deserialized list[str] | None from
            # DeviceUpdate -- it must be re-serialized before it's written,
            # otherwise a raw list gets shoved into the Text column and the
            # very next read (`json.loads` on a non-string) silently fails,
            # falls back to None, and the operator's selection appears to
            # have vanished/reverted to "run everything" the moment they
            # navigate away and back.
            import json as _json

            setattr(device, field, _json.dumps(value) if value else None)
        elif field == "manual_degraded":
            setattr(device, field, bool(value))
        else:
            setattr(device, field, value)

    if "manual_degraded" in updates and device.status != DeviceStatus.OFFLINE:
        requested_status = DeviceStatus.DEGRADED if device.manual_degraded else DeviceStatus.ONLINE
        if requested_status != device.status:
            db.add(
                DeviceStatusHistory(
                    device_id=device.id,
                    status=requested_status,
                    previous_status=device.status,
                )
            )
            device.status = requested_status

    try:
        db.commit()
        db.refresh(device)
    except Exception as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=f"Failed to update device: {exc}")

    if device.supports_snmp and not was_snmp_enabled:
        _poll_snmp_best_effort(db, device)

    if device.status != previous_status:
        event_bus.publish_event(
            "device_status_changed",
            channel=event_bus.TOPOLOGY_CHANNEL,
            device_id=str(device.id),
            status=device.status.value,
        )

    if "data_center" in updates or "block" in updates or "rack" in updates:
        # This is the write path the Groups page uses (drag-drop onto a
        # rack, or the bulk "Move to rack" action) -- log it as a
        # placement change specifically, since "what moved where" is what
        # a NOC admin actually wants out of the audit trail here.
        old_place = f"{before.get('block') or 'Unassigned'} / {before.get('data_center') or 'Unassigned'} / {before.get('rack') or 'Unassigned'}"
        new_place = f"{device.block or 'Unassigned'} / {device.data_center or 'Unassigned'} / {device.rack or 'Unassigned'}"
        audit_service.record_event(
            db,
            actor=current_user.email, tenant_id=current_user.tenant_id,
            action="Moved device",
            result="Success",
            device_hostname=hostname_for_log,
            detail=f"{old_place} → {new_place}",
        )
    elif updates:
        changed_fields = ", ".join(sorted(updates.keys()))
        audit_service.record_event(
            db,
            actor=current_user.email, tenant_id=current_user.tenant_id,
            action="Updated device",
            result="Success",
            device_hostname=hostname_for_log,
            detail=f"Fields changed: {changed_fields}",
        )

    if updates:
        event_bus.publish_event(
            "device_updated", channel=event_bus.TOPOLOGY_CHANNEL, device_id=str(device.id), fields=sorted(updates.keys())
        )

    return DeviceRead.from_device(device)


@router.delete("/{device_id}", status_code=204)
def delete_device(
    device_id: uuid.UUID,
    force: bool = Query(False, description="Also permanently delete this device's change/deployment/config history"),
    db: Session = Depends(get_db),
    current_user: User = Depends(INVENTORY_MANAGER_ROLES),
    _opa: User = Depends(require_opa_authz("device:write")),
    _pin: User = Depends(require_pin_step_up),
):
    """Delete a device and ALL its related records.

    If the device has compliance-relevant history (change requests,
    deployments, config snapshots, golden configs, terminal session
    recordings) the caller must pass ``?force=true`` — otherwise a 409 is
    raised so the UI can warn the operator. Pure telemetry (alerts, drift,
    metrics, protocol ops) is always purged since it has no standalone
    value once the device is gone.
    """
    device = db.get(Device, device_id)
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")

    blocking_counts = {
        "change_requests": db.query(func.count(ChangeRequest.id)).filter(ChangeRequest.device_id == device_id).scalar(),
        "deployments": db.query(func.count(Deployment.id)).filter(Deployment.device_id == device_id).scalar(),
        "config_snapshots": db.query(func.count(ConfigSnapshot.id)).filter(ConfigSnapshot.device_id == device_id).scalar(),
        "golden_config": db.query(func.count(GoldenConfig.id)).filter(GoldenConfig.device_id == device_id).scalar(),
        # Session content captured for PCI DSS/SOC 2 review purposes (see
        # app.models.terminal_session_recording) -- compliance-relevant in
        # the same way change/deployment history is, so it gates on
        # force=true too rather than being silently purged as telemetry.
        "terminal_recordings": db.query(func.count(TerminalSessionRecording.id))
        .filter(TerminalSessionRecording.device_id == device_id)
        .scalar(),
    }
    blocking_counts = {k: v for k, v in blocking_counts.items() if v}

    if blocking_counts and not force:
        raise HTTPException(
            status_code=409,
            detail={
                "message": (
                    f"'{device.hostname}' has change/deployment history and cannot be deleted without confirmation. "
                    "Retry with ?force=true to permanently delete the device along with this history."
                ),
                "counts": blocking_counts,
            },
        )

    try:
        # ------- Purge ALL child rows before deleting the device -------
        # Pure telemetry: no compliance value — always purged.
        db.query(Alert).filter(Alert.device_id == device_id).delete(synchronize_session=False)
        db.query(AlertSnooze).filter(AlertSnooze.device_id == device_id).delete(synchronize_session=False)
        db.query(ConfigDrift).filter(ConfigDrift.device_id == device_id).delete(synchronize_session=False)
        vm_client.delete_device_series(device_id)
        db.query(ProtocolOperation).filter(ProtocolOperation.device_id == device_id).delete(synchronize_session=False)
        db.query(DeviceStatusHistory).filter(DeviceStatusHistory.device_id == device_id).delete(synchronize_session=False)
        db.query(InterfaceStatus).filter(InterfaceStatus.device_id == device_id).delete(synchronize_session=False)
        db.query(InterfaceAlertConfig).filter(InterfaceAlertConfig.device_id == device_id).delete(synchronize_session=False)
        db.query(SyslogMessage).filter(SyslogMessage.device_id == device_id).delete(synchronize_session=False)
        db.query(FlowRecord).filter(FlowRecord.device_id == device_id).delete(synchronize_session=False)
        # Network-ops telemetry tables (DOM optical readings, PoE status,
        # FHRP group state, MAC tracker table) all have FKs to devices.id.
        from app.models.blockchain_evidence import BlockchainEvidence
        from app.models.jit_elevation import JitElevation
        from app.models.network_ops import (
            FhrpGroupState,
            MacAddressEntry,
            OpticalTransceiverReading,
            PoeSwitchStatus,
        )
        from app.models.wireless import WirelessAP, WirelessClientSession, WirelessSSID

        db.query(OpticalTransceiverReading).filter(OpticalTransceiverReading.device_id == device_id).delete(synchronize_session=False)
        db.query(PoeSwitchStatus).filter(PoeSwitchStatus.device_id == device_id).delete(synchronize_session=False)
        db.query(FhrpGroupState).filter(FhrpGroupState.device_id == device_id).delete(synchronize_session=False)
        db.query(MacAddressEntry).filter(MacAddressEntry.device_id == device_id).delete(synchronize_session=False)
        db.query(JitElevation).filter(JitElevation.device_id == device_id).delete(synchronize_session=False)
        db.query(BlockchainEvidence).filter(BlockchainEvidence.device_id == device_id).delete(synchronize_session=False)
        db.query(WirelessClientSession).filter(WirelessClientSession.controller_device_id == device_id).delete(synchronize_session=False)
        db.query(WirelessSSID).filter(WirelessSSID.controller_device_id == device_id).delete(synchronize_session=False)
        db.query(WirelessAP).filter(WirelessAP.controller_device_id == device_id).delete(synchronize_session=False)
        # gNMI streaming telemetry samples (app.services.gnmi_service) --
        # relational rows with a NOT NULL FK to devices.id, distinct from
        # the vm_client time-series purge above. Previously not purged
        # here at all, so any device that had ever received gNMI-streamed
        # metrics threw an IntegrityError on delete regardless of
        # ?force=true, surfacing as an opaque "still has related records"
        # 409 with no way to actually clear it from the UI.
        db.query(MaintenanceWindow).filter(MaintenanceWindow.device_id == device_id).delete(synchronize_session=False)
        db.query(RecurringMaintenanceSchedule).filter(RecurringMaintenanceSchedule.device_id == device_id).delete(synchronize_session=False)
        db.query(FirmwareUpgrade).filter(FirmwareUpgrade.device_id == device_id).delete(synchronize_session=False)
        # PathTrace: device can be source or target; purge dependent hops first
        path_trace_ids = [
            pt.id for pt in db.query(PathTrace.id).filter(
                or_(PathTrace.source_device_id == device_id, PathTrace.target_device_id == device_id)
            ).all()
        ]
        if path_trace_ids:
            db.query(PathHop).filter(PathHop.path_trace_id.in_(path_trace_ids)).delete(synchronize_session=False)
            db.query(PathTrace).filter(PathTrace.id.in_(path_trace_ids)).delete(synchronize_session=False)
        # DiscoveredNeighbor: device_id OR neighbor_device_id
        db.query(DiscoveredNeighbor).filter(
            or_(DiscoveredNeighbor.device_id == device_id, DiscoveredNeighbor.neighbor_device_id == device_id)
        ).delete(synchronize_session=False)
        # PathHop.device_id: best-effort link back to inventory when a hop's
        # IP matches a managed device. A device can show up here as a mere
        # *intermediate* hop in some other pair's trace (neither source nor
        # target), which the path_trace_ids purge above doesn't cover --
        # null it out rather than deleting the hop, since the hop row itself
        # (RTT/loss/timeout) is still valid history for that trace.
        db.query(PathHop).filter(PathHop.device_id == device_id).update(
            {"device_id": None}, synchronize_session=False
        )
        # DiscoveredHost.matched_device_id / imported_device_id: nullable
        # best-effort links back to inventory (network discovery matched or
        # imported this device from a scan) -- same "detach, don't delete"
        # treatment as PathHop.device_id above, since the discovery scan
        # result itself is still valid history independent of whether the
        # matched device still exists. Previously not detached at all, so
        # a device that had ever come through network discovery couldn't
        # be deleted.
        db.query(DiscoveredHost).filter(DiscoveredHost.matched_device_id == device_id).update(
            {"matched_device_id": None}, synchronize_session=False
        )
        db.query(DiscoveredHost).filter(DiscoveredHost.imported_device_id == device_id).update(
            {"imported_device_id": None}, synchronize_session=False
        )

        # Compliance-relevant records (only reached when force=true or counts are 0).
        # Deletion order: children before parents.
        # deployment_logs / health_check_results -> deployments -> change_requests
        deployment_ids = [
            d.id for d in db.query(Deployment.id).filter(Deployment.device_id == device_id).all()
        ]
        if deployment_ids:
            db.query(DeploymentLog).filter(DeploymentLog.deployment_id.in_(deployment_ids)).delete(synchronize_session=False)
            db.query(HealthCheckResult).filter(HealthCheckResult.deployment_id.in_(deployment_ids)).delete(synchronize_session=False)
        db.query(Deployment).filter(Deployment.device_id == device_id).delete(synchronize_session=False)

        change_request_ids = [
            cr.id for cr in db.query(ChangeRequest.id).filter(ChangeRequest.device_id == device_id).all()
        ]
        if change_request_ids:
            # Audit history is immutable — detach the FK rather than deleting.
            db.query(AuditLog).filter(AuditLog.change_request_id.in_(change_request_ids)).update(
                {"change_request_id": None}, synchronize_session=False
            )
            # ChangeRequest.rollback_snapshot_id -> config_snapshots.id and
            # ConfigSnapshot.change_request_id -> change_requests.id form a
            # circular FK (see the note in alembic/versions/0001_baseline.py).
            # Any change request for this device that went through a
            # rollback has rollback_snapshot_id pointing at one of the
            # ConfigSnapshot rows deleted right below -- detach it first or
            # that delete throws an IntegrityError that (unlike the one
            # guarded further down) used to propagate unhandled, producing
            # a raw 500 that skips CORSMiddleware entirely and shows up in
            # the browser as an opaque "Network Error" instead of a real
            # message.
            db.query(ChangeRequest).filter(ChangeRequest.id.in_(change_request_ids)).update(
                {"rollback_snapshot_id": None}, synchronize_session=False
            )
        db.query(ConfigSnapshot).filter(ConfigSnapshot.device_id == device_id).delete(synchronize_session=False)
        db.query(GoldenConfig).filter(GoldenConfig.device_id == device_id).delete(synchronize_session=False)
        db.query(ChangeRequest).filter(ChangeRequest.device_id == device_id).delete(synchronize_session=False)
        # Recording metadata rows only -- the on-disk transcript files
        # under settings.TERMINAL_RECORDING_DIR are intentionally left in
        # place even under force=true, since a filename orphaned from its
        # DB row is still recoverable by a compliance reviewer, whereas a
        # deleted row pointing at a missing device is not.
        db.query(TerminalSessionRecording).filter(TerminalSessionRecording.device_id == device_id).delete(synchronize_session=False)

        if blocking_counts:
            audit_service.record_event(
                db, actor=current_user.email, tenant_id=current_user.tenant_id, action="Device Force-Deleted", result="Deleted",
                device_hostname=device.hostname,
                detail=f"Purged history: {blocking_counts}",
            )

        deleted_hostname = device.hostname
        db.delete(device)
        db.commit()
        event_bus.publish_event(
            "device_deleted", channel=event_bus.TOPOLOGY_CHANNEL, device_id=str(device_id), hostname=deleted_hostname
        )
    except IntegrityError:
        db.rollback()
        # Log the real DB error -- the message below tells the operator to
        # "check the server logs", so make sure something is actually
        # there to find. Previously nothing was logged here at all, which
        # made a genuinely stuck device (e.g. a table this function didn't
        # know to purge yet) undiagnosable from the outside.
        logger.exception("delete_device: IntegrityError purging %s (force=%s)", device.hostname, force)
        raise HTTPException(
            status_code=409,
            detail={
                "message": (
                    f"'{device.hostname}' still has related records that prevent deletion. "
                    "Retry with ?force=true to permanently delete the device along with all its history."
                ),
                "counts": {"related_records": 1},
            },
        )
    except SQLAlchemyError as exc:
        # Belt-and-suspenders alongside the IntegrityError branch above:
        # any *other* unexpected DB error partway through this multi-table
        # purge (a future FK this function doesn't know about yet, a
        # constraint added later, etc.) should still roll back and surface
        # as a real, catchable 409 -- not propagate as a raw exception.
        # (Even if it did propagate, app.main's global exception handler
        # now converts it to a proper CORS-safe 500 instead of the
        # unreadable "Network Error" this used to produce -- but failing
        # cleanly here gives a much more actionable message than that.)
        db.rollback()
        logger.exception("delete_device: SQLAlchemyError purging %s (force=%s)", device.hostname, force)
        raise HTTPException(
            status_code=409,
            detail={
                "message": (
                    f"'{device.hostname}' could not be deleted due to an unexpected database error "
                    f"({exc.__class__.__name__}). Retry with ?force=true, or check the server logs "
                    "for the underlying cause."
                ),
                "counts": {"related_records": 1},
            },
        )
    except Exception as exc:  # noqa: BLE001 - last-resort safety net.
        # Anything that reaches here is neither an IntegrityError nor any
        # other SQLAlchemyError (e.g. a bug in this function itself, or a
        # third-party call raising something unrelated to the DB). Without
        # this, such an error would propagate past both branches above as
        # a raw, unhandled 500 -- leaving the device permanently stuck
        # with no actionable message and, as above, nothing logged either.
        db.rollback()
        logger.exception("delete_device: unexpected error purging %s (force=%s)", device.hostname, force)
        raise HTTPException(
            status_code=409,
            detail={
                "message": (
                    f"'{device.hostname}' could not be deleted due to an unexpected error "
                    f"({exc.__class__.__name__}). Check the server logs for the underlying cause."
                ),
                "counts": {"related_records": 1},
            },
        )


@router.get("/{device_id}/snapshots", response_model=list[SnapshotSummary])
def list_device_snapshots(device_id: uuid.UUID, db: Session = Depends(get_db), _=Depends(get_current_user)):
    """Config version history for a device (SRS 10: git-style config
    version control), newest first. Pick a `version`'s `id` to pass to
    POST /devices/{device_id}/rollback.
    """
    device = db.get(Device, device_id)
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")
    return rollback_service.list_snapshots(db, device_id)


@router.get("/{device_id}/rollback/preview", response_model=RollbackPreviewResponse)
async def preview_device_rollback(
    device_id: uuid.UUID,
    snapshot_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(ROLLBACK_ROLES),
):
    """Shows the diff a rollback to `snapshot_id` would apply -- before
    anything is confirmed. Read-only: no ChangeRequest is created, no
    config is pushed. Pair with POST /devices/{device_id}/rollback once
    the user has reviewed this and confirms.
    """
    device = db.get(Device, device_id)
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")

    snapshot = db.get(ConfigSnapshot, snapshot_id)
    if not snapshot:
        raise HTTPException(status_code=404, detail="Snapshot not found")

    try:
        preview = await rollback_service.preview_rollback(db, device, snapshot, requested_by=str(current_user.id))
    except rollback_service.RollbackError as exc:
        raise HTTPException(status_code=409, detail=str(exc))

    return RollbackPreviewResponse(**preview)


@router.post("/{device_id}/rollback", response_model=RollbackResponse, status_code=202)
async def rollback_device(
    device_id: uuid.UUID,
    payload: RollbackRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(ROLLBACK_ROLES),
    _pin: User = Depends(require_pin_step_up),
):
    """Manually roll a device back to a prior configuration snapshot.

    Builds and auto-approves a change request that redeploys the chosen
    snapshot, then queues it on the same deployment pipeline used for
    ordinary approved changes (Snapshot -> Deploy -> Health Monitor ->
    Success / Automatic Rollback) -- so the restore itself is snapshotted
    first and its health is verified just like any other deployment.

    Returns immediately (202) with the change_request_id; poll
    GET /change-requests/{id} or GET /deployments?change_request_id={id}
    for progress, same as approving a normal change request.
    """
    device = db.get(Device, device_id)
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")

    snapshot = db.get(ConfigSnapshot, payload.snapshot_id)
    if not snapshot:
        raise HTTPException(status_code=404, detail="Snapshot not found")

    try:
        cr = await rollback_service.initiate_rollback(db, device, snapshot, current_user, reason=payload.reason)
    except rollback_service.RollbackError as exc:
        raise HTTPException(status_code=409, detail=str(exc))

    run_deployment_pipeline_task.delay(str(cr.id), current_user.email)

    return RollbackResponse(
        change_request_id=cr.id,
        status=cr.status.value,
        message=f"Rollback queued for {device.hostname}. Track progress via the change request or deployments feed.",
    )


@router.get("/{device_id}/rollback/sections", response_model=list[RollbackSection])
async def list_device_rollback_sections(
    device_id: uuid.UUID, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)
):
    """Independently revertible sections (ACLs, VLANs, interface
    stanzas, ...) found in the device's current configuration -- the
    picklist for a section-level rollback. Pair a `key` from this list
    with a `snapshot_id` on the partial-rollback preview/confirm
    endpoints below to revert just that one section.
    """
    device = db.get(Device, device_id)
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")
    return await rollback_service.list_rollback_sections(db, device, requested_by=str(current_user.id))


@router.get("/{device_id}/rollback/partial/preview", response_model=PartialRollbackPreviewResponse)
async def preview_partial_device_rollback(
    device_id: uuid.UUID,
    snapshot_id: uuid.UUID,
    section_key: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(ROLLBACK_ROLES),
):
    """Shows the diff a section-level rollback would apply -- reverting
    only `section_key` to its version in `snapshot_id`, leaving every
    other line of the device's current config untouched. Read-only.
    """
    device = db.get(Device, device_id)
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")

    snapshot = db.get(ConfigSnapshot, snapshot_id)
    if not snapshot:
        raise HTTPException(status_code=404, detail="Snapshot not found")

    try:
        preview = await rollback_service.preview_partial_rollback(
            db, device, snapshot, section_key, requested_by=str(current_user.id)
        )
    except rollback_service.RollbackError as exc:
        raise HTTPException(status_code=409, detail=str(exc))

    return PartialRollbackPreviewResponse(**preview)


@router.post("/{device_id}/rollback/partial", response_model=RollbackResponse, status_code=202)
async def rollback_device_partial(
    device_id: uuid.UUID,
    payload: PartialRollbackRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(ROLLBACK_ROLES),
    _pin: User = Depends(require_pin_step_up),
):
    """Section-level (partial) rollback: reverts only `section_key`
    (e.g. `"ACL:BLOCK_TELNET"`, from GET .../rollback/sections) to its
    version in `snapshot_id`, instead of restoring the entire device
    config. Reduces the blast radius of the rollback itself -- anything
    changed elsewhere on the box since that snapshot is left alone.

    Runs through the same Snapshot -> Deploy -> Health Monitor pipeline
    as a full rollback, including automatic full-config rollback if this
    smaller change still fails its health checks.
    """
    device = db.get(Device, device_id)
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")

    snapshot = db.get(ConfigSnapshot, payload.snapshot_id)
    if not snapshot:
        raise HTTPException(status_code=404, detail="Snapshot not found")

    try:
        cr = await rollback_service.initiate_partial_rollback(
            db, device, snapshot, payload.section_key, current_user, reason=payload.reason
        )
    except rollback_service.RollbackError as exc:
        raise HTTPException(status_code=409, detail=str(exc))

    run_deployment_pipeline_task.delay(str(cr.id), current_user.email)

    return RollbackResponse(
        change_request_id=cr.id,
        status=cr.status.value,
        message=(
            f"Partial rollback of {payload.section_key} queued for {device.hostname}. "
            "Track progress via the change request or deployments feed."
        ),
    )


@router.post("/{device_id}/clear-unstable-flag", response_model=DeviceRead)
def clear_unstable_flag(
    device_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(INVENTORY_MANAGER_ROLES),
):
    """Manual review sign-off for the deployment pipeline circuit breaker:
    clears `flagged_unstable` so automated deploys against this device are
    allowed again. Only Network Administrators may clear it (same RBAC as
    inventory management / rollback) -- this is a deliberate "I've looked
    at what's wrong with this device" action, never automatic.
    """
    device = db.get(Device, device_id)
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")
    if not device.flagged_unstable:
        raise HTTPException(status_code=400, detail="Device is not currently flagged unstable")

    device.flagged_unstable = False
    device.unstable_since = None
    db.commit()
    db.refresh(device)

    audit_service.record_event(
        db, actor=current_user.email, tenant_id=current_user.tenant_id, action="Unstable Flag Cleared", result="Success",
        device_hostname=device.hostname,
        detail="Manual review completed; automated deploys re-enabled.",
    )
    return DeviceRead.from_device(device)


@router.post("/{device_id}/snmp-credentials", response_model=DeviceRead)
def set_snmp_credentials(
    device_id: uuid.UUID,
    payload: SnmpCredentialsUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(INVENTORY_MANAGER_ROLES),
):
    """Sets/updates SNMP secrets for a device: the v1/v2c community string,
    or the SNMPv3 auth/privacy passphrases. Encrypted at rest (Fernet, see
    app.core.crypto) and never returned by any GET endpoint -- DeviceRead
    only exposes a derived `snmp_credentials_configured` boolean. Only
    fields present in the request are touched; omit a field to leave it
    unchanged, or send "" to explicitly clear it.

    This does not itself verify the credentials work -- use
    POST /devices/{id}/snmp-credentials/test for that, either before or
    after saving.
    """
    device = db.get(Device, device_id)
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")

    credential_service.set_snmp_credentials(
        device,
        community=payload.community,
        v3_auth_key=payload.v3_auth_key,
        v3_priv_key=payload.v3_priv_key,
    )
    db.commit()
    db.refresh(device)

    # Don't make the operator wait for the next scheduled sweep to see
    # whether the credentials they just entered actually work -- poll
    # immediately (best-effort; failures here don't block the response,
    # same as the create/enable-SNMP paths above).
    if device.supports_snmp:
        _poll_snmp_best_effort(db, device)
        db.refresh(device)

    audit_service.record_event(
        db, actor=current_user.email, tenant_id=current_user.tenant_id, action="SNMP Credentials Updated", result="Success",
        device_hostname=device.hostname,
        detail="community" if payload.community is not None else "v3 auth/priv keys",
    )

    return DeviceRead.from_device(device)


@router.post("/{device_id}/metrics/poll")
def poll_device_metrics(
    device_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(INVENTORY_MANAGER_ROLES),
):
    """On-demand SNMP poll for a device's telemetry."""
    device = db.get(Device, device_id)
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")
    if not device.supports_snmp:
        raise HTTPException(status_code=400, detail="SNMP monitoring is not enabled for this device")

    try:
        metrics_service.poll_device_via_gateway_or_inprocess(db, device, requested_by=current_user.email)
    except metrics_service.credential_service.CredentialNotFoundError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except metrics_service.SnmpNotConfiguredError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:  # noqa: BLE001 - includes device_job_service's DeviceJobTimeoutError/DeviceJobFailedError
        raise HTTPException(status_code=400, detail=f"On-demand poll failed: {exc}")

    return {"status": "success"}


@router.get("/{device_id}/fhrp-poe")
def get_device_fhrp_poe(
    device_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(INVENTORY_MANAGER_ROLES),
):
    """On-demand HSRP/VRRP/GLBP failover-group state + PoE PSE budget for
    a single device; persists state and runs cross-device split-brain detection."""
    from app.services.fhrp_poe_service import (
        detect_fleet_fhrp_anomalies,
        persist_fhrp_and_poe,
        poll_fhrp_and_poe,
    )
    from app.services.wireless_service import build_snmp_auth

    device = db.get(Device, device_id)
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")

    auth = build_snmp_auth(db, device)
    if auth is None:
        raise HTTPException(status_code=400, detail="SNMP monitoring is not enabled for this device")

    try:
        data = poll_fhrp_and_poe(device.ip_address, auth)
        persist_fhrp_and_poe(db, device, data)
        detect_fleet_fhrp_anomalies(db, tenant_id=device.tenant_id, raise_alerts=True)
        return data
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"FHRP/PoE check failed: {exc}")


@router.get("/{device_id}/optics")
def get_device_optics(
    device_id: uuid.UUID,
    db: Session = Depends(get_db),
    _=Depends(get_current_user),
    tenant_id=Depends(get_tenant_scope),
):
    """Returns persisted optical transceiver / DOM readings for a device."""
    from app.services import optics_service

    device = db.get(Device, device_id)
    if not device or (tenant_id is not None and device.tenant_id != tenant_id):
        raise HTTPException(status_code=404, detail="Device not found")
    rows = optics_service.list_device_optics(db, device.id)
    return [
        {
            "id": str(r.id),
            "sensor_index": r.sensor_index,
            "interface_name": r.interface_name,
            "tx_power_dbm": r.tx_power_dbm,
            "rx_power_dbm": r.rx_power_dbm,
            "temperature_c": r.temperature_c,
            "bias_ma": r.bias_ma,
            "voltage_v": r.voltage_v,
            "status": r.status,
            "polled_at": r.polled_at,
        }
        for r in rows
    ]


@router.post("/{device_id}/optics/poll")
def poll_device_optics(
    device_id: uuid.UUID,
    db: Session = Depends(get_db),
    _=Depends(get_current_user),
    tenant_id=Depends(get_tenant_scope),
):
    """Runs a live SNMP walk of optical transceiver / DOM sensors and persists them."""
    from app.services import optics_service
    from app.services.wireless_service import build_snmp_auth

    device = db.get(Device, device_id)
    if not device or (tenant_id is not None and device.tenant_id != tenant_id):
        raise HTTPException(status_code=404, detail="Device not found")
    auth = build_snmp_auth(db, device)
    if auth is None:
        raise HTTPException(status_code=400, detail="SNMP monitoring is not enabled for this device")
    return optics_service.sync_device_optics(db, device, auth)


@router.get("/{device_id}/mac-table")
def get_device_mac_table(
    device_id: uuid.UUID,
    include_trunks: bool = True,
    db: Session = Depends(get_db),
    _=Depends(get_current_user),
    tenant_id=Depends(get_tenant_scope),
):
    """Returns persisted MAC address table entries for this switch."""
    from app.services import mac_tracker_service

    device = db.get(Device, device_id)
    if not device or (tenant_id is not None and device.tenant_id != tenant_id):
        raise HTTPException(status_code=404, detail="Device not found")
    rows = mac_tracker_service.list_device_mac_table(db, device.id, include_trunks=include_trunks)
    return [
        {
            "id": str(r.id),
            "mac_address": r.mac_address,
            "ip_address": r.ip_address,
            "vlan_id": r.vlan_id,
            "if_index": r.if_index,
            "interface_name": r.interface_name,
            "is_trunk": r.is_trunk,
            "port_mode": "trunk" if r.is_trunk else "access",
            "last_seen_at": r.last_seen_at,
        }
        for r in rows
    ]


@router.post("/{device_id}/mac-table/sync")
def sync_device_mac_table(
    device_id: uuid.UUID,
    db: Session = Depends(get_db),
    _=Depends(get_current_user),
    tenant_id=Depends(get_tenant_scope),
):
    """Runs a live BRIDGE/Q-BRIDGE-MIB + ARP + LLDP correlation sync for this device."""
    from app.services import mac_tracker_service
    from app.services.wireless_service import build_snmp_auth

    device = db.get(Device, device_id)
    if not device or (tenant_id is not None and device.tenant_id != tenant_id):
        raise HTTPException(status_code=404, detail="Device not found")
    auth = build_snmp_auth(db, device)
    if auth is None:
        raise HTTPException(status_code=400, detail="SNMP monitoring is not enabled for this device")
    return mac_tracker_service.sync_device_mac_table(db, device, auth)


@router.get("/{device_id}/advisories")
def get_device_advisories(
    device_id: uuid.UUID,
    db: Session = Depends(get_db),
    _=Depends(get_current_user),
    tenant_id=Depends(get_tenant_scope),
):
    """Returns matched vendor PSIRT / CVE security advisories for this device."""
    from app.services import advisory_service

    device = db.get(Device, device_id)
    if not device or (tenant_id is not None and device.tenant_id != tenant_id):
        raise HTTPException(status_code=404, detail="Device not found")
    return {
        "device_id": str(device.id),
        "hostname": device.hostname,
        "os_version": device.os_version,
        "advisories": advisory_service.evaluate_device_advisories(device),
    }


@router.post("/{device_id}/ports/{interface_name:path}/poe-cycle")
def poe_cycle_device_port(
    device_id: uuid.UUID,
    interface_name: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(UserRole.NETWORK_ADMIN, UserRole.NETWORK_ENGINEER, UserRole.NOC_ENGINEER)),
    tenant_id=Depends(get_tenant_scope),
):
    """Bounces inline PoE power on an access switchport (e.g. to power-cycle a stuck AP or camera)."""
    from app.core.config import settings
    from app.schemas.device_job import DeviceOperation
    from app.services import device_job_service

    device = db.get(Device, device_id)
    if not device or (tenant_id is not None and device.tenant_id != tenant_id):
        raise HTTPException(status_code=404, detail="Device not found")

    if settings.DEVICE_GATEWAY_ENABLED:
        try:
            res = device_job_service.submit_job_sync(
                tenant_id=str(device.tenant_id),
                device_id=str(device.id),
                operation=DeviceOperation.POE_CYCLE_PORT,
                params={"interface_name": interface_name},
                requested_by=str(current_user.id),
                timeout_seconds=30.0,
            )
            ok, out, err = res.success, res.output, res.error
        except (device_job_service.DeviceJobFailedError, device_job_service.DeviceJobTimeoutError) as exc:
            raise HTTPException(status_code=400, detail=str(exc))
    else:
        pm = protocol_manager.ProtocolManager(db, device, operator=current_user.email)
        res = pm.poe_cycle_port(interface_name)
        ok, out, err = res.success, res.output, res.error

    audit_service.record_event(
        db, actor=current_user.email, tenant_id=current_user.tenant_id,
        action="PoE Port Cycle", result="Success" if ok else "Failed",
        device_hostname=device.hostname,
        detail=f"interface={interface_name}" + (f" error={err}" if err else ""),
    )
    if not ok:
        raise HTTPException(status_code=400, detail=err or "PoE cycle failed")
    return {"device_id": str(device.id), "interface": interface_name, "success": True, "output": out}


@router.post("/{device_id}/snmp-credentials/test", response_model=SnmpTestResult)
def test_snmp_credentials(
    device_id: uuid.UUID,
    db: Session = Depends(get_db),
    _: User = Depends(get_current_user),
):
    """Verifies SNMP connectivity using whatever credentials are currently
    on file for this device (DB-encrypted first, legacy env-var ref as
    fallback -- see credential_service), without doing a full health poll.
    Lets an operator confirm a community string / SNMPv3 credential set
    actually works right after saving it, instead of waiting for the next
    scheduled poll to find out it doesn't.
    """
    device = db.get(Device, device_id)
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")
    if not device.snmp_version:
        raise HTTPException(status_code=400, detail="Device has no SNMP version configured (snmp_version is unset)")

    try:
        auth = metrics_service.build_snmp_auth(device)
    except credential_service.CredentialNotFoundError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    from app.core.config import settings

    result = snmp_service.test_connection(device.ip_address, auth, timeout=settings.SNMP_TIMEOUT_SECONDS)
    return SnmpTestResult(**result)


@router.post("/{device_id}/connection/test-and-fix", response_model=ConnectionTestAndFixResult)
def test_and_fix_connection(
    device_id: uuid.UUID,
    db: Session = Depends(get_db),
    _: User = Depends(get_current_user),
):
    """Diagnoses the classic "SNMP works but the device still shows
    offline/failed to connect" complaint and fixes it in one click.

    Root cause (see app.services.reachability_service module docstring):
    Device.status is driven by an independent TCP/ICMP ping sweep that only
    probes SSH/HTTPS/HTTP/Telnet + ICMP -- it never touches SNMP at all. A
    device locked down to answer only 161/UDP (management ports closed,
    ICMP blocked by ACL) gets flagged OFFLINE by that sweep every cycle
    even while metrics_service.poll_device() is simultaneously confirming
    it's fine over SNMP, because the ping sweep runs on its own schedule
    and unconditionally overwrites status.

    This endpoint: (1) re-resolves credentials and runs a live SNMP test,
    (2) runs the same TCP/ICMP reachability probe the ping sweep uses, (3)
    re-runs reachability_service.check_device() -- which now also accepts
    a fresh, error-free SNMP poll as reachability evidence -- so a device
    stuck OFFLINE purely because of that mismatch gets its status corrected
    immediately instead of waiting for the next sweep. No fix is applied
    (and none is needed) if SNMP itself is genuinely failing.
    """
    device = db.get(Device, device_id)
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")

    from app.core.config import settings

    steps: list[ConnectionDiagnosticStep] = []
    status_before = device.status.value

    # Step 1: credential resolution
    auth = None
    if not device.supports_snmp or not device.snmp_version:
        steps.append(ConnectionDiagnosticStep(
            name="SNMP configuration",
            success=False,
            detail="SNMP monitoring is not enabled for this device (supports_snmp/snmp_version unset).",
        ))
    else:
        try:
            auth = metrics_service.build_snmp_auth(device)
            steps.append(ConnectionDiagnosticStep(
                name="SNMP credentials", success=True, detail=f"Resolved {device.snmp_version.value} credentials.",
            ))
        except credential_service.CredentialNotFoundError as exc:
            steps.append(ConnectionDiagnosticStep(name="SNMP credentials", success=False, detail=str(exc)))

    # Step 2: live SNMP GET
    snmp_ok = False
    if auth is not None:
        snmp_result = snmp_service.test_connection(device.ip_address, auth, timeout=settings.SNMP_TIMEOUT_SECONDS)
        snmp_ok = snmp_result["success"]
        steps.append(ConnectionDiagnosticStep(name="Live SNMP GET", success=snmp_ok, detail=snmp_result["message"]))

    # Step 3: same TCP/ICMP probe the ping sweep uses, surfaced explicitly
    # so it's clear *why* status disagreed with SNMP, rather than the fix
    # just silently overriding it.
    tcp_icmp_ok = reachability_service.is_reachable(
        device.ip_address, timeout=settings.REACHABILITY_PING_TIMEOUT_SECONDS
    )
    steps.append(ConnectionDiagnosticStep(
        name="TCP/ICMP reachability (ping sweep signal)",
        success=tcp_icmp_ok,
        detail=(
            "Reachable on a management port (22/443/80/23) or ICMP."
            if tcp_icmp_ok
            else "No response on 22/443/80/23 or ICMP -- expected for devices locked down to SNMP-only."
        ),
    ))

    # Step 4: force an immediate re-evaluation using the corrected logic,
    # instead of waiting for the next scheduled reachability sweep.
    new_status = reachability_service.check_device(db, device)
    status_after = new_status.value
    fix_applied = status_before != status_after
    fix_detail = None
    if fix_applied:
        fix_detail = f"Device status corrected from {status_before} to {status_after} based on the checks above."
    elif snmp_ok and not tcp_icmp_ok and status_after == DeviceStatus.OFFLINE.value:
        fix_detail = (
            "SNMP is answering but status is still OFFLINE -- its last successful poll "
            "is outside the freshness window. Run a fresh SNMP poll (Poll Now) and retry."
        )

    steps.append(ConnectionDiagnosticStep(
        name="Device status", success=(status_after != DeviceStatus.OFFLINE.value), detail=f"Now: {status_after}",
    ))

    return ConnectionTestAndFixResult(
        steps=steps,
        overall_success=snmp_ok or tcp_icmp_ok,
        status_before=status_before,
        status_after=status_after,
        fix_applied=fix_applied,
        fix_detail=fix_detail,
    )


@router.post("/discover-topology-all")
def discover_topology_all(
    db: Session = Depends(get_db),
    _: User = Depends(get_current_user),
):
    """Kicks off app.tasks.run_bulk_topology_discovery_task -- runs LLDP/CDP
    discovery across every SNMP-configured device in the fleet, so the
    Topology page's confirmed (real, non-guessed) links get populated in
    one click instead of opening each device's Discovery tab individually.
    Returns the Celery task id; poll GET /devices/discover-topology-all/{task_id}
    for progress/result.
    """
    from app.tasks import run_bulk_topology_discovery_task

    snmp_device_count = (
        db.query(Device)
        .filter(Device.supports_snmp.is_(True), Device.snmp_version.isnot(None))
        .count()
    )
    if snmp_device_count == 0:
        raise HTTPException(
            status_code=400,
            detail="No devices have SNMP configured yet -- LLDP/CDP discovery needs SNMP to read neighbor tables. Set up SNMP credentials on at least one device first.",
        )
    async_result = run_bulk_topology_discovery_task.delay()
    return {"task_id": async_result.id, "snmp_device_count": snmp_device_count}


@router.get("/discover-topology-all/{task_id}")
def discover_topology_all_status(task_id: str, _: User = Depends(get_current_user)):
    """Polls the Celery task started by POST /discover-topology-all."""
    from app.tasks import celery_app

    async_result = celery_app.AsyncResult(task_id)
    if async_result.state == "PENDING":
        return {"state": "pending"}
    if async_result.state == "SUCCESS":
        return {"state": "success", "result": async_result.result}
    if async_result.state == "FAILURE":
        return {"state": "failure", "error": str(async_result.result)}
    return {"state": async_result.state.lower()}


@router.get("/{device_id}/discovery", response_model=DeviceDiscoveryResult)
def discover_device(
    device_id: uuid.UUID,
    db: Session = Depends(get_db),
    _: User = Depends(get_current_user),
):
    """On-demand SNMP discovery: hostname, ARP table, routing table, LLDP/
    CDP neighbors, and chassis/module inventory (snmp_service.discover_inventory).
    Heavier than a routine health poll (several full table walks), so this
    runs only when requested, not on the scheduled polling cadence.
    """
    device = db.get(Device, device_id)
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")
    if not device.supports_snmp or not device.snmp_version:
        raise HTTPException(status_code=400, detail="Device has no SNMP configured (supports_snmp/snmp_version unset)")

    try:
        auth = metrics_service.build_snmp_auth(device)
    except credential_service.CredentialNotFoundError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    from app.core.config import settings

    # discover_inventory() and the switchport/VLAN walk don't depend on
    # each other (switchport_info only needs ip/auth, and nothing in
    # discover_inventory reads it) -- they were previously run one after
    # the other, adding the switchport walk's full round-trip time on top
    # of discover_inventory's own. Run them side by side instead.
    with ThreadPoolExecutor(max_workers=2, thread_name_prefix="discovery-endpoint") as pool:
        result_future = pool.submit(
            snmp_service.discover_inventory,
            device.ip_address, auth, timeout=settings.SNMP_TIMEOUT_SECONDS, vendor=device.vendor.value,
        )
        switchport_future = pool.submit(snmp_service.walk_switchport_vlans, device.ip_address, auth)

        result = result_future.result()
        # Best-effort switchport (trunk/access + VLAN) enrichment for the
        # Discovery tab's LLDP/CDP tables -- same Q-BRIDGE-MIB walk the
        # device Interfaces tab already uses (see
        # app.api.config_management.view_interfaces), matched by local_port
        # name.
        try:
            switchport_info = switchport_future.result()
        except Exception:
            switchport_info = {}
    for neighbor in result.get("lldp_neighbors") or []:
        info = switchport_info.get(neighbor.get("local_port") or "")
        if info:
            neighbor["port_mode"] = info.get("mode")
            neighbor["vlan"] = info.get("vlan")
            neighbor["trunk_vlans"] = info.get("trunk_vlans")
    for neighbor in result.get("cdp_neighbors") or []:
        info = switchport_info.get(neighbor.get("local_port") or "")
        if info:
            neighbor["port_mode"] = info.get("mode")
            neighbor["vlan"] = info.get("vlan")
            neighbor["trunk_vlans"] = info.get("trunk_vlans")

    # Backfill Device.platform/model/serial_number/os_version from
    # discovery whenever they're still blank -- these were being computed
    # by snmp_service all along but the values had nowhere to land
    # (dropped by the response model, never written to the Device row).
    # Only fills gaps, never overwrites an operator-entered value, so a
    # manually-corrected platform/model/serial/os_version isn't clobbered
    # by a later re-discovery. Same detection path for Cisco and Juniper
    # -- see snmp_service._detect_os_version_from_sysdescr.
    if not device.platform and result.get("detected_platform"):
        device.platform = result["detected_platform"]
    if not device.model and result.get("detected_model"):
        device.model = result["detected_model"]
    if not device.serial_number and result.get("detected_serial_number"):
        device.serial_number = result["detected_serial_number"]
    if not device.os_version and result.get("detected_os_version"):
        device.os_version = result["detected_os_version"]

    # Persist LLDP/CDP neighbors so topology_service.build_topology() can
    # emit confirmed link edges on the Topology page.  A fresh discovery run
    # replaces all prior rows for this device (see DiscoveredNeighbor's
    # docstring -- this table is a live snapshot, not history).
    _persist_discovered_neighbors(db, device.id, result)

    db.commit()

    res_obj = DeviceDiscoveryResult(
        device_id=device.id,
        hostname=device.hostname,
        reported_hostname=result["hostname"],
        arp_table=result["arp_table"],
        routing_table=result["routing_table"],
        lldp_neighbors=result["lldp_neighbors"],
        cdp_neighbors=result["cdp_neighbors"],
        inventory=result["inventory"],
        detected_platform=result.get("detected_platform"),
        detected_model=result.get("detected_model"),
        detected_serial_number=result.get("detected_serial_number"),
        detected_os_version=result.get("detected_os_version"),
        retrieved_at=datetime.datetime.utcnow(),
    )

    try:
        import json

        import redis
        # Redis JSON caching for frontend auto-load
        r = redis.Redis.from_url(settings.REDIS_URL, decode_responses=True)
        # We store retrieving_at as string inside json to bypass pydantic DateTime serialization issues
        cache_data = res_obj.dict()
        cache_data["retrieved_at"] = cache_data["retrieved_at"].isoformat()
        r.set(f"netguard:discovery:{device.id}", json.dumps(cache_data), ex=86400 * 7)
    except Exception as e:
        logger.warning(f"Failed to cache discovery for {device.id} to redis: {e}")

    return res_obj


@router.get("/{device_id}/discovery/cached")
def get_cached_discovery(
    device_id: uuid.UUID,
    db: Session = Depends(get_db),
    _: User = Depends(get_current_user),
    tenant_id=Depends(get_tenant_scope),
):
    device = db.get(Device, device_id)
    if not device or (tenant_id is not None and device.tenant_id != tenant_id):
        raise HTTPException(status_code=404, detail="Device not found")
    from app.core.config import settings
    try:
        import json

        import redis
        r = redis.Redis.from_url(settings.REDIS_URL, decode_responses=True)
        cached = r.get(f"netguard:discovery:{device_id}")
        if cached:
            data = json.loads(cached)
            data["cached"] = True
            return data
    except Exception as e:
        logger.warning(f"Failed to read cached discovery for {device_id}: {e}")

    return {"cached": False}

@router.post("/{device_id}/ssh-credentials", response_model=DeviceRead)
def set_ssh_credentials(
    device_id: uuid.UUID,
    payload: SshCredentialsUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(INVENTORY_MANAGER_ROLES),
):
    """Sets/updates the SSH login for a device: username (plain) and
    password (Fernet-encrypted at rest, see app.core.crypto). Never
    returned by any GET endpoint -- DeviceRead only exposes a derived
    `ssh_credentials_configured` boolean.

    This is the actual credential entry point for NETCONF/RESTCONF/SSH
    deployments, config backups, and topology link inference (all of
    which need a real running-config read to succeed) -- ssh_credential_ref
    alone is only a *pointer* to a NETGUARD_CRED_<REF> env var and was
    never something an operator could set from the UI.

    Only fields present in the request are touched; omit a field to leave
    it unchanged, or send password="" to explicitly clear it. This does
    not itself verify the credential works -- use
    POST /devices/{id}/ssh-credentials/test for that, either before or
    after saving.
    """
    device = db.get(Device, device_id)
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")

    touched: list[str] = []
    if payload.username is not None:
        device.ssh_username = payload.username
        touched.append("username")
    if payload.password is not None:
        credential_service.set_ssh_password(device, payload.password)
        touched.append("password")
    if payload.private_key is not None:
        credential_service.set_ssh_private_key(device, payload.private_key, payload.private_key_passphrase)
        touched.append("private_key")
    if payload.auth_method is not None:
        if payload.auth_method not in ("password", "key"):
            raise HTTPException(status_code=400, detail="auth_method must be 'password' or 'key'")
        device.ssh_auth_method = payload.auth_method
        touched.append("auth_method")

    db.commit()
    db.refresh(device)

    if not (device.platform and device.model and device.serial_number and device.os_version):
        try:
            from app.tasks import backfill_device_facts_task

            backfill_device_facts_task.delay(str(device.id))
        except Exception:  # noqa: BLE001
            pass

    audit_service.record_event(
        db, actor=current_user.email, tenant_id=current_user.tenant_id, action="SSH Credentials Updated", result="Success",
        device_hostname=device.hostname,
        detail=", ".join(touched) if touched else "no-op",
    )

    return DeviceRead.from_device(device)


@router.post("/{device_id}/cloud-credentials", response_model=DeviceRead)
def set_cloud_credentials(
    device_id: uuid.UUID,
    payload: CloudCredentialsUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(INVENTORY_MANAGER_ROLES),
):
    """Store encrypted cloud/controller API credentials (Meraki, Mist, UniFi,
    Aruba Central, or AWS resource metadata) on a Device without returning the
    token on read."""
    device = db.get(Device, device_id)
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")

    touched: list[str] = []
    if payload.api_token is not None:
        credential_service.set_api_token(device, payload.api_token)
        device.supports_cloud_api = bool(payload.api_token) or device.supports_cloud_api
        touched.append("api_token")
    for field_name in ("api_endpoint", "cloud_provider", "cloud_region", "cloud_account_id", "cloud_resource_id"):
        val = getattr(payload, field_name)
        if val is not None:
            setattr(device, field_name, val)
            touched.append(field_name)

    db.commit()
    db.refresh(device)

    audit_service.record_event(
        db,
        actor=current_user.email,
        tenant_id=current_user.tenant_id,
        action="Cloud Credentials Updated",
        result="Success",
        device_hostname=device.hostname,
        detail=", ".join(touched) if touched else "no-op",
    )
    return DeviceRead.from_device(device)


@router.post("/{device_id}/ssh-credentials/test", response_model=SshTestResult)
def test_ssh_credentials(
    device_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Verifies SSH/NETCONF/RESTCONF connectivity using whatever
    credentials are currently on file for this device (DB-encrypted
    password first, legacy env-var ref as fallback -- see
    credential_service), by reusing the exact same read that backups,
    drift detection, and topology link inference depend on
    (ProtocolManager.get_running_config) rather than opening a separate
    test-only connection. Lets an operator confirm a password actually
    works right after saving it, instead of waiting for the next
    scheduled backup/poll to find out it doesn't.
    """
    device = db.get(Device, device_id)
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")

    used_protocol = protocol_manager.select_protocol(device)

    # Section 3/9: was an unconditional in-process ProtocolManager call
    # with no DEVICE_GATEWAY_ENABLED gate (found in the hardening audit
    # alongside backup_service.py and runbook_execution_service.py).
    from app.core.config import settings

    if settings.DEVICE_GATEWAY_ENABLED:
        from app.services import device_job_service
        from app.services.device_job_service import (
            DeviceJobFailedError,
            DeviceJobTimeoutError,
            DeviceOperation,
        )

        try:
            device_job_service.submit_job_sync(
                tenant_id=str(device.tenant_id),
                device_id=str(device.id),
                operation=DeviceOperation.GET_RUNNING_CONFIG,
                params={},
                requested_by=current_user.email,
            )
            success, error = True, None
        except DeviceJobTimeoutError as exc:
            success, error = False, str(exc)
        except DeviceJobFailedError as exc:
            success, error = False, (exc.error or "Device Gateway rejected the test connection")
    else:
        result = protocol_manager.ProtocolManager(db, device, operator=current_user.email).get_running_config()
        success, error = result.success, result.error

    return SshTestResult(
        success=success,
        message=error or f"Connected via {used_protocol} and read the running config.",
        protocol=used_protocol if success else None,
    )


@router.get("/{device_id}/protocol-operations")
def list_device_protocol_operations(
    device_id: uuid.UUID,
    limit: int = 50,
    db: Session = Depends(get_db),
    _=Depends(get_current_user),
):
    """Recent NETCONF/RESTCONF/SNMP operations recorded against this device
    (config reads/pushes, health checks, SNMP polls) -- backs the Protocol
    Operations tab on the device detail page. Complements the coarser
    AuditLog with the raw request/response payloads captured by
    ProtocolManager for every operation it performs.
    """
    device = db.get(Device, device_id)
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")

    ops = (
        db.query(ProtocolOperation)
        .filter(ProtocolOperation.device_id == device_id)
        .order_by(ProtocolOperation.created_at.desc())
        .limit(limit)
        .all()
    )
    return [
        {
            "id": str(op.id),
            "protocol": op.protocol.value if hasattr(op.protocol, "value") else str(op.protocol),
            "operation": op.operation,
            "operator": op.operator,
            "success": op.success,
            "error_message": op.error_message,
            "http_status": op.http_status,
            "execution_time_ms": op.execution_time_ms,
            "created_at": op.created_at,
        }
        for op in ops
    ]


# ------------------------------------------------------------------
# Device grouping (rack + data center) and interface status
# ------------------------------------------------------------------


@router.get("/groups/summary")
def get_device_groups(
    db: Session = Depends(get_db),
    _=Depends(get_current_user),
    tenant_id=Depends(get_tenant_scope),
):
    """Devices rolled up into an enterprise-level block -> data-center ->
    rack -> device hierarchy (everything sits under a single top-level
    "company" node in the UI, since this app is single-tenant), for the
    Topology page's grouping view and any other "group by location" UI.

    `block` is the top physical/organizational grouping level -- a
    campus, region, or business unit that owns one or more data centers
    -- with `data_center` nested under it, and `rack` nested under that.
    Devices with no block/data_center/rack set are bucketed under
    "Unassigned" at whichever level(s) are missing, rather than dropped,
    so the fleet always fully accounts for every device even before
    anyone's filled in placement. Most orgs with a single small DC will
    never touch `block` and everything just falls under "Unassigned".

    (Note: `block` and `data_center` are both plain nullable strings on
    Device with no structural difference between them -- swapping which
    one is the outer grouping level here is purely an aggregation-order
    change, not a schema change.)
    """
    q = db.query(Device)
    if tenant_id is not None:
        q = q.filter(Device.tenant_id == tenant_id)
    devices = q.order_by(Device.hostname).all()

    blocks_top: dict[str, dict] = {}

    def _ensure_block(name: str) -> dict:
        return blocks_top.setdefault(name, {"name": name, "data_centers": {}, "device_count": 0})

    def _ensure_dc(block: dict, name: str) -> dict:
        return block["data_centers"].setdefault(name, {"name": name, "racks": {}, "device_count": 0})

    def _ensure_rack(dc: dict, name: str) -> dict:
        return dc["racks"].setdefault(name, {"name": name, "devices": []})

    # Empty placeholders created via POST /groups/blocks|data-centers|racks
    # (see app.models.physical_location.PhysicalLocation) get merged in
    # first, so a block/DC/rack with zero devices still shows up here --
    # previously this tree was built entirely from live devices below, so
    # a tier had to have at least one device before it could exist at all.
    for loc in db.query(PhysicalLocation).all():
        block = _ensure_block(loc.block)
        if loc.data_center is None:
            continue
        dc = _ensure_dc(block, loc.data_center)
        if loc.rack is not None:
            _ensure_rack(dc, loc.rack)

    for d in devices:
        block_name = d.block or "Unassigned"
        dc_name = d.data_center or "Unassigned"
        rack_name = d.rack or "Unassigned"
        block = _ensure_block(block_name)
        dc = _ensure_dc(block, dc_name)
        rack = _ensure_rack(dc, rack_name)
        rack["devices"].append(
            {
                "id": str(d.id),
                "hostname": d.hostname,
                "status": d.status.value if hasattr(d.status, "value") else str(d.status),
                "device_type": d.device_type,
                "rack_position": d.rack_position,
            }
        )
        block["device_count"] += 1
        dc["device_count"] += 1

    result = []
    for block in blocks_top.values():
        data_centers = []
        for dc in block["data_centers"].values():
            # Sort devices within a rack by rack_position when set (unset
            # sorts last), then hostname -- gives a stable, sensible
            # top-to-bottom rack-elevation order.
            racks = []
            for rack in dc["racks"].values():
                rack["devices"].sort(key=lambda dv: (dv["rack_position"] is None, dv["rack_position"] or 0, dv["hostname"]))
                racks.append(rack)
            racks.sort(key=lambda r: (r["name"] == "Unassigned", r["name"].lower()))
            data_centers.append({"name": dc["name"], "device_count": dc["device_count"], "racks": racks})
        data_centers.sort(key=lambda dc: (dc["name"] == "Unassigned", dc["name"].lower()))
        result.append({"name": block["name"], "device_count": block["device_count"], "data_centers": data_centers})

    result.sort(key=lambda b: (b["name"] == "Unassigned", b["name"].lower()))
    return result


def _is_unassigned_label(name: str | None) -> bool:
    return name is not None and name.strip().lower() == "unassigned"


def _devices_for_tier(db: Session, *, block: str, data_center: str | None = None, rack: str | None = None) -> list[Device]:
    """Every Device currently tagged with this block (and, if given,
    this data_center / rack) -- shared by the rename/delete endpoints
    below so a rename/delete on a populated tier updates every device
    in it, not just the placeholder row.

    Translates the synthetic "Unassigned" bucket label back to SQL IS NULL
    so renaming/deleting a populated DC or rack under an unassigned parent
    updates the matching devices instead of silently matching zero rows.
    """
    q = db.query(Device)
    if _is_unassigned_label(block):
        q = q.filter(or_(Device.block.is_(None), Device.block == ""))
    else:
        q = q.filter(Device.block == block)
    if data_center is not None:
        if _is_unassigned_label(data_center):
            q = q.filter(or_(Device.data_center.is_(None), Device.data_center == ""))
        else:
            q = q.filter(Device.data_center == data_center)
    if rack is not None:
        if _is_unassigned_label(rack):
            q = q.filter(or_(Device.rack.is_(None), Device.rack == ""))
        else:
            q = q.filter(Device.rack == rack)
    return q.all()


def _validate_tier_name(name: str, label: str = "Name") -> str:
    cleaned = name.strip()
    if not cleaned:
        raise HTTPException(status_code=422, detail=f"{label} cannot be blank.")
    if cleaned.lower() == "unassigned":
        raise HTTPException(status_code=422, detail="'Unassigned' is a reserved name.")
    return cleaned


def _publish_groups_changed(action: str) -> None:
    event_bus.publish_event("device_updated", channel=event_bus.TOPOLOGY_CHANNEL, action=action)


@router.post("/groups/blocks", status_code=201)
def create_block(payload: PhysicalLocationBlockCreate, db: Session = Depends(get_db), _=Depends(INVENTORY_MANAGER_ROLES)):
    """Creates an empty block placeholder -- lets an admin set up the
    top level of the physical-placement hierarchy (a campus/region/
    business unit) before any data center, rack, or device exists
    under it yet. See app.models.physical_location.PhysicalLocation.
    """
    name = _validate_tier_name(payload.name, "Block name")
    if db.query(PhysicalLocation).filter(
        PhysicalLocation.block == name, PhysicalLocation.data_center.is_(None)
    ).first():
        raise HTTPException(status_code=409, detail=f"Block '{name}' already exists.")
    db.add(PhysicalLocation(block=name))
    db.commit()
    _publish_groups_changed("block_created")
    return {"name": name}


@router.post("/groups/data-centers", status_code=201)
def create_data_center(payload: PhysicalLocationDataCenterCreate, db: Session = Depends(get_db), _=Depends(INVENTORY_MANAGER_ROLES)):
    """Creates an empty data-center placeholder under an existing (or
    not-yet-existing) block -- the block itself is implicitly
    materialized too if it doesn't already have a placeholder row, same
    as how a device with a block+data_center set but no prior block
    placeholder already "creates" the block in the summary tree.
    """
    block = _validate_tier_name(payload.block, "Block name")
    name = _validate_tier_name(payload.name, "Data center name")
    if not db.query(PhysicalLocation).filter(
        PhysicalLocation.block == block, PhysicalLocation.data_center.is_(None)
    ).first():
        db.add(PhysicalLocation(block=block))
    if db.query(PhysicalLocation).filter(
        PhysicalLocation.block == block, PhysicalLocation.data_center == name, PhysicalLocation.rack.is_(None)
    ).first():
        raise HTTPException(status_code=409, detail=f"Data center '{name}' already exists in block '{block}'.")
    db.add(PhysicalLocation(block=block, data_center=name))
    db.commit()
    _publish_groups_changed("data_center_created")
    return {"block": block, "name": name}


@router.post("/groups/racks", status_code=201)
def create_rack(payload: PhysicalLocationRackCreate, db: Session = Depends(get_db), _=Depends(INVENTORY_MANAGER_ROLES)):
    """Creates an empty rack placeholder under an existing (or
    not-yet-existing) block/data-center pair, materializing either
    ancestor that doesn't already have a placeholder row -- same
    reasoning as create_data_center above.
    """
    block = _validate_tier_name(payload.block, "Block name")
    data_center = _validate_tier_name(payload.data_center, "Data center name")
    name = _validate_tier_name(payload.name, "Rack name")
    if not db.query(PhysicalLocation).filter(
        PhysicalLocation.block == block, PhysicalLocation.data_center.is_(None)
    ).first():
        db.add(PhysicalLocation(block=block))
    if not db.query(PhysicalLocation).filter(
        PhysicalLocation.block == block, PhysicalLocation.data_center == data_center, PhysicalLocation.rack.is_(None)
    ).first():
        db.add(PhysicalLocation(block=block, data_center=data_center))
    if db.query(PhysicalLocation).filter(
        PhysicalLocation.block == block, PhysicalLocation.data_center == data_center, PhysicalLocation.rack == name
    ).first():
        raise HTTPException(status_code=409, detail=f"Rack '{name}' already exists in '{block} / {data_center}'.")
    db.add(PhysicalLocation(block=block, data_center=data_center, rack=name))
    db.commit()
    _publish_groups_changed("rack_created")
    return {"block": block, "data_center": data_center, "name": name}


@router.patch("/groups/blocks/{block}")
def rename_block(block: str, payload: PhysicalLocationRename, db: Session = Depends(get_db), _=Depends(INVENTORY_MANAGER_ROLES)):
    """Renames a block: every device tagged with it, and every
    placeholder row hanging off it (the block's own row plus every
    descendant data-center/rack placeholder, since block is
    denormalized onto all three tiers -- see PhysicalLocation), move to
    the new name in one call. Unifies what the Groups page previously
    had to do as N separate device PATCH calls with no placeholder
    counterpart at all.
    """
    if _is_unassigned_label(block):
        raise HTTPException(status_code=422, detail="'Unassigned' cannot be renamed.")
    new_name = _validate_tier_name(payload.name, "Block name")
    if new_name == block:
        return {"name": new_name}
    # Explicit collision check because PostgreSQL's UniqueConstraint treats
    # NULL != NULL, so renaming onto an existing bare block row would
    # otherwise create duplicate placeholder rows instead of raising 409.
    if db.query(PhysicalLocation).filter(PhysicalLocation.block == new_name).first():
        raise HTTPException(status_code=409, detail=f"Block '{new_name}' already exists.")
    for d in _devices_for_tier(db, block=block):
        d.block = new_name
    db.query(PhysicalLocation).filter(PhysicalLocation.block == block).update(
        {PhysicalLocation.block: new_name}, synchronize_session=False
    )
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail=f"Block '{new_name}' already exists.")
    _publish_groups_changed("block_renamed")
    return {"name": new_name}


@router.patch("/groups/blocks/{block}/data-centers/{data_center}")
def rename_data_center(
    block: str, data_center: str, payload: PhysicalLocationRename, db: Session = Depends(get_db), _=Depends(INVENTORY_MANAGER_ROLES)
):
    if _is_unassigned_label(data_center):
        raise HTTPException(status_code=422, detail="'Unassigned' cannot be renamed.")
    new_name = _validate_tier_name(payload.name, "Data center name")
    if new_name == data_center:
        return {"name": new_name}
    if not _is_unassigned_label(block):
        if db.query(PhysicalLocation).filter(
            PhysicalLocation.block == block,
            PhysicalLocation.data_center == new_name,
        ).first():
            raise HTTPException(status_code=409, detail=f"Data center '{new_name}' already exists in block '{block}'.")
    for d in _devices_for_tier(db, block=block, data_center=data_center):
        d.data_center = new_name
    if not _is_unassigned_label(block):
        db.query(PhysicalLocation).filter(
            PhysicalLocation.block == block, PhysicalLocation.data_center == data_center
        ).update({PhysicalLocation.data_center: new_name}, synchronize_session=False)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail=f"Data center '{new_name}' already exists in block '{block}'.")
    _publish_groups_changed("data_center_renamed")
    return {"name": new_name}


@router.patch("/groups/blocks/{block}/data-centers/{data_center}/racks/{rack}")
def rename_rack(
    block: str,
    data_center: str,
    rack: str,
    payload: PhysicalLocationRename,
    db: Session = Depends(get_db),
    _=Depends(INVENTORY_MANAGER_ROLES),
):
    if _is_unassigned_label(rack):
        raise HTTPException(status_code=422, detail="'Unassigned' cannot be renamed.")
    new_name = _validate_tier_name(payload.name, "Rack name")
    if new_name == rack:
        return {"name": new_name}
    if not _is_unassigned_label(block) and not _is_unassigned_label(data_center):
        if db.query(PhysicalLocation).filter(
            PhysicalLocation.block == block,
            PhysicalLocation.data_center == data_center,
            PhysicalLocation.rack == new_name,
        ).first():
            raise HTTPException(status_code=409, detail=f"Rack '{new_name}' already exists in '{block} / {data_center}'.")
    for d in _devices_for_tier(db, block=block, data_center=data_center, rack=rack):
        d.rack = new_name
    if not _is_unassigned_label(block) and not _is_unassigned_label(data_center):
        db.query(PhysicalLocation).filter(
            PhysicalLocation.block == block,
            PhysicalLocation.data_center == data_center,
            PhysicalLocation.rack == rack,
        ).update({PhysicalLocation.rack: new_name}, synchronize_session=False)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail=f"Rack '{new_name}' already exists in '{block} / {data_center}'.")
    _publish_groups_changed("rack_renamed")
    return {"name": new_name}


@router.delete("/groups/blocks/{block}", status_code=204)
def delete_block(block: str, db: Session = Depends(get_db), _=Depends(INVENTORY_MANAGER_ROLES)):
    """Deletes a block's placeholder row(s). Devices still tagged with
    this block are unassigned (block set to NULL) rather than left
    dangling or blocking the delete -- same "member devices become
    ungrouped" behavior the Groups page already uses for named
    DeviceGroups.
    """
    if _is_unassigned_label(block):
        raise HTTPException(status_code=422, detail="'Unassigned' cannot be deleted.")
    for d in _devices_for_tier(db, block=block):
        d.block = None
        d.data_center = None
        d.rack = None
    db.query(PhysicalLocation).filter(PhysicalLocation.block == block).delete(synchronize_session=False)
    db.commit()
    _publish_groups_changed("block_deleted")


@router.delete("/groups/blocks/{block}/data-centers/{data_center}", status_code=204)
def delete_data_center(block: str, data_center: str, db: Session = Depends(get_db), _=Depends(INVENTORY_MANAGER_ROLES)):
    if _is_unassigned_label(data_center):
        raise HTTPException(status_code=422, detail="'Unassigned' cannot be deleted.")
    for d in _devices_for_tier(db, block=block, data_center=data_center):
        d.data_center = None
        d.rack = None
    if not _is_unassigned_label(block):
        db.query(PhysicalLocation).filter(
            PhysicalLocation.block == block, PhysicalLocation.data_center == data_center
        ).delete(synchronize_session=False)
    db.commit()
    _publish_groups_changed("data_center_deleted")


@router.delete("/groups/blocks/{block}/data-centers/{data_center}/racks/{rack}", status_code=204)
def delete_rack(block: str, data_center: str, rack: str, db: Session = Depends(get_db), _=Depends(INVENTORY_MANAGER_ROLES)):
    if _is_unassigned_label(rack):
        raise HTTPException(status_code=422, detail="'Unassigned' cannot be deleted.")
    for d in _devices_for_tier(db, block=block, data_center=data_center, rack=rack):
        d.rack = None
    if not _is_unassigned_label(block) and not _is_unassigned_label(data_center):
        db.query(PhysicalLocation).filter(
            PhysicalLocation.block == block,
            PhysicalLocation.data_center == data_center,
            PhysicalLocation.rack == rack,
        ).delete(synchronize_session=False)
    db.commit()
    _publish_groups_changed("rack_deleted")


@router.get("/{device_id}/interfaces", response_model=list[InterfaceCurrentStatus])
def get_device_interfaces(device_id: uuid.UUID, db: Session = Depends(get_db), _=Depends(get_current_user)):
    """Current status of every interface last seen on this device --
    the most recent InterfaceStatus row per if_index, i.e. what the
    device detail / topology drawer's "Interfaces" panel and the NOC
    dashboard's down-port list draw from.
    """
    device = db.get(Device, device_id)
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")

    from app.models.interface_status import InterfaceStatus

    subq = (
        db.query(
            InterfaceStatus.if_index,
            func.max(InterfaceStatus.changed_at).label("max_changed_at"),
        )
        .filter(InterfaceStatus.device_id == device_id)
        .group_by(InterfaceStatus.if_index)
        .subquery()
    )
    rows = (
        db.query(InterfaceStatus)
        .join(
            subq,
            (InterfaceStatus.if_index == subq.c.if_index) & (InterfaceStatus.changed_at == subq.c.max_changed_at),
        )
        .filter(InterfaceStatus.device_id == device_id)
        .order_by(InterfaceStatus.if_descr)
        .all()
    )

    now = datetime.datetime.now(datetime.timezone.utc)
    out = []
    for r in rows:
        changed_at = r.changed_at
        seconds_in_status = None
        if changed_at is not None:
            ref = changed_at if changed_at.tzinfo else changed_at.replace(tzinfo=datetime.timezone.utc)
            seconds_in_status = (now - ref).total_seconds()
        out.append(
            InterfaceCurrentStatus(
                if_index=r.if_index,
                if_descr=r.if_descr,
                status=r.status.value if hasattr(r.status, "value") else str(r.status),
                changed_at=r.changed_at,
                seconds_in_status=seconds_in_status,
            )
        )
    return out


@router.get("/{device_id}/interfaces/history", response_model=list[InterfaceStatusRead])
def get_device_interface_history(
    device_id: uuid.UUID,
    if_index: str | None = Query(None, description="Scope to one interface's history by ifIndex"),
    limit: int = Query(200, ge=1, le=2000),
    db: Session = Depends(get_db),
    _=Depends(get_current_user),
):
    """Full up/down transition log for this device (optionally scoped to
    one interface), newest first -- Interface Status History panel.
    """
    device = db.get(Device, device_id)
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")

    from app.models.interface_status import InterfaceStatus

    q = db.query(InterfaceStatus).filter(InterfaceStatus.device_id == device_id)
    if if_index:
        q = q.filter(InterfaceStatus.if_index == if_index)
    rows = q.order_by(InterfaceStatus.changed_at.desc()).limit(limit).all()
    return [
        InterfaceStatusRead(
            id=r.id,
            device_id=r.device_id,
            if_index=r.if_index,
            if_descr=r.if_descr,
            status=r.status.value if hasattr(r.status, "value") else str(r.status),
            previous_status=(r.previous_status.value if r.previous_status and hasattr(r.previous_status, "value") else r.previous_status),
            changed_at=r.changed_at,
        )
        for r in rows
    ]
