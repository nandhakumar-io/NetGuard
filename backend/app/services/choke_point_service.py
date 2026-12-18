"""Campus Network Choke-Point Monitor & Bottleneck Identifier Engine.

Designed specifically for medium-to-large switched campus topologies (~300+
switches) where per-device SNMP/HTTP/SQL loops would time out:

- Collects PostgreSQL state in O(1) bulk queries (Device, DiscoveredNeighbor,
  24h InterfaceStatus flap counts, unresolved Alerts, WirelessAP rows).
- Pulls fleet-wide device AND per-interface metrics from VictoriaMetrics in
  2 parallel instant PromQL queries (`fleet_latest_metrics` +
  `fleet_latest_interface_metrics`).
- Computes graph articulation points (SPOFs), bridge uplinks, and exact
  downstream blast-radius (`downstream_impacted`) in a single iterative
  O(V + E) Tarjan DFS pass (safe for deep daisy chains without hitting
  Python's recursion limit).
- Emits deterministic, machine-readable `BOTTLENECK_TAG_CATALOG` identifier
  tags on every constrained switch and link alongside composite 0-100 choke
  scores, building/site hotspots, and layer (core/distribution/access) stats.
"""
from __future__ import annotations

import datetime as _dt
import logging
import re
import time
import uuid
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core import vm_client
from app.models.alert import Alert, AlertSeverity, AlertSource
from app.models.device import Device, DeviceLifecycleState, DeviceStatus
from app.models.discovered_neighbor import DiscoveredNeighbor
from app.models.interface_status import InterfaceStatus
from app.models.wireless import WirelessAP
from app.services import alert_service, redis_cache

logger = logging.getLogger("netguard.choke_points")

CHOKE_POINT_ALERT_PREFIX = "Choke Point: "
_DEFAULT_LOOKBACK_HOURS = 24
_STALE_POLL_MINUTES = 15
_MAC_STRIP_RE = re.compile(r"[^0-9a-f]")

# Ordered canonical catalog of exact bottleneck identifier tags.
BOTTLENECK_TAG_CATALOG: dict[str, dict[str, Any]] = {
    "UPLINK_SATURATION_CRITICAL": {
        "tag": "UPLINK_SATURATION_CRITICAL",
        "scope": "link",
        "severity": "critical",
        "weight": 45,
        "title": "Critical Uplink Saturation (>= 90%)",
        "threshold": "utilization_pct >= 90%",
        "description": "Interface bandwidth utilization is at or above 90%, causing micro-burst tail drops and queue buildup.",
        "remediation": "Upgrade SFP/QSFP optic capacity, add LACP port-channel member links, or offload traffic via ECMP/VLAN pruning.",
    },
    "UPLINK_SATURATION_HIGH": {
        "tag": "UPLINK_SATURATION_HIGH",
        "scope": "link",
        "severity": "high",
        "weight": 30,
        "title": "High Uplink Utilization (75-89%)",
        "threshold": "75% <= utilization_pct < 90%",
        "description": "Sustained link utilization exceeds 75%, leaving narrow headroom for campus peak hours or failover traffic.",
        "remediation": "Plan LAG/EtherChannel expansion or rebalance distribution VLANs before reaching 90% congestion.",
    },
    "LOW_LINK_SPEED_DOWNGRADE": {
        "tag": "LOW_LINK_SPEED_DOWNGRADE",
        "scope": "link",
        "severity": "high",
        "weight": 35,
        "title": "Link Speed Auto-Negotiation Downgrade",
        "threshold": "speed <= 100 Mbps on uplink/trunk OR <= 1 Gbps on core/distribution trunk when 10G+ exists",
        "description": "Inter-switch or uplink port negotiated far below expected fabric speed (e.g. 100M Cat5/pair fault or 1G SFP instead of 10G/25G).",
        "remediation": "Inspect physical cable, SFP transceiver seating, and forced speed/duplex settings on both ends of the link.",
    },
    "PACKET_ERROR_STORM": {
        "tag": "PACKET_ERROR_STORM",
        "scope": "link",
        "severity": "critical",
        "weight": 38,
        "title": "Physical Layer CRC / Packet Error Storm",
        "threshold": "error_delta >= 50 per poll OR errors >= 500",
        "description": "High rate of FCS/CRC/input/output errors causing TCP retransmissions and effective throughput collapse.",
        "remediation": "Clean fiber patch cords, check optical DOM Rx/Tx power levels, or replace degraded SFP+/copper transceiver.",
    },
    "DUPLEX_OR_PHYSICAL_LAYER_ERRORS": {
        "tag": "DUPLEX_OR_PHYSICAL_LAYER_ERRORS",
        "scope": "link",
        "severity": "high",
        "weight": 28,
        "title": "Duplex Mismatch or Emerging L1 Errors",
        "threshold": "speed <= 1 Gbps with active errors (error_delta > 0 or errors >= 100)",
        "description": "Non-trivial packet errors on a 10M/100M/1G link strongly indicate half/full duplex mismatch or marginal cabling.",
        "remediation": "Verify auto-negotiation on switch and peer, inspect collision/late-collision counters, and swap patch cable.",
    },
    "PORT_FLAP_INSTABILITY": {
        "tag": "PORT_FLAP_INSTABILITY",
        "scope": "link",
        "severity": "high",
        "weight": 28,
        "title": "Repeated Port Link-State Flapping",
        "threshold": ">= 3 up/down transitions within lookback window",
        "description": "Repeated physical link flaps trigger STP TCN/MAC table flushes across downstream switches.",
        "remediation": "Check transceiver health/loose LC connector, STP BPDU guard logs, and PoE budget on the switchport.",
    },
    "SINGLE_UPLINK_SPOF": {
        "tag": "SINGLE_UPLINK_SPOF",
        "scope": "link",
        "severity": "critical",
        "weight": 32,
        "title": "Single Point of Failure (Non-Redundant Bridge)",
        "threshold": "Graph bridge edge isolating >= 1 downstream switch on failure",
        "description": "No alternate L2/L3 path exists around this link or node; failure cuts off downstream campus switches.",
        "remediation": "Deploy redundant dual-homed uplinks to separate distribution switches with LACP + RSTP/MLAG.",
    },
    "FAN_IN_AGGREGATION_CHOKE": {
        "tag": "FAN_IN_AGGREGATION_CHOKE",
        "scope": "link",
        "severity": "high",
        "weight": 32,
        "title": "Oversubscribed Fan-In Aggregation Link",
        "threshold": "downstream_impacted >= 5 switches AND utilization_pct >= 60%",
        "description": "Distribution/core aggregation link concentrates traffic from many downstream switches and is under heavy load.",
        "remediation": "Split downstream access stacks across an additional distribution pair or upgrade uplink to 25G/40G/100G.",
    },
    "CPU_CONTROL_PLANE_SATURATION": {
        "tag": "CPU_CONTROL_PLANE_SATURATION",
        "scope": "switch",
        "severity": "critical",
        "weight": 35,
        "title": "Switch Control-Plane CPU Saturation",
        "threshold": "cpu_utilization_pct >= 80% (critical >= 90%)",
        "description": "Elevated CPU delays ARP, LACP, OSPF/BGP hellos, and SNMP responses, risking protocol adjacency drops.",
        "remediation": "Audit CoPP punt traffic, broadcast/multicast storms, SNMP bulk-walk frequency, or STP topology churn.",
    },
    "MEMORY_TCAM_EXHAUSTION_RISK": {
        "tag": "MEMORY_TCAM_EXHAUSTION_RISK",
        "scope": "switch",
        "severity": "critical",
        "weight": 35,
        "title": "Switch Memory / Table Exhaustion Risk",
        "threshold": "memory_utilization_pct >= 85% (critical >= 92%)",
        "description": "High memory pressure threatens routing/ARP/MAC table allocation and process stability.",
        "remediation": "Inspect memory-heavy processes, leak advisories on current OS release, and reduce unnecessary ACL/route entries.",
    },
    "THERMAL_THROTTLING_RISK": {
        "tag": "THERMAL_THROTTLING_RISK",
        "scope": "switch",
        "severity": "high",
        "weight": 25,
        "title": "Chassis Over-Temperature / Thermal Stress",
        "threshold": "temperature_celsius >= 70C",
        "description": "Elevated switch ASIC/exhaust temperature increases risk of thermal shutdown or transceiver failure.",
        "remediation": "Check wiring-closet airflow, clogged dust filters, blocked fan trays, and rack HVAC.",
    },
    "PSU_OR_FAN_REDUNDANCY_LOSS": {
        "tag": "PSU_OR_FAN_REDUNDANCY_LOSS",
        "scope": "switch",
        "severity": "high",
        "weight": 22,
        "title": "PSU or Cooling Fan Redundancy Loss",
        "threshold": "fan_status or power_supply_status in (warning, failed)",
        "description": "Hardware power or cooling fault leaves the switch without N+1 redundancy (and risks PoE brownouts).",
        "remediation": "Replace failed fan module/PSU and verify dual-feed power circuits at the IDF/MDF rack.",
    },
    "SWITCH_CIRCUIT_BREAKER_UNSTABLE": {
        "tag": "SWITCH_CIRCUIT_BREAKER_UNSTABLE",
        "scope": "switch",
        "severity": "critical",
        "weight": 35,
        "title": "Switch Degraded or Circuit-Breaker Tripped",
        "threshold": "flagged_unstable == True OR health_color == 'red' OR status == degraded/offline",
        "description": "Switch has tripped deployment stability checks, is marked health red, or is unreachable/degraded.",
        "remediation": "Triage console/syslog events, verify uplink reachability, and inspect active critical alerts before changes.",
    },
    "STP_OR_TOPOLOGY_CHURN": {
        "tag": "STP_OR_TOPOLOGY_CHURN",
        "scope": "switch",
        "severity": "high",
        "weight": 26,
        "title": "Campus STP / Topology Flap Churn",
        "threshold": ">= 6 total port transitions across switch in lookback window",
        "description": "Frequent port transitions on one chassis flood spanning-tree TCNs and destabilize downstream switches.",
        "remediation": "Enable PortFast/edge-port and BPDU Guard on access ports and stabilize flapping edge devices.",
    },
    "WIRELESS_UPLINK_AP_CONGESTION": {
        "tag": "WIRELESS_UPLINK_AP_CONGESTION",
        "scope": "switch",
        "severity": "high",
        "weight": 26,
        "title": "Switch-to-AP Backhaul Congestion",
        "threshold": ">= 3 APs attached AND (clients >= 50 or radio util >= 75%) on <= 1G or >= 60% utilized switch",
        "description": "Dense Wi-Fi 6/6E/7 access points are saturating a 1G switchport or pushing high aggregate switch uplink load.",
        "remediation": "Move high-density Wi-Fi 6E/7 APs to mGig (2.5G/5G) PoE++ ports or balance AP density across IDF switches.",
    },
    "STALE_TELEMETRY_BLIND_SPOT": {
        "tag": "STALE_TELEMETRY_BLIND_SPOT",
        "scope": "switch",
        "severity": "medium",
        "weight": 15,
        "title": "Critical / SPOF Switch Telemetry Blind Spot",
        "threshold": "SPOF or carries downstream switches with missing/stale (>15m) telemetry",
        "description": "Transit or single-point-of-failure switch lacks fresh SNMP/gNMI metrics, hiding real-time congestion.",
        "remediation": "Verify SNMPv3/gNMI credentials, reachability, and CoPP ACLs so telemetry resumes on this transit switch.",
    },
}

_LAYER_ORDER = ("core", "distribution", "access", "other")


def _normalize_mac(raw: str | None) -> str | None:
    if not raw:
        return None
    cleaned = _MAC_STRIP_RE.sub("", raw.lower())
    return cleaned if len(cleaned) == 12 else None


def _normalize_port_key(port: str | None) -> str:
    """Short canonical port comparison key so `Gi1/0/24` matches `GigabitEthernet1/0/24`."""
    if not port:
        return ""
    p = port.strip().lower()
    replacements = (
        ("hundredgige", "hu"),
        ("fortygiabitethernet", "fo"),
        ("fortygige", "fo"),
        ("twentyfivegige", "twe"),
        ("tengigabitethernet", "te"),
        ("tengige", "te"),
        ("gigabitethernet", "gi"),
        ("fastethernet", "fa"),
        ("port-channel", "po"),
        ("ethernet", "eth"),
    )
    for full, short in replacements:
        if p.startswith(full):
            p = short + p[len(full):]
            break
    return p


def _classify_layer(device: Device) -> str:
    role = (device.device_role or "").strip().lower()
    if any(k in role for k in ("core", "spine", "wan", "border")):
        return "core"
    if any(k in role for k in ("dist", "agg", "leaf-agg")):
        return "distribution"
    if any(k in role for k in ("access", "edge", "idf", "closet")):
        return "access"
    if device.is_uplink:
        return "core"
    return "other"


def _severity_for_score(score: int, tags: list[str]) -> str:
    has_critical_tag = any(
        BOTTLENECK_TAG_CATALOG.get(t, {}).get("severity") == "critical" for t in tags
    )
    if score >= 70 or (has_critical_tag and score >= 45):
        return "critical"
    if score >= 40 or has_critical_tag:
        return "high"
    if score >= 15 or tags:
        return "medium"
    return "healthy"


def _analyze_campus_graph(
    devices: list[Device],
    neighbors: list[DiscoveredNeighbor],
) -> dict[str, Any]:
    """Iterative O(V + E) Tarjan articulation-point & downstream-impact solver.

    Safe on arbitrarily deep 300+ switch chains because it uses an explicit
    stack instead of Python recursion. Returns:
      - `spof_nodes`: set[UUID] of articulation points
      - `bridge_edges`: set[frozenset[UUID]] of single-path bridge links
      - `downstream_by_node`: dict[UUID, int] switches losing root connectivity if node fails
      - `downstream_by_edge`: dict[frozenset[UUID], int] switches isolated if bridge fails
      - `peer_degree`: dict[UUID, int] unique neighbor switch count
      - `port_peers`: dict[(UUID, normalized_port), dict] LLDP/CDP peer info per local port
    """
    device_map = {d.id: d for d in devices}
    adj: dict[uuid.UUID, set[uuid.UUID]] = {d.id: set() for d in devices}
    port_peers: dict[tuple[uuid.UUID, str], dict[str, Any]] = {}
    degree_hint: dict[uuid.UUID, int] = defaultdict(int)

    for n in neighbors:
        if n.device_id not in device_map:
            continue
        if n.local_port:
            norm_local = _normalize_port_key(n.local_port)
            port_peers[(n.device_id, norm_local)] = {
                "neighbor_device_id": str(n.neighbor_device_id) if n.neighbor_device_id else None,
                "neighbor_name": n.neighbor_name,
                "neighbor_port": n.neighbor_port,
                "protocol": n.protocol,
                "port_mode": n.port_mode,
                "vlan": n.vlan,
                "local_port": n.local_port,
            }
        if n.neighbor_device_id and n.neighbor_device_id in device_map and n.neighbor_device_id != n.device_id:
            adj[n.device_id].add(n.neighbor_device_id)
            adj[n.neighbor_device_id].add(n.device_id)
            degree_hint[n.device_id] += 1
            degree_hint[n.neighbor_device_id] += 1

    # Choose component traversal roots starting from core/uplink switches so
    # "downstream" direction points from core -> distribution -> access.
    layer_priority = {"core": 0, "distribution": 1, "other": 2, "access": 3}
    ordered_nodes = sorted(
        device_map.keys(),
        key=lambda did: (
            layer_priority.get(_classify_layer(device_map[did]), 2),
            -len(adj[did]),
            device_map[did].hostname or "",
        ),
    )

    tin: dict[uuid.UUID, int] = {}
    low: dict[uuid.UUID, int] = {}
    parent: dict[uuid.UUID, uuid.UUID | None] = {}
    subtree_size: dict[uuid.UUID, int] = {did: 1 for did in device_map}
    spof_nodes: set[uuid.UUID] = set()
    bridge_edges: set[frozenset[uuid.UUID]] = set()
    downstream_by_node: dict[uuid.UUID, int] = defaultdict(int)
    downstream_by_edge: dict[frozenset[uuid.UUID], int] = {}
    timer = 0

    for root in ordered_nodes:
        if root in tin:
            continue
        root_children = 0
        # Stack items: (node, parent_node, iterator_over_neighbors, entered)
        stack: list[tuple[uuid.UUID, uuid.UUID | None, list[uuid.UUID], int]] = [
            (root, None, sorted(adj[root], key=str), 0)
        ]
        parent[root] = None
        tin[root] = low[root] = timer
        timer += 1
        root_cut_subtrees: list[int] = []

        while stack:
            u, p, nbrs, idx = stack[-1]
            if idx < len(nbrs):
                v = nbrs[idx]
                stack[-1] = (u, p, nbrs, idx + 1)
                if v == p:
                    continue
                if v in tin:
                    if tin[v] < low[u]:
                        low[u] = tin[v]
                else:
                    parent[v] = u
                    if u == root:
                        root_children += 1
                    tin[v] = low[v] = timer
                    timer += 1
                    stack.append((v, u, sorted(adj[v], key=str), 0))
            else:
                stack.pop()
                if p is not None:
                    subtree_size[p] += subtree_size[u]
                    if low[u] < low[p]:
                        low[p] = low[u]
                    if low[u] >= tin[p]:
                        if p != root:
                            spof_nodes.add(p)
                            downstream_by_node[p] += subtree_size[u]
                        else:
                            root_cut_subtrees.append(subtree_size[u])
                    if low[u] > tin[p]:
                        edge_key = frozenset((p, u))
                        bridge_edges.add(edge_key)
                        downstream_by_edge[edge_key] = subtree_size[u]

        if root_children > 1:
            spof_nodes.add(root)
            # Losing root disconnects all branches except the largest surviving branch
            # (for impact ranking we count smaller isolated branches, min 1).
            if root_cut_subtrees:
                downstream_by_node[root] = sum(root_cut_subtrees) - max(root_cut_subtrees)

    return {
        "spof_nodes": spof_nodes,
        "bridge_edges": bridge_edges,
        "downstream_by_node": dict(downstream_by_node),
        "downstream_by_edge": downstream_by_edge,
        "peer_degree": {did: len(adj[did]) for did in device_map},
        "port_peers": port_peers,
    }


def _evaluate_interface(
    device: Device,
    iface: dict[str, Any],
    device_layer: str,
    device_has_high_speed_port: bool,
    peer_info: dict[str, Any] | None,
    flap_count: int,
    is_bridge_edge: bool,
    bridge_downstream: int,
    ap_stats: dict[str, int | float] | None,
    device_downstream: int,
) -> dict[str, Any]:
    """Classify exact bottleneck identifier tags and score for a single switchport."""
    tags: list[str] = []
    util = iface.get("utilization_pct")
    speed_bps = iface.get("speed_bps")
    errors = iface.get("errors") or 0
    error_delta = iface.get("error_delta") or 0
    if_descr = iface.get("if_descr") or str(iface.get("if_index") or "unknown")
    port_mode = (peer_info or {}).get("port_mode")
    is_inter_switch = bool(peer_info and peer_info.get("neighbor_device_id"))
    looks_uplink = (
        is_inter_switch
        or port_mode == "trunk"
        or bool(device.is_uplink)
        or any(tok in if_descr.lower() for tok in ("port-channel", "po", "te", "twe", "fo", "hu", "uplink"))
    )

    if util is not None:
        if util >= 90.0:
            tags.append("UPLINK_SATURATION_CRITICAL")
        elif util >= 75.0:
            tags.append("UPLINK_SATURATION_HIGH")

    if speed_bps is not None and speed_bps > 0:
        if speed_bps <= 100_000_000 and looks_uplink:
            tags.append("LOW_LINK_SPEED_DOWNGRADE")
        elif (
            speed_bps <= 1_000_000_000
            and is_inter_switch
            and (device_layer in ("core", "distribution") or device_has_high_speed_port)
        ):
            tags.append("LOW_LINK_SPEED_DOWNGRADE")

    if error_delta >= 50 or errors >= 500:
        tags.append("PACKET_ERROR_STORM")
    elif speed_bps is not None and speed_bps <= 1_000_000_000 and (error_delta > 0 or errors >= 100):
        tags.append("DUPLEX_OR_PHYSICAL_LAYER_ERRORS")

    if flap_count >= 3:
        tags.append("PORT_FLAP_INSTABILITY")

    if is_bridge_edge and bridge_downstream >= 1:
        tags.append("SINGLE_UPLINK_SPOF")

    effective_downstream = max(bridge_downstream, device_downstream if is_inter_switch else 0)
    if (
        (device_layer in ("core", "distribution") or looks_uplink)
        and effective_downstream >= 5
        and util is not None
        and util >= 60.0
    ):
        tags.append("FAN_IN_AGGREGATION_CHOKE")

    if ap_stats and ap_stats["ap_count"] >= 1:
        if (
            (ap_stats["clients"] >= 25 or ap_stats["max_radio_util"] >= 75.0)
            and ((speed_bps is not None and speed_bps <= 1_000_000_000) or (util is not None and util >= 60.0))
        ):
            tags.append("WIRELESS_UPLINK_AP_CONGESTION")

    # Deduplicate preserving order
    unique_tags = list(dict.fromkeys(tags))
    raw_score = sum(BOTTLENECK_TAG_CATALOG[t]["weight"] for t in unique_tags)
    if bridge_downstream >= 10:
        raw_score += 12
    elif bridge_downstream >= 3:
        raw_score += 6
    link_score = min(100, raw_score)
    severity = _severity_for_score(link_score, unique_tags)

    return {
        "device_id": str(device.id),
        "hostname": device.hostname,
        "site": device.site,
        "device_role": device.device_role,
        "layer": device_layer,
        "if_index": str(iface.get("if_index") or ""),
        "if_descr": if_descr,
        "speed_bps": speed_bps,
        "utilization_pct": round(util, 2) if util is not None else None,
        "errors": errors,
        "error_delta": error_delta,
        "flap_count_24h": flap_count,
        "is_inter_switch": is_inter_switch,
        "is_bridge_spof": is_bridge_edge,
        "downstream_impacted": bridge_downstream,
        "peer_device_id": (peer_info or {}).get("neighbor_device_id"),
        "peer_hostname": (peer_info or {}).get("neighbor_name"),
        "peer_port": (peer_info or {}).get("neighbor_port"),
        "port_mode": port_mode,
        "choke_score": link_score,
        "severity": severity,
        "bottleneck_tags": unique_tags,
    }


def _evaluate_switch(
    device: Device,
    device_metric: dict[str, Any] | None,
    iface_rows: list[dict[str, Any]],
    graph: dict[str, Any],
    flaps_by_port: dict[tuple[str, str], int],
    total_device_flaps: int,
    active_alerts: list[Alert],
    ap_summary: dict[str, Any],
    now: _dt.datetime,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Compute exact bottleneck tags, score, and constrained link list for one switch."""
    layer = _classify_layer(device)
    spof_nodes: set[uuid.UUID] = graph["spof_nodes"]
    bridge_edges: set[frozenset[uuid.UUID]] = graph["bridge_edges"]
    downstream_by_node: dict[uuid.UUID, int] = graph["downstream_by_node"]
    downstream_by_edge: dict[frozenset[uuid.UUID], int] = graph["downstream_by_edge"]
    port_peers: dict[tuple[uuid.UUID, str], dict[str, Any]] = graph["port_peers"]
    device_downstream = downstream_by_node.get(device.id, 0)
    is_spof = device.id in spof_nodes

    device_has_high_speed_port = any(
        (row.get("speed_bps") or 0) >= 10_000_000_000 for row in iface_rows
    )

    # Map port flaps both by if_index and normalized if_descr for robust matching
    def _port_flap_count(row: dict[str, Any]) -> int:
        idx = str(row.get("if_index") or "")
        descr = _normalize_port_key(row.get("if_descr"))
        return max(
            flaps_by_port.get(("idx", idx), 0) if idx else 0,
            flaps_by_port.get(("descr", descr), 0) if descr else 0,
        )

    evaluated_links: list[dict[str, Any]] = []
    for row in iface_rows:
        norm_descr = _normalize_port_key(row.get("if_descr"))
        peer_info = port_peers.get((device.id, norm_descr))
        peer_uuid = None
        is_bridge = False
        bridge_downstream = 0
        if peer_info and peer_info.get("neighbor_device_id"):
            try:
                peer_uuid = uuid.UUID(peer_info["neighbor_device_id"])
                edge_key = frozenset((device.id, peer_uuid))
                if edge_key in bridge_edges:
                    is_bridge = True
                    bridge_downstream = downstream_by_edge.get(edge_key, 0)
            except ValueError:
                pass

        ap_on_port = ap_summary["by_port"].get(norm_descr)
        link_eval = _evaluate_interface(
            device=device,
            iface=row,
            device_layer=layer,
            device_has_high_speed_port=device_has_high_speed_port,
            peer_info=peer_info,
            flap_count=_port_flap_count(row),
            is_bridge_edge=is_bridge,
            bridge_downstream=bridge_downstream,
            ap_stats=ap_on_port,
            device_downstream=device_downstream,
        )
        evaluated_links.append(link_eval)

    # Switch/control-plane level bottleneck tags
    node_tags: list[str] = []
    cpu = (device_metric or {}).get("cpu_utilization_pct")
    mem = (device_metric or {}).get("memory_utilization_pct")
    temp = (device_metric or {}).get("temperature_celsius")
    fan_status = ((device_metric or {}).get("fan_status") or "").lower()
    psu_status = ((device_metric or {}).get("power_supply_status") or "").lower()
    health_color = ((device_metric or {}).get("health_color") or "").lower()

    if cpu is not None and cpu >= 80.0:
        node_tags.append("CPU_CONTROL_PLANE_SATURATION")
    if mem is not None and mem >= 85.0:
        node_tags.append("MEMORY_TCAM_EXHAUSTION_RISK")
    if temp is not None and temp >= 70.0:
        node_tags.append("THERMAL_THROTTLING_RISK")
    if fan_status in ("warning", "failed", "critical") or psu_status in ("warning", "failed", "critical"):
        node_tags.append("PSU_OR_FAN_REDUNDANCY_LOSS")
    if (
        device.flagged_unstable
        or health_color == "red"
        or device.status in (DeviceStatus.DEGRADED, DeviceStatus.OFFLINE)
    ):
        node_tags.append("SWITCH_CIRCUIT_BREAKER_UNSTABLE")
    if total_device_flaps >= 6:
        node_tags.append("STP_OR_TOPOLOGY_CHURN")

    # Aggregate AP congestion at switch level (if >=3 APs under pressure across ports)
    if ap_summary["total_aps"] >= 3 and (
        ap_summary["total_clients"] >= 50 or ap_summary["max_radio_util"] >= 75.0
    ):
        max_util = max((lnk["utilization_pct"] or 0.0 for lnk in evaluated_links), default=0.0)
        has_1g_or_less = any(
            (lnk["speed_bps"] or 0) > 0 and (lnk["speed_bps"] or 0) <= 1_000_000_000
            for lnk in evaluated_links
        )
        if max_util >= 60.0 or has_1g_or_less:
            node_tags.append("WIRELESS_UPLINK_AP_CONGESTION")

    # Telemetry blind spot on transit/SPOF switches
    polled_at = (device_metric or {}).get("polled_at") or device.last_snmp_poll_at
    if polled_at is not None and polled_at.tzinfo is None:
        polled_at = polled_at.replace(tzinfo=_dt.timezone.utc)
    is_stale = polled_at is None or (now - polled_at).total_seconds() > (_STALE_POLL_MINUTES * 60)
    if is_stale and (is_spof or device_downstream >= 1 or layer in ("core", "distribution")):
        node_tags.append("STALE_TELEMETRY_BLIND_SPOT")

    if is_spof and device_downstream >= 1 and "SINGLE_UPLINK_SPOF" not in node_tags:
        node_tags.append("SINGLE_UPLINK_SPOF")

    # Combine node tags + top link tags for unified switch-level triage
    constrained_links = [lnk for lnk in evaluated_links if lnk["bottleneck_tags"]]
    constrained_links.sort(
        key=lambda lnk: (-lnk["choke_score"], -(lnk["utilization_pct"] or 0.0), lnk["if_descr"])
    )

    all_tags = list(node_tags)
    for lnk in constrained_links:
        for t in lnk["bottleneck_tags"]:
            if t not in all_tags:
                all_tags.append(t)

    # Composite switch score: blend switch-local weights + worst link + blast radius
    node_weight = sum(BOTTLENECK_TAG_CATALOG[t]["weight"] for t in dict.fromkeys(node_tags))
    if cpu is not None and cpu >= 90.0:
        node_weight += 10
    if mem is not None and mem >= 92.0:
        node_weight += 10
    worst_link_score = constrained_links[0]["choke_score"] if constrained_links else 0
    extra_links_penalty = min(15, max(0, len(constrained_links) - 1) * 4)
    blast_bonus = 12 if device_downstream >= 15 else (6 if device_downstream >= 4 else 0)
    switch_score = min(
        100,
        max(worst_link_score, node_weight)
        + min(worst_link_score, node_weight) // 2
        + extra_links_penalty
        + (blast_bonus if all_tags else 0),
    )
    severity = _severity_for_score(switch_score, all_tags)

    max_util = max((lnk["utilization_pct"] or 0.0 for lnk in evaluated_links), default=0.0)
    total_errors = sum((lnk["errors"] or 0) for lnk in evaluated_links)
    remediations = [
        BOTTLENECK_TAG_CATALOG[t]["remediation"]
        for t in all_tags[:4]
        if t in BOTTLENECK_TAG_CATALOG
    ]

    switch_entry = {
        "device_id": str(device.id),
        "hostname": device.hostname,
        "ip_address": device.ip_address,
        "vendor": device.vendor.value if device.vendor else None,
        "model": device.model,
        "site": device.site or "Unassigned",
        "block": device.block,
        "rack": device.rack,
        "device_role": device.device_role,
        "layer": layer,
        "status": device.status.value if device.status else "unknown",
        "is_uplink": bool(device.is_uplink),
        "is_spof": is_spof,
        "downstream_impacted": device_downstream,
        "peer_switch_count": graph["peer_degree"].get(device.id, 0),
        "choke_score": switch_score,
        "severity": severity,
        "bottleneck_tags": all_tags,
        "node_tags": list(dict.fromkeys(node_tags)),
        "affected_ports_count": len(constrained_links),
        "total_ports_monitored": len(evaluated_links),
        "max_utilization_pct": round(max_util, 2),
        "total_interface_errors": total_errors,
        "flap_count_24h": total_device_flaps,
        "cpu_utilization_pct": round(cpu, 2) if cpu is not None else None,
        "memory_utilization_pct": round(mem, 2) if mem is not None else None,
        "temperature_celsius": round(temp, 1) if temp is not None else None,
        "attached_aps": ap_summary["total_aps"],
        "ap_clients": ap_summary["total_clients"],
        "active_alerts": len(active_alerts),
        "top_constrained_ports": constrained_links[:5],
        "recommended_actions": remediations,
    }
    return switch_entry, constrained_links


def _empty_snapshot(lookback_hours: int, elapsed_ms: float) -> dict[str, Any]:
    return {
        "generated_at": _dt.datetime.now(_dt.timezone.utc).isoformat(),
        "analysis_ms": round(elapsed_ms, 2),
        "lookback_hours": lookback_hours,
        "cached": False,
        "summary": {
            "total_switches": 0,
            "total_links_evaluated": 0,
            "constrained_switches": 0,
            "constrained_links": 0,
            "critical_switches": 0,
            "high_switches": 0,
            "medium_switches": 0,
            "healthy_switches": 0,
            "spof_switches": 0,
            "tag_counts": {},
            "layer_breakdown": {k: {"switches": 0, "constrained": 0, "critical": 0} for k in _LAYER_ORDER},
            "site_hotspots": [],
        },
        "switches": [],
        "choke_links": [],
        "tag_catalog": list(BOTTLENECK_TAG_CATALOG.values()),
    }


def _compute_campus_snapshot(
    db: Session,
    *,
    tenant_id: uuid.UUID | None = None,
    lookback_hours: int = _DEFAULT_LOOKBACK_HOURS,
) -> dict[str, Any]:
    """Execute the O(1)-round-trip campus sweep and assemble the full snapshot."""
    t0 = time.perf_counter()
    now = _dt.datetime.now(_dt.timezone.utc)
    cutoff = now - _dt.timedelta(hours=max(1, lookback_hours))

    dev_q = db.query(Device).filter(Device.lifecycle_state != DeviceLifecycleState.DECOMMISSIONED)
    if tenant_id is not None:
        dev_q = dev_q.filter(Device.tenant_id == tenant_id)
    devices: list[Device] = dev_q.all()
    if not devices:
        return _empty_snapshot(lookback_hours, (time.perf_counter() - t0) * 1000.0)

    device_ids = [d.id for d in devices]
    device_id_set = set(device_ids)

    # Fetch TSDB fleet device + interface telemetry in parallel while Postgres
    # aggregates LLDP neighbors, 24h flap counts, alerts, and Wi-Fi AP density.
    with ThreadPoolExecutor(max_workers=2) as pool:
        fut_dev_metrics = pool.submit(vm_client.fleet_latest_metrics)
        fut_if_metrics = pool.submit(vm_client.fleet_latest_interface_metrics)

        neighbors: list[DiscoveredNeighbor] = (
            db.query(DiscoveredNeighbor)
            .filter(DiscoveredNeighbor.device_id.in_(device_ids))
            .all()
        )

        flap_rows = (
            db.query(
                InterfaceStatus.device_id,
                InterfaceStatus.if_index,
                InterfaceStatus.if_descr,
                func.count(InterfaceStatus.id),
            )
            .filter(
                InterfaceStatus.device_id.in_(device_ids),
                InterfaceStatus.is_transition.is_(True),
                InterfaceStatus.changed_at >= cutoff,
            )
            .group_by(
                InterfaceStatus.device_id,
                InterfaceStatus.if_index,
                InterfaceStatus.if_descr,
            )
            .all()
        )

        alert_rows: list[Alert] = (
            db.query(Alert)
            .filter(
                Alert.device_id.in_(device_ids),
                Alert.resolved.is_(False),
            )
            .all()
        )

        ap_rows: list[WirelessAP] = db.query(WirelessAP).all()

        fleet_dev_metrics = fut_dev_metrics.result()
        fleet_if_metrics = fut_if_metrics.result()

    # Build flap lookup maps
    flaps_by_device_port: dict[uuid.UUID, dict[tuple[str, str], int]] = defaultdict(dict)
    total_flaps_by_device: dict[uuid.UUID, int] = defaultdict(int)
    for dev_id, if_idx, if_descr, cnt in flap_rows:
        c = int(cnt or 0)
        total_flaps_by_device[dev_id] += c
        if if_idx:
            flaps_by_device_port[dev_id][("idx", str(if_idx))] = (
                flaps_by_device_port[dev_id].get(("idx", str(if_idx)), 0) + c
            )
        if if_descr:
            norm = _normalize_port_key(if_descr)
            flaps_by_device_port[dev_id][("descr", norm)] = (
                flaps_by_device_port[dev_id].get(("descr", norm), 0) + c
            )

    alerts_by_device: dict[uuid.UUID, list[Alert]] = defaultdict(list)
    for al in alert_rows:
        if al.device_id:
            alerts_by_device[al.device_id].append(al)

    # Correlate WirelessAPs onto switchports via LLDP chassis MAC in O(N_aps + N_neighbors)
    ap_by_mac: dict[str, WirelessAP] = {}
    for ap in ap_rows:
        mac = _normalize_mac(ap.mac_address)
        if mac:
            ap_by_mac[mac] = ap

    ap_summary_by_device: dict[uuid.UUID, dict[str, Any]] = defaultdict(
        lambda: {"total_aps": 0, "total_clients": 0, "max_radio_util": 0.0, "by_port": {}}
    )
    seen_ap_pairs: set[tuple[uuid.UUID, str]] = set()
    for n in neighbors:
        if n.device_id not in device_id_set:
            continue
        mac = _normalize_mac(n.neighbor_chassis_id)
        if not mac or mac not in ap_by_mac:
            continue
        pair_key = (n.device_id, mac)
        if pair_key in seen_ap_pairs:
            continue
        seen_ap_pairs.add(pair_key)
        ap = ap_by_mac[mac]
        clients = int(ap.client_count or 0)
        max_util = float(
            max(
                ap.channel_util_2g or 0,
                ap.channel_util_5g or 0,
                ap.channel_util_6g or 0,
            )
        )
        entry = ap_summary_by_device[n.device_id]
        entry["total_aps"] += 1
        entry["total_clients"] += clients
        entry["max_radio_util"] = max(entry["max_radio_util"], max_util)
        norm_port = _normalize_port_key(n.local_port)
        if norm_port:
            p_entry = entry["by_port"].setdefault(
                norm_port, {"ap_count": 0, "clients": 0, "max_radio_util": 0.0}
            )
            p_entry["ap_count"] += 1
            p_entry["clients"] += clients
            p_entry["max_radio_util"] = max(p_entry["max_radio_util"], max_util)

    graph = _analyze_campus_graph(devices, neighbors)

    switches_out: list[dict[str, Any]] = []
    all_constrained_links: list[dict[str, Any]] = []
    total_links_evaluated = 0
    tag_counter: Counter[str] = Counter()
    severity_counts: Counter[str] = Counter()
    layer_stats: dict[str, dict[str, int]] = {
        k: {"switches": 0, "constrained": 0, "critical": 0} for k in _LAYER_ORDER
    }
    site_stats: dict[str, dict[str, Any]] = {}

    for dev in devices:
        dev_ifaces = fleet_if_metrics.get(dev.id, [])
        total_links_evaluated += len(dev_ifaces)
        sw_entry, sw_links = _evaluate_switch(
            device=dev,
            device_metric=fleet_dev_metrics.get(dev.id),
            iface_rows=dev_ifaces,
            graph=graph,
            flaps_by_port=flaps_by_device_port.get(dev.id, {}),
            total_device_flaps=total_flaps_by_device.get(dev.id, 0),
            active_alerts=alerts_by_device.get(dev.id, []),
            ap_summary=ap_summary_by_device.get(
                dev.id, {"total_aps": 0, "total_clients": 0, "max_radio_util": 0.0, "by_port": {}}
            ),
            now=now,
        )
        switches_out.append(sw_entry)
        all_constrained_links.extend(sw_links)

        sev = sw_entry["severity"]
        severity_counts[sev] += 1
        for tag in sw_entry["bottleneck_tags"]:
            tag_counter[tag] += 1

        layer_bucket = layer_stats[sw_entry["layer"]]
        layer_bucket["switches"] += 1
        if sw_entry["bottleneck_tags"]:
            layer_bucket["constrained"] += 1
        if sev == "critical":
            layer_bucket["critical"] += 1

        site_name = sw_entry["site"]
        s_bucket = site_stats.setdefault(
            site_name,
            {
                "site": site_name,
                "total_switches": 0,
                "constrained_switches": 0,
                "critical_switches": 0,
                "max_choke_score": 0,
                "top_tags": Counter(),
            },
        )
        s_bucket["total_switches"] += 1
        if sw_entry["bottleneck_tags"]:
            s_bucket["constrained_switches"] += 1
        if sev == "critical":
            s_bucket["critical_switches"] += 1
        s_bucket["max_choke_score"] = max(s_bucket["max_choke_score"], sw_entry["choke_score"])
        for tag in sw_entry["bottleneck_tags"]:
            s_bucket["top_tags"][tag] += 1

    switches_out.sort(
        key=lambda s: (-s["choke_score"], -s["downstream_impacted"], -s["max_utilization_pct"], s["hostname"] or "")
    )
    all_constrained_links.sort(
        key=lambda lnk: (
            -lnk["choke_score"],
            -(lnk["utilization_pct"] or 0.0),
            lnk["hostname"] or "",
            lnk["if_descr"],
        )
    )

    site_hotspots = [
        {
            "site": v["site"],
            "total_switches": v["total_switches"],
            "constrained_switches": v["constrained_switches"],
            "critical_switches": v["critical_switches"],
            "max_choke_score": v["max_choke_score"],
            "top_tags": [tag for tag, _ in v["top_tags"].most_common(4)],
        }
        for v in site_stats.values()
        if v["constrained_switches"] > 0
    ]
    site_hotspots.sort(key=lambda s: (-s["max_choke_score"], -s["critical_switches"], -s["constrained_switches"]))

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    constrained_switches = sum(1 for s in switches_out if s["bottleneck_tags"])

    return {
        "generated_at": now.isoformat(),
        "analysis_ms": round(elapsed_ms, 2),
        "lookback_hours": lookback_hours,
        "cached": False,
        "summary": {
            "total_switches": len(switches_out),
            "total_links_evaluated": total_links_evaluated,
            "constrained_switches": constrained_switches,
            "constrained_links": len(all_constrained_links),
            "critical_switches": severity_counts["critical"],
            "high_switches": severity_counts["high"],
            "medium_switches": severity_counts["medium"],
            "healthy_switches": severity_counts["healthy"],
            "spof_switches": sum(1 for s in switches_out if s["is_spof"]),
            "tag_counts": dict(tag_counter.most_common()),
            "layer_breakdown": layer_stats,
            "site_hotspots": site_hotspots[:20],
        },
        "switches": switches_out,
        "choke_links": all_constrained_links,
        "tag_catalog": list(BOTTLENECK_TAG_CATALOG.values()),
    }


def _filter_snapshot(
    snapshot: dict[str, Any],
    *,
    site: str | None = None,
    device_role: str | None = None,
    tag: str | None = None,
    severity: str | None = None,
    min_score: int = 0,
    only_constrained: bool = False,
    limit: int = 100,
) -> dict[str, Any]:
    """Slice an already-computed campus snapshot in O(N) memory without touching DB/TSDB."""
    tag_upper = tag.strip().upper() if tag else None
    sev_lower = severity.strip().lower() if severity else None
    site_lower = site.strip().lower() if site else None
    role_lower = device_role.strip().lower() if device_role else None

    def _match_switch(sw: dict[str, Any]) -> bool:
        if only_constrained and not sw["bottleneck_tags"]:
            return False
        if sw["choke_score"] < min_score:
            return False
        if site_lower and (sw.get("site") or "").lower() != site_lower:
            return False
        if role_lower and role_lower not in ((sw.get("device_role") or "").lower()):
            return False
        if sev_lower and sw["severity"] != sev_lower:
            return False
        if tag_upper and tag_upper not in sw["bottleneck_tags"]:
            return False
        return True

    def _match_link(lk: dict[str, Any]) -> bool:
        if lk["choke_score"] < min_score:
            return False
        if site_lower and (lk.get("site") or "").lower() != site_lower:
            return False
        if role_lower and role_lower not in ((lk.get("device_role") or "").lower()):
            return False
        if sev_lower and lk["severity"] != sev_lower:
            return False
        if tag_upper and tag_upper not in lk["bottleneck_tags"]:
            return False
        return True

    filtered_switches = [sw for sw in snapshot["switches"] if _match_switch(sw)][:limit]
    filtered_links = [lk for lk in snapshot["choke_links"] if _match_link(lk)][:limit]

    out = dict(snapshot)
    out["switches"] = filtered_switches
    out["choke_links"] = filtered_links
    out["filtered_counts"] = {
        "switches": len(filtered_switches),
        "choke_links": len(filtered_links),
    }
    return out


def analyze_campus_choke_points(
    db: Session,
    *,
    tenant_id: uuid.UUID | None = None,
    lookback_hours: int = _DEFAULT_LOOKBACK_HOURS,
    site: str | None = None,
    device_role: str | None = None,
    tag: str | None = None,
    severity: str | None = None,
    min_score: int = 0,
    only_constrained: bool = False,
    limit: int = 100,
    refresh: bool = False,
) -> dict[str, Any]:
    """Return campus choke-point analysis using Redis 15s snapshot cache when hot."""
    cache_key = f"{tenant_id or 'all'}:{lookback_hours}"
    snapshot: dict[str, Any] | None = None
    if not refresh:
        cached_payload = redis_cache.get_chokepoint_cache(cache_key)
        if cached_payload is not None:
            snapshot = dict(cached_payload)
            snapshot["cached"] = True

    if snapshot is None:
        snapshot = _compute_campus_snapshot(db, tenant_id=tenant_id, lookback_hours=lookback_hours)
        redis_cache.set_chokepoint_cache(cache_key, snapshot, ttl_seconds=15)

    return _filter_snapshot(
        snapshot,
        site=site,
        device_role=device_role,
        tag=tag,
        severity=severity,
        min_score=min_score,
        only_constrained=only_constrained,
        limit=limit,
    )


def get_device_choke_point_detail(
    db: Session,
    device_id: uuid.UUID,
    *,
    tenant_id: uuid.UUID | None = None,
    lookback_hours: int = _DEFAULT_LOOKBACK_HOURS,
    refresh: bool = False,
) -> dict[str, Any] | None:
    """Return choke-point breakdown for a single switch from the campus snapshot."""
    cache_key = f"{tenant_id or 'all'}:{lookback_hours}"
    snapshot = None if refresh else redis_cache.get_chokepoint_cache(cache_key)
    if snapshot is None:
        snapshot = _compute_campus_snapshot(db, tenant_id=tenant_id, lookback_hours=lookback_hours)
        redis_cache.set_chokepoint_cache(cache_key, snapshot, ttl_seconds=15)

    target = str(device_id)
    sw = next((row for row in snapshot["switches"] if row["device_id"] == target), None)
    if sw is None:
        return None
    links = [lk for lk in snapshot["choke_links"] if lk["device_id"] == target]
    tag_details = [
        BOTTLENECK_TAG_CATALOG[t] for t in sw["bottleneck_tags"] if t in BOTTLENECK_TAG_CATALOG
    ]
    return {
        "switch": sw,
        "constrained_links": links,
        "tag_details": tag_details,
        "generated_at": snapshot["generated_at"],
    }


def sync_choke_point_alerts(
    db: Session,
    *,
    tenant_id: uuid.UUID | None = None,
    lookback_hours: int = _DEFAULT_LOOKBACK_HOURS,
    min_score_to_alert: int = 40,
) -> dict[str, int]:
    """Synchronize campus bottleneck identifier tags with NetGuard's Alert table.

    Raises dedup-aware alerts for switches whose `choke_score >= min_score_to_alert`
    and auto-resolves any pre-existing `Choke Point:` alerts whose tag cleared.
    Queries open `Choke Point:` alerts in 1 bulk query so 300-switch runs incur zero
    wasted per-tag DB lookups on healthy switches.
    """
    snapshot = _compute_campus_snapshot(db, tenant_id=tenant_id, lookback_hours=lookback_hours)
    switch_ids = [uuid.UUID(s["device_id"]) for s in snapshot["switches"]]

    open_choke_alerts: list[Alert] = []
    if switch_ids:
        open_choke_alerts = (
            db.query(Alert)
            .filter(
                Alert.device_id.in_(switch_ids),
                Alert.resolved.is_(False),
                Alert.category.like(f"{CHOKE_POINT_ALERT_PREFIX}%"),
            )
            .all()
        )
    open_categories_by_dev: dict[uuid.UUID, set[str]] = defaultdict(set)
    for al in open_choke_alerts:
        if al.device_id:
            open_categories_by_dev[al.device_id].add(al.category)

    raised = 0
    deduped = 0
    resolved = 0

    for sw in snapshot["switches"]:
        dev_uuid = uuid.UUID(sw["device_id"])
        active_alert_tags: set[str] = set()
        if sw["choke_score"] >= min_score_to_alert:
            for tag in sw["bottleneck_tags"]:
                meta = BOTTLENECK_TAG_CATALOG.get(tag)
                if not meta or meta["severity"] not in ("critical", "high"):
                    continue
                active_alert_tags.add(tag)
                category = f"{CHOKE_POINT_ALERT_PREFIX}{tag}"
                sev = (
                    AlertSeverity.CRITICAL
                    if (sw["severity"] == "critical" and meta["severity"] == "critical")
                    else AlertSeverity.WARNING
                )
                top_port = sw["top_constrained_ports"][0]["if_descr"] if sw["top_constrained_ports"] else None
                port_note = f" on port {top_port}" if top_port else ""
                msg = (
                    f"[{tag}] {sw['hostname']}{port_note} (score={sw['choke_score']}/100, "
                    f"downstream_impacted={sw['downstream_impacted']}, util={sw['max_utilization_pct']}%): "
                    f"{meta['title']}. {meta['remediation']}"
                )
                _, created = alert_service.raise_alert(
                    db,
                    device_id=dev_uuid,
                    severity=sev,
                    source=AlertSource.HEALTH_POLL,
                    category=category,
                    message=msg,
                )
                if created:
                    raised += 1
                else:
                    deduped += 1

        # Auto-resolve only categories that are actually open right now for this switch
        for open_cat in open_categories_by_dev.get(dev_uuid, set()):
            tag_name = open_cat[len(CHOKE_POINT_ALERT_PREFIX):]
            if tag_name not in active_alert_tags:
                res = alert_service.auto_resolve(
                    db,
                    device_id=dev_uuid,
                    category=open_cat,
                    note="Bottleneck condition cleared below choke-point alert threshold",
                )
                if res is not None:
                    resolved += 1

    redis_cache.invalidate_chokepoint_cache()
    return {
        "switches_evaluated": len(snapshot["switches"]),
        "alerts_raised": raised,
        "alerts_deduped": deduped,
        "alerts_resolved": resolved,
        "analysis_ms": snapshot["analysis_ms"],
    }
