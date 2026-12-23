"""End-Host Switchport Tracker (MAC address table + ARP + LLDP/CDP correlation).

Answers the classic NOC question: "Where is IP or MAC X plugged in right now?"
Walks BRIDGE-MIB / Q-BRIDGE-MIB MAC tables, maps bridge ports -> ifIndex -> ifName,
marks uplink/trunk ports (via DiscoveredNeighbor + switchport VLAN mode), joins
ARP IP addresses, persists rows, and provides fast fleet-wide IP/MAC lookup.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timezone

from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.models.device import Device
from app.models.discovered_neighbor import DiscoveredNeighbor
from app.models.network_ops import MacAddressEntry
from app.services.snmp_service import (
    SnmpAuthConfig,
    _discover_arp_table,
    _walk,
    walk_switchport_vlans,
)

logger = logging.getLogger("netguard.mac_tracker")

# BRIDGE-MIB & Q-BRIDGE-MIB
_OID_DOT1D_TP_FDB_PORT = "1.3.6.1.2.1.17.4.3.1.2"      # dot1dTpFdbPort.<6-byte-mac-decimal> -> bridgePort
_OID_DOT1D_BASE_PORT_IF = "1.3.6.1.2.1.17.1.4.1.2"     # dot1dBasePortIfIndex.<bridgePort> -> ifIndex
_OID_DOT1Q_TP_FDB_PORT = "1.3.6.1.2.1.17.7.1.2.2.1.2"  # dot1qTpFdbPort.<fdbId>.<6-byte-mac-decimal> -> bridgePort
_OID_IF_NAME = "1.3.6.1.2.1.31.1.1.1.1"
_OID_IF_DESCR = "1.3.6.1.2.1.2.2.1.2"


def normalize_mac(raw: str | None) -> str:
    """Normalizes any MAC representation (aa:bb:cc:dd:ee:ff, aabb.ccdd.eeff,
    aa-bb-cc-dd-ee-ff) into lowercase colon-separated aa:bb:cc:dd:ee:ff."""
    if not raw:
        return ""
    hex_chars = re.sub(r"[^0-9a-fA-F]", "", raw).lower()
    if len(hex_chars) != 12:
        return raw.strip().lower()
    return ":".join(hex_chars[i:i + 2] for i in range(0, 12, 2))


def _mac_from_oid_suffix(parts: list[str]) -> str | None:
    if len(parts) < 6:
        return None
    try:
        octets = [int(p) for p in parts[-6:]]
        if any(o < 0 or o > 255 for o in octets):
            return None
        return ":".join(f"{o:02x}" for o in octets)
    except ValueError:
        return None


def walk_mac_table(ip_address: str, auth: SnmpAuthConfig, timeout: float = 3.0) -> list[dict]:
    """Walks Q-BRIDGE-MIB (with VLAN) and falls back to BRIDGE-MIB, mapping
    bridge ports to physical ifIndex + interface name."""
    bridge_to_if = _walk(ip_address, auth, _OID_DOT1D_BASE_PORT_IF, timeout)
    if_names = _walk(ip_address, auth, _OID_IF_NAME, timeout) or _walk(ip_address, auth, _OID_IF_DESCR, timeout)

    entries: list[dict] = []
    seen: set[tuple[str, int | None, str | None]] = set()

    # 1. Try Q-BRIDGE-MIB first (includes VLAN ID / FDB ID in index)
    q_fdb = _walk(ip_address, auth, _OID_DOT1Q_TP_FDB_PORT, timeout)
    for oid_idx, bridge_port in q_fdb.items():
        parts = oid_idx.split(".")
        if len(parts) < 7:
            continue
        mac = _mac_from_oid_suffix(parts)
        if not mac:
            continue
        try:
            vlan_id = int(parts[0])
        except ValueError:
            vlan_id = None
        bp = str(bridge_port).strip()
        if bp == "0":
            continue
        if_index = str(bridge_to_if.get(bp, bp))
        if_name = if_names.get(if_index)
        key = (mac, vlan_id, if_index)
        if key not in seen:
            seen.add(key)
            entries.append({
                "mac_address": mac,
                "vlan_id": vlan_id,
                "if_index": if_index,
                "interface_name": if_name,
            })

    # 2. Fallback / supplement with classic BRIDGE-MIB
    if not entries:
        b_fdb = _walk(ip_address, auth, _OID_DOT1D_TP_FDB_PORT, timeout)
        for oid_idx, bridge_port in b_fdb.items():
            parts = oid_idx.split(".")
            mac = _mac_from_oid_suffix(parts)
            if not mac:
                continue
            bp = str(bridge_port).strip()
            if bp == "0":
                continue
            if_index = str(bridge_to_if.get(bp, bp))
            if_name = if_names.get(if_index)
            key = (mac, None, if_index)
            if key not in seen:
                seen.add(key)
                entries.append({
                    "mac_address": mac,
                    "vlan_id": None,
                    "if_index": if_index,
                    "interface_name": if_name,
                })

    return entries


def sync_device_mac_table(db: Session, device: Device, auth: SnmpAuthConfig) -> list[dict]:
    """Walks the device's MAC table + ARP table, correlates with LLDP/CDP
    neighbor ports and switchport VLAN modes to flag trunks/uplinks, and
    persists the current MAC table snapshot for `device`."""
    mac_rows = walk_mac_table(device.ip_address, auth)
    arp_rows = _discover_arp_table(device.ip_address, auth, timeout=3.0)
    vlan_info = walk_switchport_vlans(device.ip_address, auth, timeout=3.0)

    arp_by_mac: dict[str, str] = {}
    for a in arp_rows:
        m = normalize_mac(a.get("mac"))
        if m and a.get("ip"):
            arp_by_mac[m] = a["ip"]

    # Also build fleet-wide IP-by-MAC fallback from existing DB MacAddressEntry ARP rows
    existing_ip_map = {
        normalize_mac(row.mac_address): row.ip_address
        for row in db.query(MacAddressEntry).filter(MacAddressEntry.ip_address.isnot(None)).all()
    }

    # Ports with LLDP/CDP neighbors are uplinks/inter-switch links (or AP uplinks)
    neighbor_ports = {
        (n.local_port or "").strip().lower()
        for n in db.query(DiscoveredNeighbor).filter(DiscoveredNeighbor.device_id == device.id).all()
        if n.local_port
    }

    # Lower-case lookup map since walk_switchport_vlans() keys by interface name (ifDescr),
    # and entries use "mode": "trunk"|"access" (not if_index or "port_mode").
    vlan_by_name = {k.strip().lower(): v for k, v in (vlan_info or {}).items()}

    # Count distinct VLANs seen per port in the MAC table itself as a fallback trunk signal.
    vlans_seen_by_port: dict[str, set[int]] = {}
    for r in mac_rows:
        pname = (r.get("interface_name") or "").strip().lower()
        vid = r.get("vlan_id")
        if pname and vid is not None:
            try:
                vlans_seen_by_port.setdefault(pname, set()).add(int(vid))
            except (ValueError, TypeError):
                pass

    now = datetime.now(timezone.utc)
    db.query(MacAddressEntry).filter(MacAddressEntry.device_id == device.id).delete()

    enriched: list[dict] = []
    for r in mac_rows:
        mac = normalize_mac(r["mac_address"])
        if_index = r.get("if_index")
        if_name = r.get("interface_name")
        if_name_norm = (if_name or "").strip().lower()
        port_vlan = vlan_by_name.get(if_name_norm) or vlan_info.get(str(if_index), {}) or {}
        mode = str(port_vlan.get("mode") or port_vlan.get("port_mode") or "").lower()
        is_trunk = (
            mode == "trunk"
            or if_name_norm in neighbor_ports
            or len(vlans_seen_by_port.get(if_name_norm, set())) > 1
        )
        vlan_id = r.get("vlan_id")
        if vlan_id is None and port_vlan.get("vlan"):
            try:
                vlan_id = int(str(port_vlan["vlan"]))
            except ValueError:
                pass
        ip_addr = arp_by_mac.get(mac) or existing_ip_map.get(mac)

        db.add(
            MacAddressEntry(
                tenant_id=device.tenant_id,
                device_id=device.id,
                mac_address=mac,
                ip_address=ip_addr,
                vlan_id=vlan_id,
                if_index=str(if_index) if if_index is not None else None,
                interface_name=if_name,
                is_trunk=is_trunk,
                last_seen_at=now,
            )
        )
        enriched.append({
            "mac_address": mac,
            "ip_address": ip_addr,
            "vlan_id": vlan_id,
            "if_index": if_index,
            "interface_name": if_name,
            "is_trunk": is_trunk,
            "port_mode": "trunk" if is_trunk else "access",
            "last_seen_at": now.isoformat(),
        })

    db.commit()
    return enriched


def list_device_mac_table(db: Session, device_id, *, include_trunks: bool = True) -> list[MacAddressEntry]:
    q = db.query(MacAddressEntry).filter(MacAddressEntry.device_id == device_id)
    if not include_trunks:
        q = q.filter(MacAddressEntry.is_trunk.is_(False))
    return q.order_by(MacAddressEntry.is_trunk.asc(), MacAddressEntry.interface_name.asc()).all()


def locate_endpoint(db: Session, query: str, *, tenant_id=None, include_trunks: bool = False) -> list[dict]:
    """Fleet-wide IP / MAC / hostname / port switchport mapper.
    Access ports are sorted first (non-trunk edges where the endpoint is
    physically plugged in). Enriches each hit with latest interface status,
    LLDP/CDP neighbor info, and IPAM hostname/OS/vendor when available."""
    from app.models.interface_status import InterfaceStatus
    from app.models.subnet import SubnetScannedHost

    raw = (query or "").strip()
    if not raw:
        return []

    norm_mac = normalize_mac(raw)
    hex_only = re.sub(r"[^0-9a-fA-F]", "", raw).lower()
    mac_pattern = f"%{norm_mac}%" if ":" in norm_mac else f"%{raw.lower()}%"
    plain_pattern = f"%{raw.lower()}%"

    # Allow searching by IPAM hostname (maps matching hostnames -> IPs)
    ipam_matched_ips = [
        ip
        for (ip,) in db.query(SubnetScannedHost.ip_address)
        .filter(func.lower(func.coalesce(SubnetScannedHost.hostname, "")).like(plain_pattern))
        .limit(50)
        .all()
        if ip
    ]

    q = db.query(
        MacAddressEntry,
        Device.hostname,
        Device.ip_address,
        Device.site,
        Device.status,
    ).join(Device, MacAddressEntry.device_id == Device.id)
    if tenant_id is not None:
        q = q.filter(Device.tenant_id == tenant_id)
    if not include_trunks:
        q = q.filter(MacAddressEntry.is_trunk.is_(False))

    filters = [
        func.lower(MacAddressEntry.mac_address).like(mac_pattern),
        func.lower(func.coalesce(MacAddressEntry.ip_address, "")).like(plain_pattern),
        func.lower(func.coalesce(MacAddressEntry.interface_name, "")).like(plain_pattern),
        func.lower(Device.hostname).like(plain_pattern),
    ]
    if ipam_matched_ips:
        filters.append(MacAddressEntry.ip_address.in_(ipam_matched_ips))
    if len(hex_only) >= 4:
        colon_partial = ":".join(hex_only[i:i + 2] for i in range(0, len(hex_only), 2))
        filters.append(func.lower(MacAddressEntry.mac_address).like(f"%{colon_partial}%"))

    rows = q.filter(or_(*filters)).order_by(
        MacAddressEntry.is_trunk.asc(),
        MacAddressEntry.last_seen_at.desc(),
    ).limit(100).all()

    if not rows:
        return []

    device_ids = list({entry.device_id for entry, *_ in rows})
    ips = list({entry.ip_address for entry, *_ in rows if entry.ip_address})

    # Batch-fetch latest interface oper status per (device_id, if_index/if_descr)
    status_by_idx: dict[tuple, str] = {}
    status_by_descr: dict[tuple, str] = {}
    for st in (
        db.query(InterfaceStatus)
        .filter(InterfaceStatus.device_id.in_(device_ids))
        .order_by(InterfaceStatus.changed_at.desc())
        .all()
    ):
        val = st.status.value if hasattr(st.status, "value") else str(st.status)
        if st.if_index and (st.device_id, str(st.if_index)) not in status_by_idx:
            status_by_idx[(st.device_id, str(st.if_index))] = val
        if st.if_descr:
            key = (st.device_id, st.if_descr.strip().lower())
            if key not in status_by_descr:
                status_by_descr[key] = val

    # Batch-fetch LLDP/CDP neighbors per (device_id, local_port)
    nbr_by_port: dict[tuple, DiscoveredNeighbor] = {}
    for nb in (
        db.query(DiscoveredNeighbor)
        .filter(DiscoveredNeighbor.device_id.in_(device_ids))
        .all()
    ):
        if nb.local_port:
            nbr_by_port[(nb.device_id, nb.local_port.strip().lower())] = nb

    # Batch-fetch IPAM host enrichment by IP
    ipam_by_ip: dict[str, SubnetScannedHost] = {}
    if ips:
        for h in db.query(SubnetScannedHost).filter(SubnetScannedHost.ip_address.in_(ips)).all():
            ipam_by_ip[h.ip_address] = h

    results: list[dict] = []
    for entry, switch_host, switch_ip, switch_site, switch_status in rows:
        port_norm = (entry.interface_name or "").strip().lower()
        nb = nbr_by_port.get((entry.device_id, port_norm)) if port_norm else None
        iface_status = (
            status_by_idx.get((entry.device_id, str(entry.if_index)))
            if entry.if_index is not None
            else None
        ) or (status_by_descr.get((entry.device_id, port_norm)) if port_norm else None)
        ipam = ipam_by_ip.get(entry.ip_address) if entry.ip_address else None
        port_mode = (nb.port_mode if nb and nb.port_mode else ("trunk" if entry.is_trunk else "access"))
        sw_status_val = switch_status.value if hasattr(switch_status, "value") else str(switch_status)

        results.append(
            {
                "device_id": str(entry.device_id),
                "switch_hostname": switch_host,
                "switch_ip": switch_ip,
                "switch_site": switch_site,
                "switch_status": sw_status_val,
                "mac_address": entry.mac_address,
                "ip_address": entry.ip_address,
                "vlan_id": entry.vlan_id,
                "if_index": entry.if_index,
                "interface_name": entry.interface_name,
                "interface_status": iface_status,
                "is_trunk": entry.is_trunk,
                "port_mode": port_mode,
                "trunk_vlans": nb.trunk_vlans if nb else None,
                "neighbor_name": nb.neighbor_name if nb else None,
                "neighbor_port": nb.neighbor_port if nb else None,
                "neighbor_platform": nb.neighbor_platform if nb else None,
                "endpoint_hostname": ipam.hostname if ipam else None,
                "endpoint_os": ipam.os_guess if ipam else None,
                "endpoint_device_type": ipam.device_type if ipam else None,
                "mac_vendor": ipam.mac_vendor if ipam else None,
                "last_seen_at": entry.last_seen_at,
            }
        )
    return results
