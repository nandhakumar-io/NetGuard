"""FastAPI router for wireless AP / SSID monitoring.

Surfaces the most-recent SNMP snapshot collected by
app.services.wireless_service for the Wireless page.  Also exposes an
on-demand poll endpoint so the UI can trigger a refresh without waiting
for the next scheduled Celery run.
"""
import datetime as _datetime
import ipaddress
import uuid

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.deps import get_current_user, get_tenant_scope, require_roles
from app.models.user import User, UserRole
from app.schemas.wireless import (
    WIRELESS_AP_VENDORS,
    UnregisteredApRead,
    WirelessAPCreate,
    WirelessAPRead,
    WirelessAPSnmpCredentials,
    WirelessAPUpdate,
    WirelessSSIDRead,
    WirelessSummary,
)
from app.services import audit_service

router = APIRouter(prefix="/wireless", tags=["wireless"])
WIRELESS_MANAGER_ROLES = require_roles(UserRole.NETWORK_ADMIN)


def _validate_probe_ip(ip_str: str) -> None:
    """Reject loopback, link-local (cloud metadata), unspecified, and multicast targets."""
    try:
        ip_obj = ipaddress.ip_address(ip_str.strip())
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="AP IP address must be a valid IPv4 or IPv6 address") from exc
    if ip_obj.is_loopback or ip_obj.is_link_local or ip_obj.is_unspecified or ip_obj.is_multicast:
        raise HTTPException(
            status_code=422,
            detail="Probing loopback, link-local, unspecified, or multicast addresses is not permitted",
        )


def _ap_to_read(ap, correlation: dict | None = None, device_match: dict | None = None) -> "WirelessAPRead":
    correlation = correlation or {}
    device_match = device_match or {}
    return WirelessAPRead(
        id=str(ap.id),
        controller_device_id=str(ap.controller_device_id) if ap.controller_device_id else None,
        ap_index=ap.ap_index,
        ap_name=ap.ap_name,
        ap_model=ap.ap_model,
        ap_ip_address=ap.ap_ip_address,
        vendor=ap.vendor or "other",
        mac_address=ap.mac_address,
        management_ip=ap.management_ip,
        site=ap.site,
        notes=ap.notes,
        source=ap.source or "polled",
        oper_status=ap.oper_status,
        oper_status_label=ap.oper_status_label(),
        client_count=ap.client_count,
        band_2g_clients=ap.band_2g_clients,
        band_5g_clients=ap.band_5g_clients,
        band_6g_clients=getattr(ap, "band_6g_clients", None),
        ap_up_time=ap.ap_up_time,
        ap_software_version=ap.ap_software_version,
        ap_serial_number=ap.ap_serial_number,
        channel_2g=ap.channel_2g,
        channel_5g=ap.channel_5g,
        channel_6g=getattr(ap, "channel_6g", None),
        tx_power_2g=ap.tx_power_2g,
        tx_power_5g=ap.tx_power_5g,
        tx_power_6g=getattr(ap, "tx_power_6g", None),
        noise_2g=ap.noise_2g,
        noise_5g=ap.noise_5g,
        noise_6g=getattr(ap, "noise_6g", None),
        channel_util_2g=ap.channel_util_2g,
        channel_util_5g=ap.channel_util_5g,
        channel_util_6g=getattr(ap, "channel_util_6g", None),
        rf_profile=getattr(ap, "rf_profile", None),
        external_id=getattr(ap, "external_id", None),
        created_at=ap.created_at,
        polled_at=ap.polled_at,
        snmp_configured=bool(
            (ap.snmp_version in ("v1", "v2c") and ap.snmp_community_encrypted)
            or (ap.snmp_version == "v3" and ap.snmp_username)
        ),
        switch_device_id=correlation.get("device_id"),
        switch_hostname=correlation.get("hostname"),
        switch_port=correlation.get("port"),
        matched_device_id=device_match.get("device_id"),
        matched_device_hostname=device_match.get("hostname"),
    )


def _resolve_controller(db: Session, controller_id: str, tenant_id=None):
    """Return the Device for *controller_id*, 404 if not found or outside tenant."""
    from app.models.device import Device
    try:
        cid = uuid.UUID(controller_id)
    except ValueError:
        raise HTTPException(status_code=422, detail="controller_id must be a valid UUID")
    device = db.get(Device, cid)
    if device is None or (tenant_id is not None and device.tenant_id != tenant_id):
        raise HTTPException(status_code=404, detail="Controller device not found")
    return device


# ---------------------------------------------------------------------------
# List controllers (devices that have any wireless snapshot)
# ---------------------------------------------------------------------------

@router.get("/controllers", summary="List devices with wireless data")
def list_controllers(
    db: Session = Depends(get_db),
    _: User = Depends(get_current_user),
    tenant_id=Depends(get_tenant_scope),
):
    """Returns the distinct set of controller device IDs / hostnames that
    have at least one WirelessAP row -- useful for populating the UI dropdown."""
    from sqlalchemy import distinct

    from app.models.device import Device
    from app.models.wireless import WirelessAP

    rows = (
        db.query(distinct(WirelessAP.controller_device_id))
        .all()
    )
    controllers = []
    for (cid,) in rows:
        if cid is None:
            continue
        dev = db.get(Device, cid)
        if tenant_id is not None and (dev is None or dev.tenant_id != tenant_id):
            continue
        controllers.append({
            "device_id": str(cid),
            "hostname": dev.hostname if dev else None,
            "ip_address": dev.ip_address if dev else None,
        })
    return controllers


# ---------------------------------------------------------------------------
# Summary
# ---------------------------------------------------------------------------

@router.get("/summary/{controller_id}", response_model=WirelessSummary)
def get_summary(
    controller_id: str,
    db: Session = Depends(get_db),
    _: User = Depends(get_current_user),
    tenant_id=Depends(get_tenant_scope),
):
    from app.services.wireless_service import get_wireless_summary
    device = _resolve_controller(db, controller_id, tenant_id=tenant_id)
    summary = get_wireless_summary(db, device.id, controller_hostname=device.hostname)
    return summary


# ---------------------------------------------------------------------------
# AP list
# ---------------------------------------------------------------------------

@router.get("/aps", response_model=list[WirelessAPRead])
def list_aps(
    controller_id: str | None = None,
    db: Session = Depends(get_db),
    _: User = Depends(get_current_user),
    tenant_id=Depends(get_tenant_scope),
):
    """List access points.  Optionally filtered to a single controller."""
    from app.models.device import Device
    from app.models.wireless import WirelessAP
    from app.services import wireless_service
    q = db.query(WirelessAP)
    if tenant_id is not None:
        tenant_dev_ids = db.query(Device.id).filter(Device.tenant_id == tenant_id)
        q = q.filter(WirelessAP.controller_device_id.in_(tenant_dev_ids))
    if controller_id:
        device = _resolve_controller(db, controller_id, tenant_id=tenant_id)
        q = q.filter(WirelessAP.controller_device_id == device.id)
    aps = q.order_by(WirelessAP.ap_name).all()
    # Bulk correlation (one query each, not one per AP card) for
    # switchport location and "already a managed Device" config-backup
    # linking -- see wireless_service for what each of these actually does.
    switchports = wireless_service.find_switchports_for_aps(db, aps)
    device_matches = wireless_service.find_matching_device_for_ap(db, aps)
    return [
        _ap_to_read(ap, correlation=switchports.get(str(ap.id)), device_match=device_matches.get(str(ap.id)))
        for ap in aps
    ]


@router.get(
    "/unregistered-aps",
    response_model=list[UnregisteredApRead],
    summary="Switchports with an AP-like LLDP neighbor not tracked on this page",
)
def list_unregistered_aps(
    db: Session = Depends(get_db),
    _: User = Depends(get_current_user),
    tenant_id=Depends(get_tenant_scope),
):
    """See wireless_service.find_unregistered_aps -- the vendor-agnostic,
    LLDP-based substitute for Cisco AireOS's rogue-AP MIB, useful for a
    fleet without a WLC to poll rogue-AP traps from at all (e.g.
    standalone Ruckus/TP-Link Omada APs)."""
    from app.models.device import Device
    from app.services import wireless_service
    rows = wireless_service.find_unregistered_aps(db)
    if tenant_id is not None:
        allowed_ids = {str(r[0]) for r in db.query(Device.id).filter(Device.tenant_id == tenant_id).all()}
        rows = [r for r in rows if str(r.get("switch_device_id") or "") in allowed_ids]
    return rows


@router.get("/aps/vendors", summary="List supported AP vendors")
def list_ap_vendors(_: User = Depends(get_current_user)):
    return WIRELESS_AP_VENDORS


@router.post("/aps", response_model=WirelessAPRead, status_code=201, summary="Manually add an access point")
def create_ap(
    payload: WirelessAPCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(WIRELESS_MANAGER_ROLES),
):
    """Add an AP by hand -- for standalone/unmanaged gear (TP-Link,
    Ruckus, Ubiquiti, MikroTik, etc.) that isn't behind an SNMP-polled
    WLC and therefore would never show up via poll_wireless_controller."""
    import uuid as _uuid

    from app.models.wireless import WirelessAP

    vendor = (payload.vendor or "other").lower()
    if vendor not in WIRELESS_AP_VENDORS:
        raise HTTPException(status_code=422, detail=f"vendor must be one of {WIRELESS_AP_VENDORS}")

    ap = WirelessAP(
        id=_uuid.uuid4(),
        controller_device_id=None,
        ap_index=None,
        ap_name=payload.ap_name.strip(),
        ap_model=payload.ap_model,
        ap_ip_address=payload.ap_ip_address,
        vendor=vendor,
        mac_address=payload.mac_address,
        management_ip=payload.management_ip,
        site=payload.site,
        notes=payload.notes,
        source="manual",
        client_count=payload.client_count,
    )
    db.add(ap)
    db.commit()
    db.refresh(ap)
    audit_service.record_event(
        db,
        actor=current_user.email,
        tenant_id=current_user.tenant_id,
        action="wireless.ap_created",
        result="success",
        device_hostname=ap.ap_name,
        detail=f"vendor={ap.vendor}",
    )
    return _ap_to_read(ap)


@router.post(
    "/aps/from-discovery/{host_id}",
    response_model=WirelessAPRead,
    status_code=201,
    summary="Import a Discovery-scan host as a wireless AP",
)
def create_ap_from_discovery(
    host_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(WIRELESS_MANAGER_ROLES),
):
    """For a DiscoveredHost that's a standalone AP (Ruckus/TP-Link Omada/
    Ubiquiti/etc with no WLC to poll) -- pre-fills vendor and a best-effort
    model from the sysDescr/OUI guess Discovery already made, same as the
    existing /discovery/hosts/{id}/import general-Device path does for
    switches and routers. See wireless_service.import_ap_from_discovered_host."""
    from app.models.network_discovery import DiscoveredHost
    from app.services import wireless_service

    try:
        hid = uuid.UUID(host_id)
    except ValueError:
        raise HTTPException(status_code=422, detail="host_id must be a valid UUID")
    host = db.get(DiscoveredHost, hid)
    if host is None:
        raise HTTPException(status_code=404, detail="Discovered host not found")
    try:
        ap = wireless_service.import_ap_from_discovered_host(db, host)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    audit_service.record_event(
        db,
        actor=current_user.email,
        tenant_id=current_user.tenant_id,
        action="wireless.ap_imported_from_discovery",
        result="success",
        device_hostname=ap.ap_name,
        detail=f"host_id={hid}",
    )
    return _ap_to_read(ap)


@router.patch("/aps/{ap_id}", response_model=WirelessAPRead, summary="Edit an access point")
def update_ap(
    ap_id: str,
    payload: WirelessAPUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(WIRELESS_MANAGER_ROLES),
):
    from app.models.wireless import WirelessAP

    try:
        aid = uuid.UUID(ap_id)
    except ValueError:
        raise HTTPException(status_code=422, detail="ap_id must be a valid UUID")
    ap = db.get(WirelessAP, aid)
    if ap is None:
        raise HTTPException(status_code=404, detail="Access point not found")

    data = payload.model_dump(exclude_unset=True)
    if "vendor" in data and data["vendor"]:
        vendor = data["vendor"].lower()
        if vendor not in WIRELESS_AP_VENDORS:
            raise HTTPException(status_code=422, detail=f"vendor must be one of {WIRELESS_AP_VENDORS}")
        data["vendor"] = vendor
    for field, value in data.items():
        setattr(ap, field, value)
    db.commit()
    db.refresh(ap)
    audit_service.record_event(
        db,
        actor=current_user.email,
        tenant_id=current_user.tenant_id,
        action="wireless.ap_updated",
        result="success",
        device_hostname=ap.ap_name,
        detail=f"fields={','.join(sorted(data.keys()))}",
    )
    return _ap_to_read(ap)


@router.patch(
    "/aps/{ap_id}/snmp-credentials",
    response_model=WirelessAPRead,
    summary="Set a standalone AP's own SNMP credentials",
)
def set_ap_snmp_credentials(
    ap_id: str,
    payload: WirelessAPSnmpCredentials,
    db: Session = Depends(get_db),
    current_user: User = Depends(WIRELESS_MANAGER_ROLES),
):
    """Lets a manually-added AP (Ruckus/TP-Link/MikroTik, source="manual")
    carry its own SNMP creds so poll_standalone_ap can poll it without
    requiring a duplicate Device entry at the same IP -- see
    wireless_service.build_snmp_auth_from_ap. Secrets are Fernet-
    encrypted at rest (app.core.crypto), same as Device SNMP creds.
    Only fields actually present in the request body are changed; pass
    an empty string for any secret field to clear it.
    """
    from app.core import crypto
    from app.models.wireless import WirelessAP

    try:
        aid = uuid.UUID(ap_id)
    except ValueError:
        raise HTTPException(status_code=422, detail="ap_id must be a valid UUID")
    ap = db.get(WirelessAP, aid)
    if ap is None:
        raise HTTPException(status_code=404, detail="Access point not found")
    if ap.source != "manual":
        raise HTTPException(
            status_code=422,
            detail="SNMP credentials can only be set on manually-added APs -- "
            "controller-managed APs are polled via the WLC's own credentials.",
        )

    data = payload.model_dump(exclude_unset=True)
    if "snmp_version" in data:
        version = (data["snmp_version"] or "").lower() or None
        if version and version not in ("v1", "v2c", "v3"):
            raise HTTPException(status_code=422, detail="snmp_version must be one of v1, v2c, v3")
        ap.snmp_version = version
    if "snmp_port" in data:
        ap.snmp_port = data["snmp_port"]
    if "snmp_username" in data:
        ap.snmp_username = data["snmp_username"]
    if "snmp_security_level" in data:
        ap.snmp_security_level = data["snmp_security_level"]
    if "snmp_auth_protocol" in data:
        ap.snmp_auth_protocol = data["snmp_auth_protocol"]
    if "snmp_priv_protocol" in data:
        ap.snmp_priv_protocol = data["snmp_priv_protocol"]
    if "snmp_community" in data:
        community = data["snmp_community"]
        ap.snmp_community_encrypted = crypto.encrypt(community) if community else None
    if "snmp_auth_key" in data:
        auth_key = data["snmp_auth_key"]
        ap.snmp_auth_key_encrypted = crypto.encrypt(auth_key) if auth_key else None
    if "snmp_priv_key" in data:
        priv_key = data["snmp_priv_key"]
        ap.snmp_priv_key_encrypted = crypto.encrypt(priv_key) if priv_key else None

    db.commit()
    db.refresh(ap)
    audit_service.record_event(
        db,
        actor=current_user.email,
        tenant_id=current_user.tenant_id,
        action="wireless.ap_snmp_credentials_updated",
        result="success",
        device_hostname=ap.ap_name,
        detail=f"fields={','.join(sorted(data.keys()))}",
    )
    return _ap_to_read(ap)


@router.delete("/aps/{ap_id}", status_code=204, summary="Remove an access point")
def delete_ap(
    ap_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(WIRELESS_MANAGER_ROLES),
):
    from app.models.wireless import WirelessAP

    try:
        aid = uuid.UUID(ap_id)
    except ValueError:
        raise HTTPException(status_code=422, detail="ap_id must be a valid UUID")
    ap = db.get(WirelessAP, aid)
    if ap is None:
        raise HTTPException(status_code=404, detail="Access point not found")
    if ap.source == "polled":
        raise HTTPException(
            status_code=409,
            detail="This AP is managed by an SNMP-polled controller -- remove it from the WLC or wait for it to age out instead of deleting it here.",
        )
    ap_name = ap.ap_name
    db.delete(ap)
    db.commit()
    audit_service.record_event(
        db,
        actor=current_user.email,
        tenant_id=current_user.tenant_id,
        action="wireless.ap_deleted",
        result="success",
        device_hostname=ap_name,
        detail=f"ap_id={aid}",
    )
    return None


# ---------------------------------------------------------------------------
# SSID list
# ---------------------------------------------------------------------------

@router.get("/ssids", response_model=list[WirelessSSIDRead])
def list_ssids(
    controller_id: str | None = None,
    db: Session = Depends(get_db),
    _: User = Depends(get_current_user),
    tenant_id=Depends(get_tenant_scope),
):
    """List SSID profiles.  Optionally filtered to a single controller."""
    from app.models.device import Device
    from app.models.wireless import WirelessSSID
    q = db.query(WirelessSSID)
    if tenant_id is not None:
        tenant_dev_ids = db.query(Device.id).filter(Device.tenant_id == tenant_id)
        q = q.filter(WirelessSSID.controller_device_id.in_(tenant_dev_ids))
    if controller_id:
        device = _resolve_controller(db, controller_id, tenant_id=tenant_id)
        q = q.filter(WirelessSSID.controller_device_id == device.id)
    ssids = q.order_by(WirelessSSID.ssid_name).all()

    result = []
    for s in ssids:
        d = {
            "id": str(s.id),
            "controller_device_id": str(s.controller_device_id),
            "ssid_index": s.ssid_index,
            "ssid_name": s.ssid_name,
            "admin_status": s.admin_status,
            "enabled": s.admin_status == 1,
            "mobile_station_count": s.mobile_station_count,
            "security_mode": s.security_mode,
            "is_weak_security": s.is_weak_security,
            "polled_at": s.polled_at,
        }
        result.append(WirelessSSIDRead(**d))
    return result


@router.get(
    "/ssids/weak-security",
    response_model=list[WirelessSSIDRead],
    summary="SSIDs running Open/WEP/WPA1-TKIP security",
)
def list_weak_security_ssids(
    db: Session = Depends(get_db),
    _: User = Depends(get_current_user),
    tenant_id=Depends(get_tenant_scope),
):
    """Backs the Wireless page's "Weak SSID Security" panel (paired with
    the existing rogue-AP panel) -- every currently-enabled SSID whose
    last poll classified it as Open, WEP, or WPA1/TKIP. See
    wireless_service._classify_ssid_security for how that's derived;
    "Unknown" (controller doesn't expose the security OIDs at the
    indices this app polls) is deliberately excluded here rather than
    reported as weak, since that would be reporting a finding this app
    can't actually confirm.
    """
    from app.models.device import Device
    from app.models.wireless import WirelessSSID
    q = db.query(WirelessSSID).filter(WirelessSSID.is_weak_security.is_(True))
    if tenant_id is not None:
        tenant_dev_ids = db.query(Device.id).filter(Device.tenant_id == tenant_id)
        q = q.filter(WirelessSSID.controller_device_id.in_(tenant_dev_ids))
    ssids = q.order_by(WirelessSSID.ssid_name).all()
    return [
        WirelessSSIDRead(
            id=str(s.id),
            controller_device_id=str(s.controller_device_id),
            ssid_index=s.ssid_index,
            ssid_name=s.ssid_name,
            admin_status=s.admin_status,
            enabled=s.admin_status == 1,
            mobile_station_count=s.mobile_station_count,
            security_mode=s.security_mode,
            is_weak_security=s.is_weak_security,
            polled_at=s.polled_at,
        )
        for s in ssids
    ]


@router.get(
    "/sticky-clients",
    summary="Clients dwelling on a congested AP instead of roaming",
)
def list_sticky_clients(
    controller_id: str,
    min_dwell_minutes: int = 30,
    util_threshold_pct: int = 70,
    db: Session = Depends(get_db),
    _: User = Depends(get_current_user),
    tenant_id=Depends(get_tenant_scope),
):
    """See wireless_service.get_sticky_clients for what "sticky" means
    here and its limits (dwell + AP-load proxy, not true multi-AP RSSI
    stickiness detection)."""
    from app.services import wireless_service
    device = _resolve_controller(db, controller_id, tenant_id=tenant_id)
    return wireless_service.get_sticky_clients(
        db, device.id, min_dwell_minutes=min_dwell_minutes, util_threshold_pct=util_threshold_pct
    )


@router.get(
    "/co-channel-report",
    summary="APs on the same switch sharing a radio channel (self-inflicted interference)",
)
def get_co_channel_report(
    controller_id: str | None = None,
    db: Session = Depends(get_db),
    _: User = Depends(get_current_user),
    tenant_id=Depends(get_tenant_scope),
):
    """See wireless_service.get_co_channel_report -- "same switch" is
    used as the physical-adjacency proxy since NetGuard has no RF
    survey/geolocation data for APs. Omit controller_id to report across
    every managed AP, since co-channel interference isn't scoped to a
    single WLC."""
    from app.services import wireless_service
    cid = None
    if controller_id:
        cid = _resolve_controller(db, controller_id, tenant_id=tenant_id).id
    elif tenant_id is not None:
        return []
    return wireless_service.get_co_channel_report(db, cid)


@router.get(
    "/aps/{ap_id}/history",
    summary="Historical client/utilization/noise trend for one AP",
)
def get_ap_history(
    ap_id: str,
    hours: int = 24,
    limit: int = 500,
    db: Session = Depends(get_db),
    _: User = Depends(get_current_user),
    tenant_id=Depends(get_tenant_scope),
):
    """Backed by VictoriaMetrics (wireless_service.poll_wireless_controller
    pushes every poll's AP gauges there) -- wireless_aps itself only ever
    holds the latest snapshot, so this is the only source for "was this
    AP degraded at 2pm yesterday"."""
    import datetime as _dt

    from app.core import vm_client
    from app.models.device import Device
    from app.models.wireless import WirelessAP

    try:
        aid = uuid.UUID(ap_id)
    except ValueError:
        raise HTTPException(status_code=422, detail="ap_id must be a valid UUID")
    ap = db.get(WirelessAP, aid)
    if ap is None:
        raise HTTPException(status_code=404, detail="Access point not found")
    if tenant_id is not None:
        if ap.controller_device_id is None:
            raise HTTPException(status_code=404, detail="Access point not found")
        ctrl = db.get(Device, ap.controller_device_id)
        if ctrl is None or ctrl.tenant_id != tenant_id:
            raise HTTPException(status_code=404, detail="Access point not found")
    end = _dt.datetime.now(_dt.timezone.utc)
    start = end - _dt.timedelta(hours=hours)
    step_seconds = max(60, int((hours * 3600) / max(limit, 1)))
    rows = vm_client.ap_metric_history(aid, start, end, step_seconds)
    return rows[-limit:]


@router.post("/aps/{ap_id}/check", summary="Check reachability of a manually-added AP")
def check_ap_reachability(
    ap_id: str,
    db: Session = Depends(get_db),
    _: User = Depends(WIRELESS_MANAGER_ROLES),
):
    """For manually-added APs (no SNMP controller polling them), checks
    the management/AP IP so the UI can show a live up/down status instead
    of a permanently-empty oper_status -- and, where supported (see
    wireless_service.poll_standalone_ap), also refreshes client_count and
    SSID details straight from the AP's own SNMP agent instead of
    leaving client_count frozen at whatever was typed in when the AP was
    first added.

    Reports TWO independent signals, not one collapsed boolean:
    is_reachable() (TCP connect to 22/443/80/23, or ICMP ping) and a real
    SNMP GET. These can legitimately disagree -- a hardened AP with SSH/
    web management disabled and only SNMP + a controller protocol
    reachable will fail every TCP probe and often has ICMP filtered too,
    while answering SNMP perfectly. Previously the SNMP poll only ran
    `if reachable`, so that AP would show "down"/no client-count refresh
    forever despite being fully manageable -- the SNMP attempt now always
    runs (when creds exist) regardless of the ping/TCP result, and
    oper_status is UP if EITHER signal succeeded, so a real management
    channel being up is never reported as down just because ping/SSH/web
    happen to be closed on that box.
    """
    from app.models.wireless import WirelessAP
    from app.services import wireless_service
    from app.services.reachability_service import is_reachable

    try:
        aid = uuid.UUID(ap_id)
    except ValueError:
        raise HTTPException(status_code=422, detail="ap_id must be a valid UUID")
    ap = db.get(WirelessAP, aid)
    if ap is None:
        raise HTTPException(status_code=404, detail="Access point not found")

    ip = ap.management_ip or ap.ap_ip_address
    if not ip:
        raise HTTPException(status_code=422, detail="AP has no management IP or AP IP address to check")
    _validate_probe_ip(ip)

    ping_reachable = is_reachable(ip)

    snmp_result = None
    snmp_ok = False
    if ap.source == "manual":
        snmp_result = wireless_service.poll_standalone_ap(db, ap)
        # poll_standalone_ap returns a plain dict with no "error" key on
        # success (see its per-vendor return statements) -- an "error"
        # key means it never got a usable SNMP response (bad creds, no
        # matching Device, unsupported vendor, or a genuinely empty/
        # unreachable agent), not that the poll merely didn't run.
        snmp_ok = isinstance(snmp_result, dict) and "error" not in snmp_result

    ap.oper_status = 1 if (ping_reachable or snmp_ok) else 0
    ap.polled_at = _datetime.datetime.now(_datetime.timezone.utc)
    db.commit()
    db.refresh(ap)

    out = _ap_to_read(ap).model_dump()
    out["snmp_poll"] = snmp_result
    # Explicit diagnostics for the UI -- see docstring above for why
    # these are surfaced separately instead of only the combined
    # oper_status, e.g. to show "ping/SSH/web unreachable, but SNMP is
    # working fine" rather than a flat, misleading "failed to connect".
    out["diagnostics"] = {
        "ping_or_tcp_reachable": ping_reachable,
        "snmp_reachable": snmp_ok,
        "snmp_error": snmp_result.get("error") if isinstance(snmp_result, dict) else None,
        "snmp_message": snmp_result.get("message") if isinstance(snmp_result, dict) else None,
    }
    return out


# ---------------------------------------------------------------------------
# On-demand poll trigger
# ---------------------------------------------------------------------------

def _do_poll(controller_id: str) -> None:
    """Background task: open a fresh DB session and call poll_wireless_controller."""
    import uuid as _uuid

    from app.core.database import SessionLocal
    from app.models.device import Device
    from app.services.wireless_service import poll_wireless_controller
    db = SessionLocal()
    try:
        device = db.get(Device, _uuid.UUID(controller_id))
        if device:
            poll_wireless_controller(db, device)
    except Exception:  # noqa: BLE001
        pass
    finally:
        db.close()


@router.post("/poll/{controller_id}", summary="Trigger on-demand wireless poll")
def trigger_poll(
    controller_id: str,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    _: User = Depends(WIRELESS_MANAGER_ROLES),
    tenant_id=Depends(get_tenant_scope),
):
    """Kicks off an immediate poll for the given controller in a
    background task.  Returns immediately; the client should re-fetch
    /wireless/aps and /wireless/ssids a few seconds later."""
    device = _resolve_controller(db, controller_id, tenant_id=tenant_id)
    background_tasks.add_task(_do_poll, str(device.id))
    return {"status": "polling", "controller_id": str(device.id), "hostname": device.hostname}


def _do_poll_fleet(controller_ids: list[str]) -> None:
    from app.services.wireless_service import poll_controllers_concurrently

    poll_controllers_concurrently(controller_ids, max_workers=4)


@router.post("/poll-fleet", summary="Trigger concurrent wireless poll across all eligible controllers")
def trigger_fleet_poll(
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    _: User = Depends(WIRELESS_MANAGER_ROLES),
    tenant_id=Depends(get_tenant_scope),
):
    """Schedule a bounded concurrent poll across all SNMP/RESTCONF/cloud wireless controllers."""
    from app.models.device import Device

    q = db.query(Device.id).filter(
        (Device.supports_snmp.is_(True))
        | (Device.supports_restconf.is_(True))
        | (Device.supports_cloud_api.is_(True))
    )
    if tenant_id is not None:
        q = q.filter(Device.tenant_id == tenant_id)
    controllers = q.all()
    ids = [str(row[0]) for row in controllers]
    if ids:
        background_tasks.add_task(_do_poll_fleet, ids)
    return {"status": "polling", "controller_count": len(ids)}

