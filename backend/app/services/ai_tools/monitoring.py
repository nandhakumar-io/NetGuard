"""Monitoring tools: device health, interfaces, CPU, RAM, latency, packet loss."""
from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import desc
from sqlalchemy.orm import Session

from app.core import vm_client
from app.models.device import Device, DeviceStatus
from app.models.interface_status import InterfaceOperStatus, InterfaceStatus
from app.services.ai_tools import ToolResult, ToolSpec


def _scoped_devices(db: Session, tenant_id: uuid.UUID | None, device_hint: str | None = None) -> list[Device]:
    q = db.query(Device)
    if tenant_id is not None:
        q = q.filter(Device.tenant_id == tenant_id)
    devices = q.all()
    if device_hint:
        low = device_hint.lower()
        matched = [
            d for d in devices
            if low in (d.hostname or "").lower() or low in (d.ip_address or "").lower()
        ]
        if matched:
            return matched
    return devices


def get_device_health(
    db: Session,
    params: dict[str, Any],
    tenant_id: uuid.UUID | None = None,
) -> ToolResult:
    device_hint = params.get("device_hint")
    devices = _scoped_devices(db, tenant_id, device_hint=device_hint)
    by_status: dict[str, int] = {}
    by_vendor: dict[str, int] = {}
    unhealthy: list[dict[str, Any]] = []
    sources: list[dict[str, Any]] = []

    for dev in devices:
        status_val = dev.status.value if hasattr(dev.status, "value") else str(dev.status)
        vendor_val = dev.vendor.value if hasattr(dev.vendor, "value") else str(dev.vendor)
        by_status[status_val] = by_status.get(status_val, 0) + 1
        by_vendor[vendor_val] = by_vendor.get(vendor_val, 0) + 1

        if dev.status in (DeviceStatus.OFFLINE, DeviceStatus.DEGRADED, DeviceStatus.UNKNOWN) or dev.manual_degraded:
            item = {
                "id": str(dev.id),
                "hostname": dev.hostname,
                "ip_address": dev.ip_address,
                "vendor": vendor_val,
                "device_type": dev.device_type,
                "status": status_val,
                "site": dev.site,
                "last_reachability_poll_at": dev.last_reachability_poll_at.isoformat() if dev.last_reachability_poll_at else None,
            }
            unhealthy.append(item)
            sources.append({
                "source_type": "device_health",
                "title": f"{dev.hostname} ({dev.ip_address}) — {status_val.upper()}",
                "summary": f"Vendor: {vendor_val}, type: {dev.device_type or 'network'}, site: {dev.site or 'default'}, status: {status_val}.",
                "url": f"/devices/{dev.id}",
                "score": 9.0 if dev.status == DeviceStatus.OFFLINE else 7.5,
                "metadata": item,
            })

    if not unhealthy and devices:
        for dev in devices[:5]:
            status_val = dev.status.value if hasattr(dev.status, "value") else str(dev.status)
            vendor_val = dev.vendor.value if hasattr(dev.vendor, "value") else str(dev.vendor)
            sources.append({
                "source_type": "device_health",
                "title": f"{dev.hostname} ({dev.ip_address}) — {status_val.upper()}",
                "summary": f"Vendor: {vendor_val}, type: {dev.device_type or 'network'}, status: {status_val}.",
                "url": f"/devices/{dev.id}",
                "score": 5.0,
                "metadata": {"id": str(dev.id), "hostname": dev.hostname, "status": status_val, "vendor": vendor_val},
            })

    summary = (
        f"Evaluated {len(devices)} device(s): "
        + ", ".join(f"{k}={v}" for k, v in sorted(by_status.items()))
        + f". Unhealthy/unknown: {len(unhealthy)}."
    )
    return ToolResult(
        tool_name="get_device_health",
        category="monitoring",
        summary=summary,
        data={
            "total_devices": len(devices),
            "by_status": by_status,
            "by_vendor": by_vendor,
            "unhealthy_devices": unhealthy[:20],
        },
        sources=sources[:12],
    )


def get_interface_status(
    db: Session,
    params: dict[str, Any],
    tenant_id: uuid.UUID | None = None,
) -> ToolResult:
    devices = _scoped_devices(db, tenant_id, device_hint=params.get("device_hint"))
    dev_map = {d.id: d for d in devices}
    if not dev_map:
        return ToolResult(
            tool_name="get_interface_status",
            category="monitoring",
            summary="No scoped devices found for interface status query.",
            data={"interfaces": [], "down_count": 0},
        )

    rows = (
        db.query(InterfaceStatus)
        .filter(InterfaceStatus.device_id.in_(list(dev_map.keys())))
        .order_by(desc(InterfaceStatus.changed_at))
        .limit(60)
        .all()
    )

    latest_per_if: dict[tuple[Any, str], InterfaceStatus] = {}
    for row in rows:
        key = (row.device_id, row.if_descr)
        if key not in latest_per_if:
            latest_per_if[key] = row

    down_ifs: list[dict[str, Any]] = []
    sources: list[dict[str, Any]] = []
    for row in latest_per_if.values():
        dev = dev_map.get(row.device_id)
        if not dev:
            continue
        is_down = row.status == InterfaceOperStatus.DOWN
        if is_down:
            item = {
                "device_id": str(dev.id),
                "hostname": dev.hostname,
                "interface": row.if_descr,
                "status": row.status.value if hasattr(row.status, "value") else str(row.status),
                "previous_status": row.previous_status.value if row.previous_status and hasattr(row.previous_status, "value") else None,
                "changed_at": row.changed_at.isoformat() if row.changed_at else None,
            }
            down_ifs.append(item)
            sources.append({
                "source_type": "interface_status",
                "title": f"{dev.hostname} {row.if_descr} — DOWN",
                "summary": f"Interface {row.if_descr} on {dev.hostname} transitioned to DOWN (prev: {item['previous_status'] or 'unknown'}).",
                "url": f"/devices/{dev.id}",
                "score": 8.0,
                "metadata": item,
            })

    summary = f"Checked {len(latest_per_if)} recent interface(s) across {len(dev_map)} device(s); {len(down_ifs)} currently DOWN."
    return ToolResult(
        tool_name="get_interface_status",
        category="monitoring",
        summary=summary,
        data={
            "checked_interfaces": len(latest_per_if),
            "down_count": len(down_ifs),
            "down_interfaces": down_ifs[:20],
        },
        sources=sources[:12],
    )


def get_device_metrics(
    db: Session,
    params: dict[str, Any],
    tenant_id: uuid.UUID | None = None,
) -> ToolResult:
    devices = _scoped_devices(db, tenant_id, device_hint=params.get("device_hint"))
    dev_map = {d.id: d for d in devices}

    metrics_snapshot: dict[Any, dict[str, Any]] = {}
    health_snapshot: dict[Any, dict[str, Any]] = {}
    try:
        metrics_snapshot = vm_client.fleet_latest_metrics() or {}
    except Exception:  # noqa: BLE001
        metrics_snapshot = {}
    try:
        health_snapshot = vm_client.fleet_latest_health() or {}
    except Exception:  # noqa: BLE001
        health_snapshot = {}

    rows: list[dict[str, Any]] = []
    sources: list[dict[str, Any]] = []
    for dev_id, dev in dev_map.items():
        m = metrics_snapshot.get(dev_id) or {}
        h = health_snapshot.get(dev_id) or {}
        cpu = m.get("cpu_utilization_pct")
        mem = m.get("memory_utilization_pct")
        rtt = h.get("rtt_ms") or m.get("rtt_ms")
        loss = h.get("packet_loss_pct") or m.get("packet_loss_pct")
        if cpu is None and mem is None and rtt is None and loss is None:
            continue
        item = {
            "device_id": str(dev_id),
            "hostname": dev.hostname,
            "ip_address": dev.ip_address,
            "cpu_pct": round(float(cpu), 1) if cpu is not None else None,
            "memory_pct": round(float(mem), 1) if mem is not None else None,
            "latency_ms": round(float(rtt), 2) if rtt is not None else None,
            "packet_loss_pct": round(float(loss), 1) if loss is not None else None,
        }
        rows.append(item)
        high_pressure = (
            (item["cpu_pct"] is not None and item["cpu_pct"] >= 80)
            or (item["memory_pct"] is not None and item["memory_pct"] >= 80)
            or (item["packet_loss_pct"] is not None and item["packet_loss_pct"] >= 5)
        )
        parts = []
        if item["cpu_pct"] is not None:
            parts.append(f"CPU {item['cpu_pct']}%")
        if item["memory_pct"] is not None:
            parts.append(f"RAM {item['memory_pct']}%")
        if item["latency_ms"] is not None:
            parts.append(f"latency {item['latency_ms']}ms")
        if item["packet_loss_pct"] is not None:
            parts.append(f"loss {item['packet_loss_pct']}%")
        sources.append({
            "source_type": "device_metrics",
            "title": f"{dev.hostname} Telemetry",
            "summary": ", ".join(parts),
            "url": f"/devices/{dev.id}",
            "score": 8.5 if high_pressure else 6.0,
            "metadata": item,
        })

    rows.sort(
        key=lambda r: (r["cpu_pct"] or 0) + (r["memory_pct"] or 0) + (r["packet_loss_pct"] or 0) * 5,
        reverse=True,
    )
    summary = (
        f"Retrieved live CPU/RAM/latency/packet-loss telemetry for {len(rows)} of {len(dev_map)} device(s)."
        if rows
        else f"No live VictoriaMetrics samples available yet for {len(dev_map)} scoped device(s)."
    )
    return ToolResult(
        tool_name="get_device_metrics",
        category="monitoring",
        summary=summary,
        data={"device_metrics": rows[:20], "sampled_count": len(rows)},
        sources=sources[:12],
    )


def get_wireless_status(
    db: Session,
    params: dict[str, Any],
    tenant_id: uuid.UUID | None = None,
) -> ToolResult:
    from app.models.wireless import WirelessAP

    dev_map = {d.id: d for d in _scoped_devices(db, tenant_id)}
    q = db.query(WirelessAP)
    if tenant_id is not None and dev_map:
        q = q.filter(WirelessAP.controller_device_id.in_(list(dev_map.keys())))
    elif tenant_id is not None and not dev_map:
        return ToolResult(
            tool_name="get_wireless_status",
            category="monitoring",
            summary="No scoped wireless controllers or APs found.",
            data={"aps": [], "total_aps": 0, "total_clients": 0},
        )
    aps = q.limit(60).all()
    total_clients = sum(int(ap.client_count or 0) for ap in aps)
    items = []
    sources = []
    for ap in aps:
        item = {
            "ap_name": ap.ap_name,
            "ap_model": ap.ap_model,
            "vendor": ap.vendor,
            "site": ap.site,
            "ip": ap.ap_ip_address or ap.management_ip,
            "oper_status": ap.oper_status,
            "client_count": ap.client_count,
            "channel_util_2g": ap.channel_util_2g,
            "channel_util_5g": ap.channel_util_5g,
            "channel_util_6g": ap.channel_util_6g,
            "noise_5g": ap.noise_5g,
            "rf_profile": ap.rf_profile,
        }
        items.append(item)
        if len(sources) < 10:
            sources.append({
                "source_type": "wireless_ap",
                "title": f"AP {ap.ap_name or ap.external_id or 'unnamed'} ({ap.vendor})",
                "summary": f"Clients: {ap.client_count or 0}, 5GHz util: {ap.channel_util_5g or 'n/a'}%, site: {ap.site or 'default'}.",
                "url": "/wireless",
                "score": 6.5,
                "metadata": item,
            })
    return ToolResult(
        tool_name="get_wireless_status",
        category="monitoring",
        summary=f"Found {len(aps)} wireless AP(s) serving {total_clients} connected client(s).",
        data={"total_aps": len(aps), "total_clients": total_clients, "aps": items[:25]},
        sources=sources,
    )


def get_device_inventory_details(
    db: Session,
    params: dict[str, Any],
    tenant_id: uuid.UUID | None = None,
) -> ToolResult:
    devices = _scoped_devices(db, tenant_id, device_hint=params.get("device_hint"))
    items = []
    sources = []
    for d in devices[:30]:
        item = {
            "id": str(d.id),
            "hostname": d.hostname,
            "ip_address": d.ip_address,
            "vendor": d.vendor.value if hasattr(d.vendor, "value") else str(d.vendor),
            "platform": d.platform,
            "model": d.model,
            "os_version": d.os_version,
            "serial_number": d.serial_number,
            "device_type": d.device_type,
            "device_role": d.device_role,
            "site": d.site,
            "data_center": d.data_center,
            "rack": d.rack,
            "lifecycle_state": d.lifecycle_state.value if hasattr(d.lifecycle_state, "value") else str(d.lifecycle_state),
            "status": d.status.value if hasattr(d.status, "value") else str(d.status),
            "supports_snmp": bool(d.supports_snmp),
            "supports_netconf": bool(d.supports_netconf),
            "supports_restconf": bool(d.supports_restconf),
            "supports_gnmi": bool(d.supports_gnmi),
            "flagged_unstable": bool(d.flagged_unstable),
            "tags": d.tags,
        }
        items.append(item)
        if len(sources) < 10:
            sources.append({
                "source_type": "device_inventory",
                "title": f"{d.hostname} ({item['vendor']} {d.model or d.platform or ''})".strip(),
                "summary": f"IP {d.ip_address}, OS {d.os_version or 'unknown'}, site {d.site or 'default'}, role {d.device_role or d.device_type or 'network'}.",
                "url": f"/devices/{d.id}",
                "score": 6.0,
                "metadata": item,
            })
    return ToolResult(
        tool_name="get_device_inventory_details",
        category="monitoring",
        summary=f"Retrieved read-only inventory profile for {len(items)} device(s) (credentials excluded).",
        data={"devices": items},
        sources=sources,
    )


def get_device_status_history(
    db: Session,
    params: dict[str, Any],
    tenant_id: uuid.UUID | None = None,
) -> ToolResult:
    from app.models.device_status_history import DeviceStatusHistory

    devices = _scoped_devices(db, tenant_id, device_hint=params.get("device_hint"))
    dev_map = {d.id: d for d in devices}
    if not dev_map:
        return ToolResult(
            tool_name="get_device_status_history",
            category="monitoring",
            summary="No scoped devices found for status history.",
            data={"transitions": [], "flap_counts": {}},
        )
    rows = (
        db.query(DeviceStatusHistory)
        .filter(DeviceStatusHistory.device_id.in_(list(dev_map.keys())))
        .order_by(desc(DeviceStatusHistory.changed_at))
        .limit(50)
        .all()
    )
    flap_counts: dict[str, int] = {}
    items = []
    sources = []
    for r in rows:
        dev = dev_map.get(r.device_id)
        name = dev.hostname if dev else str(r.device_id)
        flap_counts[name] = flap_counts.get(name, 0) + 1
        item = {
            "device": name,
            "status": r.status.value if hasattr(r.status, "value") else str(r.status),
            "previous_status": r.previous_status.value if r.previous_status and hasattr(r.previous_status, "value") else None,
            "changed_at": r.changed_at.isoformat() if r.changed_at else None,
        }
        items.append(item)
        if len(sources) < 10:
            sources.append({
                "source_type": "status_history",
                "title": f"{name}: {item['previous_status'] or 'init'} → {item['status']}",
                "summary": f"Status transition recorded at {item['changed_at'] or 'unknown'}.",
                "url": f"/devices/{r.device_id}",
                "score": 7.0,
                "metadata": item,
            })
    return ToolResult(
        tool_name="get_device_status_history",
        category="monitoring",
        summary=f"Retrieved {len(items)} recent status transition(s) across {len(flap_counts)} device(s).",
        data={"transitions": items[:25], "flap_counts": flap_counts},
        sources=sources,
    )


def get_flow_analytics(
    db: Session,
    params: dict[str, Any],
    tenant_id: uuid.UUID | None = None,
) -> ToolResult:
    from app.services import health_service

    minutes = int(params.get("minutes") or 60)
    try:
        talkers = health_service.top_talkers(db, minutes=minutes, limit=10) or []
    except Exception:  # noqa: BLE001
        talkers = []
    try:
        convos = health_service.top_conversations(db, minutes=minutes, limit=8) or []
    except Exception:  # noqa: BLE001
        convos = []
    try:
        protos = health_service.protocol_breakdown(db, minutes=minutes) or []
    except Exception:  # noqa: BLE001
        protos = []

    sources = []
    if talkers:
        sources.append({
            "source_type": "flow_analytics",
            "title": f"Top Talkers (last {minutes}m)",
            "summary": f"{len(talkers)} active flow talker(s) identified.",
            "url": "/traffic",
            "score": 6.5,
            "metadata": {"top_talkers": talkers[:5]},
        })
    if protos:
        sources.append({
            "source_type": "flow_analytics",
            "title": f"Protocol Breakdown (last {minutes}m)",
            "summary": ", ".join(str(p.get("protocol") or p.get("name")) for p in protos[:5]),
            "url": "/traffic",
            "score": 6.0,
            "metadata": {"protocols": protos[:6]},
        })
    return ToolResult(
        tool_name="get_flow_analytics",
        category="monitoring",
        summary=f"Flow analytics ({minutes}m): {len(talkers)} top talker(s), {len(convos)} conversation(s), {len(protos)} protocol(s).",
        data={"minutes": minutes, "top_talkers": talkers, "top_conversations": convos, "protocols": protos},
        sources=sources,
    )


TOOLS: tuple[ToolSpec, ...] = (
    ToolSpec(
        name="get_device_health",
        category="monitoring",
        description="Summarize fleet and per-device health status, vendor mix, and offline/degraded devices.",
        keywords=("health", "status", "down", "offline", "degraded", "unreachable", "device", "devices", "up", "fleet"),
        fn=get_device_health,
    ),
    ToolSpec(
        name="get_interface_status",
        category="monitoring",
        description="Inspect recent interface state transitions and currently DOWN interfaces.",
        keywords=("interface", "interfaces", "port", "ports", "link", "optical", "sfp", "flap", "flapping", "error"),
        fn=get_interface_status,
    ),
    ToolSpec(
        name="get_device_metrics",
        category="monitoring",
        description="Read latest CPU, RAM/memory, latency (RTT), and packet loss telemetry.",
        keywords=("cpu", "ram", "memory", "latency", "rtt", "ping", "packet", "loss", "utilization", "metric", "metrics", "performance"),
        fn=get_device_metrics,
    ),
    ToolSpec(
        name="get_wireless_status",
        category="monitoring",
        description="Inspect wireless AP health, client counts, RF noise, and channel utilization.",
        keywords=("wireless", "wifi", "wi-fi", "ap", "access point", "ssid", "rf", "channel", "clients"),
        fn=get_wireless_status,
    ),
    ToolSpec(
        name="get_device_inventory_details",
        category="monitoring",
        description="Read full device inventory metadata (vendor, model, OS, serial, site, rack, capabilities; no credentials).",
        keywords=(
            "inventory", "model", "serial", "firmware", "os", "version", "versions",
            "junos", "ios", "ios-xe", "nx-os", "eos", "routeros", "fortios", "pan-os",
            "software", "release", "platform", "rack", "site", "datacenter", "vendor",
            "cisco", "mikrotik", "juniper", "fortinet", "arista", "palo alto",
        ),
        fn=get_device_inventory_details,
    ),
    ToolSpec(
        name="get_device_status_history",
        category="monitoring",
        description="Inspect recent device up/down status transitions and flapping history.",
        keywords=("history", "flapping", "flap", "uptime", "transition", "transitions", "reboot", "unstable"),
        fn=get_device_status_history,
    ),
    ToolSpec(
        name="get_flow_analytics",
        category="monitoring",
        description="Inspect NetFlow/sFlow/IPFIX top talkers, conversations, and protocol breakdown.",
        keywords=("netflow", "sflow", "ipfix", "flow", "flows", "talker", "talkers", "conversation", "protocol", "bandwidth"),
        fn=get_flow_analytics,
    ),
)
