"""Topology tools: links, paths, dependencies, and chokepoints."""
from __future__ import annotations

import uuid
from collections import defaultdict, deque
from typing import Any

from sqlalchemy.orm import Session

from app.models.device import Device
from app.models.discovered_neighbor import DiscoveredNeighbor
from app.services import topology_service
from app.services.ai_tools import ToolResult, ToolSpec


def _load_graph_and_labels(
    db: Session,
    tenant_id: uuid.UUID | None,
) -> tuple[dict[str, set[str]], dict[str, dict[str, Any]], list[dict[str, Any]]]:
    devices_q = db.query(Device)
    if tenant_id is not None:
        devices_q = devices_q.filter(Device.tenant_id == tenant_id)
    devices = devices_q.all()
    allowed_ids = {str(d.id) for d in devices}
    nodes: dict[str, dict[str, Any]] = {
        str(d.id): {
            "id": str(d.id),
            "hostname": d.hostname,
            "ip_address": d.ip_address,
            "vendor": d.vendor.value if hasattr(d.vendor, "value") else str(d.vendor),
            "status": d.status.value if hasattr(d.status, "value") else str(d.status),
        }
        for d in devices
    }

    adjacency: dict[str, set[str]] = defaultdict(set)
    edges_out: list[dict[str, Any]] = []

    try:
        graph = topology_service.build_topology(db)
        for edge in graph.edges:
            src = str(edge.source)
            dst = str(edge.target)
            if tenant_id is not None and (src not in allowed_ids or dst not in allowed_ids):
                continue
            adjacency[src].add(dst)
            adjacency[dst].add(src)
            edges_out.append({
                "source": src,
                "target": dst,
                "source_hostname": nodes.get(src, {}).get("hostname", src),
                "target_hostname": nodes.get(dst, {}).get("hostname", dst),
                "protocol": getattr(edge, "protocol", None) or getattr(edge, "link_type", None) or "inferred",
            })
    except Exception:  # noqa: BLE001
        neighbors = db.query(DiscoveredNeighbor).limit(200).all()
        for nb in neighbors:
            src = str(nb.device_id)
            if tenant_id is not None and src not in allowed_ids:
                continue
            dst = str(getattr(nb, "neighbor_device_id", None) or nb.remote_system_name or nb.remote_ip or "unknown")
            adjacency[src].add(dst)
            adjacency[dst].add(src)
            edges_out.append({
                "source": src,
                "target": dst,
                "source_hostname": nodes.get(src, {}).get("hostname", src),
                "target_hostname": nodes.get(dst, {}).get("hostname", dst),
                "protocol": getattr(nb, "protocol", "lldp/cdp"),
            })

    return adjacency, nodes, edges_out


def get_topology_links(
    db: Session,
    params: dict[str, Any],
    tenant_id: uuid.UUID | None = None,
) -> ToolResult:
    adjacency, nodes, edges = _load_graph_and_labels(db, tenant_id)
    device_hint = (params.get("device_hint") or "").lower()
    if device_hint:
        filtered = [
            e for e in edges
            if device_hint in (e["source_hostname"] or "").lower()
            or device_hint in (e["target_hostname"] or "").lower()
        ]
    else:
        filtered = edges

    sources = [
        {
            "source_type": "topology_link",
            "title": f"{e['source_hostname']} ↔ {e['target_hostname']}",
            "summary": f"Link protocol: {e['protocol']}.",
            "url": "/topology",
            "score": 6.5,
            "metadata": e,
        }
        for e in filtered[:12]
    ]
    return ToolResult(
        tool_name="get_topology_links",
        category="topology",
        summary=f"Topology contains {len(nodes)} node(s) and {len(edges)} link(s) ({len(filtered)} matched filter).",
        data={"node_count": len(nodes), "link_count": len(edges), "links": filtered[:30]},
        sources=sources,
    )


def get_path_trace(
    db: Session,
    params: dict[str, Any],
    tenant_id: uuid.UUID | None = None,
) -> ToolResult:
    adjacency, nodes, _ = _load_graph_and_labels(db, tenant_id)
    src_hint = (params.get("source_hint") or "").lower()
    dst_hint = (params.get("target_hint") or "").lower()

    def _find_node(hint: str) -> str | None:
        if not hint:
            return None
        for nid, meta in nodes.items():
            if hint in (meta["hostname"] or "").lower() or hint in (meta["ip_address"] or "").lower():
                return nid
        return None

    src_id = _find_node(src_hint)
    dst_id = _find_node(dst_hint)
    if not src_id or not dst_id:
        return ToolResult(
            tool_name="get_path_trace",
            category="topology",
            summary="Specify both a source and destination device name or IP to compute the shortest topology path.",
            data={"path": [], "found": False, "source_hint": src_hint, "target_hint": dst_hint},
        )

    queue: deque[list[str]] = deque([[src_id]])
    visited = {src_id}
    found_path: list[str] | None = None
    while queue:
        path = queue.popleft()
        cur = path[-1]
        if cur == dst_id:
            found_path = path
            break
        for nxt in adjacency.get(cur, ()):
            if nxt not in visited:
                visited.add(nxt)
                queue.append([*path, nxt])

    if not found_path:
        src_name = nodes.get(src_id, {}).get("hostname", src_id)
        dst_name = nodes.get(dst_id, {}).get("hostname", dst_id)
        return ToolResult(
            tool_name="get_path_trace",
            category="topology",
            summary=f"No topology path found between {src_name} and {dst_name}.",
            data={"found": False, "path": []},
            sources=[{
                "source_type": "path_trace",
                "title": f"Path {src_name} → {dst_name} (disconnected)",
                "summary": "No confirmed or inferred adjacency path connects these two devices.",
                "url": "/path-trace",
                "score": 8.0,
            }],
        )

    hops = [nodes.get(nid, {"id": nid, "hostname": nid}) for nid in found_path]
    hop_names = " → ".join(h.get("hostname", h["id"]) for h in hops)
    return ToolResult(
        tool_name="get_path_trace",
        category="topology",
        summary=f"Shortest path ({len(hops) - 1} hop(s)): {hop_names}",
        data={"found": True, "hops": len(hops) - 1, "path": hops},
        sources=[{
            "source_type": "path_trace",
            "title": f"Path: {hops[0].get('hostname')} → {hops[-1].get('hostname')}",
            "summary": hop_names,
            "url": "/path-trace",
            "score": 8.5,
            "metadata": {"hops": len(hops) - 1},
        }],
    )


def _find_articulation_points(adjacency: dict[str, set[str]]) -> list[str]:
    """Tarjan's algorithm to detect single-point-of-failure chokepoint nodes."""
    visited: set[str] = set()
    disc: dict[str, int] = {}
    low: dict[str, int] = {}
    parent: dict[str, str | None] = {}
    ap: set[str] = set()
    timer = [0]

    def dfs(u: str) -> None:
        visited.add(u)
        disc[u] = low[u] = timer[0]
        timer[0] += 1
        children = 0
        for v in adjacency.get(u, ()):
            if v not in visited:
                children += 1
                parent[v] = u
                dfs(v)
                low[u] = min(low[u], low[v])
                if parent.get(u) is None and children > 1:
                    ap.add(u)
                if parent.get(u) is not None and low[v] >= disc[u]:
                    ap.add(u)
            elif v != parent.get(u):
                low[u] = min(low[u], disc[v])

    for node in adjacency:
        if node not in visited:
            parent[node] = None
            dfs(node)
    return list(ap)


def get_dependencies_and_chokepoints(
    db: Session,
    params: dict[str, Any],
    tenant_id: uuid.UUID | None = None,
) -> ToolResult:
    adjacency, nodes, _ = _load_graph_and_labels(db, tenant_id)
    chokepoint_ids = _find_articulation_points(adjacency)
    chokepoints = []
    sources = []

    ranked = sorted(chokepoint_ids, key=lambda nid: len(adjacency.get(nid, ())), reverse=True)
    for nid in ranked[:15]:
        meta = nodes.get(nid, {"id": nid, "hostname": nid, "vendor": "unknown"})
        degree = len(adjacency.get(nid, ()))
        item = {
            **meta,
            "neighbor_count": degree,
            "is_single_point_of_failure": True,
        }
        chokepoints.append(item)
        sources.append({
            "source_type": "topology_chokepoint",
            "title": f"Chokepoint: {meta.get('hostname', nid)} ({degree} links)",
            "summary": f"Removing {meta.get('hostname', nid)} partitions the topology graph (articulation point).",
            "url": f"/devices/{nid}" if nid in nodes else "/topology",
            "score": 8.5,
            "metadata": item,
        })

    top_hubs = sorted(
        (
            {"id": nid, "hostname": nodes.get(nid, {}).get("hostname", nid), "neighbor_count": len(nbrs)}
            for nid, nbrs in adjacency.items()
        ),
        key=lambda x: x["neighbor_count"],
        reverse=True,
    )[:5]

    summary = (
        f"Identified {len(chokepoints)} topological chokepoint(s) (single points of failure) "
        f"across {len(adjacency)} connected node(s)."
    )
    return ToolResult(
        tool_name="get_dependencies_and_chokepoints",
        category="topology",
        summary=summary,
        data={"chokepoints": chokepoints, "top_hubs": top_hubs},
        sources=sources[:12],
    )


def get_ipam_subnets(
    db: Session,
    params: dict[str, Any],
    tenant_id: uuid.UUID | None = None,
) -> ToolResult:
    from app.models.subnet import IPReservation, Subnet

    subnets = db.query(Subnet).limit(50).all()
    items = []
    sources = []
    for s in subnets:
        res_count = db.query(IPReservation).filter(IPReservation.subnet_id == s.id).count()
        item = {
            "id": str(s.id),
            "cidr": s.cidr,
            "name": s.name,
            "vlan_id": s.vlan_id,
            "site": s.site,
            "description": s.description,
            "reservations": res_count,
            "last_scanned_at": s.last_scanned_at.isoformat() if s.last_scanned_at else None,
        }
        items.append(item)
        if len(sources) < 10:
            sources.append({
                "source_type": "ipam_subnet",
                "title": f"Subnet {s.cidr}" + (f" (VLAN {s.vlan_id})" if s.vlan_id else ""),
                "summary": f"{s.name or s.description or 'Managed subnet'} — site: {s.site or 'default'}, {res_count} reservation(s).",
                "url": "/ipam",
                "score": 6.0,
                "metadata": item,
            })
    return ToolResult(
        tool_name="get_ipam_subnets",
        category="topology",
        summary=f"Retrieved {len(items)} IPAM subnet(s).",
        data={"subnets": items},
        sources=sources,
    )


def get_topology_snapshots_and_diffs(
    db: Session,
    params: dict[str, Any],
    tenant_id: uuid.UUID | None = None,
) -> ToolResult:
    from sqlalchemy import desc

    from app.models.topology_snapshot import TopologySnapshot

    snaps = db.query(TopologySnapshot).order_by(desc(TopologySnapshot.captured_at)).limit(5).all()
    diff_info: dict[str, Any] = {}
    if len(snaps) >= 2:
        try:
            diff_info = topology_service.diff_snapshots(snaps[1], snaps[0]) or {}
        except Exception:  # noqa: BLE001
            diff_info = {}
    items = [
        {
            "id": str(s.id),
            "node_count": s.node_count,
            "edge_count": s.edge_count,
            "captured_at": s.captured_at.isoformat() if s.captured_at else None,
        }
        for s in snaps
    ]
    sources = []
    if snaps:
        sources.append({
            "source_type": "topology_snapshot",
            "title": f"Latest topology snapshot ({snaps[0].node_count} nodes, {snaps[0].edge_count} links)",
            "summary": f"Captured at {items[0]['captured_at'] or 'unknown'}. Diff vs previous available: {bool(diff_info)}.",
            "url": "/topology",
            "score": 6.5,
            "metadata": {"latest": items[0], "diff_summary": diff_info},
        })
    return ToolResult(
        tool_name="get_topology_snapshots_and_diffs",
        category="topology",
        summary=f"Retrieved {len(items)} topology snapshot(s) and diff against previous state.",
        data={"snapshots": items, "latest_diff": diff_info},
        sources=sources,
    )


def get_path_trace_history(
    db: Session,
    params: dict[str, Any],
    tenant_id: uuid.UUID | None = None,
) -> ToolResult:
    from sqlalchemy import desc

    from app.models.path_trace import PathTrace

    rows = db.query(PathTrace).order_by(desc(PathTrace.created_at)).limit(15).all()
    items = []
    sources = []
    for r in rows:
        item = {
            "id": str(r.id),
            "source_ip": r.source_ip,
            "target_input": r.target_input,
            "target_resolved_ip": r.target_resolved_ip,
            "status": r.status.value if hasattr(r.status, "value") else str(r.status),
            "total_hops": r.total_hops,
            "reached_target": bool(r.reached_target),
            "hop_source": r.hop_source,
            "created_at": r.created_at.isoformat() if r.created_at else None,
        }
        items.append(item)
        if len(sources) < 8:
            sources.append({
                "source_type": "path_trace_history",
                "title": f"Trace {r.source_ip} → {r.target_input} ({item['status']})",
                "summary": f"{r.total_hops} hop(s), reached target: {item['reached_target']} via {r.hop_source}.",
                "url": "/path-trace",
                "score": 6.5,
                "metadata": item,
            })
    return ToolResult(
        tool_name="get_path_trace_history",
        category="topology",
        summary=f"Retrieved {len(items)} stored path trace record(s).",
        data={"traces": items},
        sources=sources,
    )


TOOLS: tuple[ToolSpec, ...] = (
    ToolSpec(
        name="get_topology_links",
        category="topology",
        description="Inspect LLDP/CDP and inferred topology links and neighbors across devices.",
        keywords=("topology", "neighbor", "neighbors", "lldp", "cdp", "links", "connected", "connections", "map"),
        fn=get_topology_links,
    ),
    ToolSpec(
        name="get_path_trace",
        category="topology",
        description="Compute shortest topology hop path between two network devices.",
        keywords=("path", "trace", "route", "hops", "reach", "between", "from", "connectivity"),
        fn=get_path_trace,
    ),
    ToolSpec(
        name="get_dependencies_and_chokepoints",
        category="topology",
        description="Detect articulation-point chokepoints, single points of failure, and high-degree hub dependencies.",
        keywords=("chokepoint", "chokepoints", "spof", "dependency", "dependencies", "blast", "impact", "critical node", "single point"),
        fn=get_dependencies_and_chokepoints,
    ),
    ToolSpec(
        name="get_ipam_subnets",
        category="topology",
        description="Read IPAM subnets, VLANs, CIDRs, and IP reservation counts.",
        keywords=("ipam", "subnet", "subnets", "vlan", "cidr", "ip space", "address", "reservation"),
        fn=get_ipam_subnets,
    ),
    ToolSpec(
        name="get_topology_snapshots_and_diffs",
        category="topology",
        description="Compare recent topology snapshots to detect added/removed nodes or links.",
        keywords=("topology change", "snapshot", "topology diff", "new link", "removed link"),
        fn=get_topology_snapshots_and_diffs,
    ),
    ToolSpec(
        name="get_path_trace_history",
        category="topology",
        description="Review stored historical traceroute/MTR/topology path traces.",
        keywords=("traceroute", "mtr", "trace history", "past trace", "hops history"),
        fn=get_path_trace_history,
    ),
)
