"""Hop-by-hop path/route tracing (NetPath-style).

Two hop sources, tried in order:

  1. Real `mtr` (My Traceroute) in report mode, parsed into per-hop IP +
     RTT + loss.  mtr sends multiple probes per hop and reports packet
     loss % directly, which is exactly the loss/degraded signal this app
     wants for each hop.  Preferred over traceroute for its richer
     per-hop data and because it does not rely on raw-socket privileges.

  2. Topology-graph fallback: BFS over the same adjacency graph the
     Topology page already renders (app.services.topology_service,
     built from confirmed LLDP/CDP/GNS3 links), probing each intermediate
     *managed* device with reachability_service.is_reachable() + a
     best-effort ICMP RTT sample.

Note: a plain `traceroute`/`tracepath` fallback was previously method 2
but has been removed from the active call chain.  In locked-down container
environments traceroute frequently lacks the raw-socket privileges it needs
and hangs for the full _TRACE_TOOL_TIMEOUT_SECONDS before returning
nothing, causing every trace to be artificially slow.  The topology-graph
fallback is cheaper, faster, and produces richer device annotations.
The _run_traceroute() helper is kept below for the existing test suite.
"""
from __future__ import annotations

import ipaddress
import platform
import re
import shutil
import socket
import subprocess
import time
import uuid
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed

from sqlalchemy.orm import Session

from app.models.device import Device
from app.models.path_trace import HopStatus, PathHop, PathTrace, PathTraceStatus
from app.services import flow_service, reachability_service, topology_service

_TRACE_TOOL_TIMEOUT_SECONDS = 15
_MAX_HOPS = 30
_MTR_CYCLES = 5
_TCP_RTT_PORTS = (22, 443, 80, 53, 23)

# A hop's RTT counts as "degraded" (rather than plain "ok") once it's this
# slow, or if it lost part of its probe samples -- same rough threshold
# family as the existing SNMP interface-utilization amber/red bands, kept
# here rather than imported since path-trace RTT and interface-utilization
# percentage aren't the same unit and shouldn't be coupled.
_DEGRADED_RTT_MS = 150.0
_DEGRADED_LOSS_PCT = 20.0


def _hop_status_for(rtt_ms: float | None, loss_pct: float | None) -> HopStatus:
    if rtt_ms is None:
        return HopStatus.TIMEOUT
    if (loss_pct or 0) >= _DEGRADED_LOSS_PCT or rtt_ms >= _DEGRADED_RTT_MS:
        return HopStatus.DEGRADED
    return HopStatus.OK


def _resolve_target_ip(target_input: str) -> str | None:
    try:
        ipaddress.ip_address(target_input)
        return target_input
    except ValueError:
        pass
    try:
        return socket.gethostbyname(target_input)
    except OSError:
        return None


def _tcp_connect_rtt_ms(ip_address: str, port: int, timeout: float) -> float | None:
    start = time.perf_counter()
    try:
        with socket.create_connection((ip_address, port), timeout=timeout):
            return round((time.perf_counter() - start) * 1000.0, 2)
    except OSError:
        return None


def _tcp_rtt_ms(ip_address: str, timeout: float = 1.0) -> tuple[float | None, float]:
    """Best-effort unprivileged TCP-connect RTT probe when ICMP raw sockets
    aren't permitted (e.g. hardened containers with cap_drop: ALL).
    """
    pool = ThreadPoolExecutor(max_workers=len(_TCP_RTT_PORTS), thread_name_prefix="trace-tcp-rtt")
    try:
        futures = [pool.submit(_tcp_connect_rtt_ms, ip_address, port, timeout) for port in _TCP_RTT_PORTS]
        for fut in as_completed(futures):
            try:
                rtt = fut.result()
                if rtt is not None:
                    return rtt, 0.0
            except Exception:  # noqa: BLE001
                continue
        return None, 100.0
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def _icmp_rtt_ms(ip_address: str, timeout: float = 1.0, count: int = 2) -> tuple[float | None, float]:
    """Best-effort average RTT + packet loss % over `count` ICMP pings.
    Falls back to a TCP-connect RTT sample if ICMP/raw sockets aren't
    permitted in this runtime environment (e.g. PermissionError on ping);
    returns (None, 100.0) if unreachable or timed out.
    """
    is_windows = platform.system().lower() == "windows"
    count_flag = "-n" if is_windows else "-c"
    timeout_flag = "-w" if is_windows else "-W"
    timeout_value = str(int(timeout * 1000)) if is_windows else str(max(1, int(timeout)))

    try:
        result = subprocess.run(
            ["ping", count_flag, str(count), timeout_flag, timeout_value, ip_address],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout * count + 3,
            text=True,
        )
    except subprocess.TimeoutExpired:
        return None, 100.0
    except OSError:
        return _tcp_rtt_ms(ip_address, timeout=timeout)

    stderr_lower = (result.stderr or "").lower()
    if result.returncode != 0 and any(
        hint in stderr_lower for hint in ("operation not permitted", "permission denied", "socket", "cap_")
    ):
        return _tcp_rtt_ms(ip_address, timeout=timeout)

    output = result.stdout or ""
    loss_match = re.search(r"(\d+(?:\.\d+)?)%\s*(?:packet)?\s*loss", output)
    loss_pct = float(loss_match.group(1)) if loss_match else (0.0 if result.returncode == 0 else 100.0)

    rtt_match = re.search(r"(?:rtt|round-trip).*=\s*[\d.]+/([\d.]+)/", output)
    if not rtt_match:
        # Windows: "Average = 23ms"
        rtt_match = re.search(r"Average\s*=\s*(\d+)ms", output)
    rtt_ms = float(rtt_match.group(1)) if rtt_match else None

    if loss_pct >= 100.0:
        rtt_ms = None
    return rtt_ms, loss_pct


# --- Method 1: real mtr (report mode) -------------------------------------

# mtr's `-r` report-mode output looks like:
#   Start: 2024-01-01T00:00:00+0000
#   HOST: hostname                   Loss%   Snt   Last   Avg  Best  Wrst StDev
#     1.|-- 10.0.0.1                  0.0%     5    0.4   0.5   0.3   0.9   0.2
#     2.|-- 10.0.1.1                 20.0%     5    1.2   1.4   1.1   2.0   0.4
#     3.|-- ???                      100.0     5    0.0   0.0   0.0   0.0   0.0
_MTR_LINE_RE = re.compile(
    r"^\s*(?P<hop>\d+)\.\|--\s+(?P<host>\S+)\s+"
    r"(?P<loss>[\d.]+)%\s+(?P<snt>\d+)\s+"
    r"(?P<last>[\d.]+)\s+(?P<avg>[\d.]+)\s+(?P<best>[\d.]+)\s+(?P<wrst>[\d.]+)"
    r"(?:\s+(?P<stdev>[\d.]+))?"
)


def _run_mtr(target_ip: str) -> list[dict] | None:
    """Returns parsed hops from a real `mtr` report-mode run, or None if
    the binary isn't present or the run failed outright (caller falls
    back to traceroute/tracepath, then the topology method).

    `-r` (report mode, non-interactive) + `-n` (numeric, skip reverse
    DNS -- keeps this fast and avoids hanging on a broken resolver) +
    `-c` (probe cycles per hop, so loss% is a real ratio rather than a
    single yes/no) + `-w` (wide report -- unabbreviated hostnames,
    though `-n` means this mostly just keeps the column format stable).
    """
    binary = shutil.which("mtr")
    if not binary:
        return None

    cmd = [binary, "-r", "-n", "-w", "-c", str(_MTR_CYCLES), "-m", str(_MAX_HOPS), target_ip]
    try:
        result = subprocess.run(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=_TRACE_TOOL_TIMEOUT_SECONDS, text=True
        )
    except (subprocess.TimeoutExpired, OSError):
        return None

    hops: list[dict] = []
    for line in (result.stdout or "").splitlines():
        m = _MTR_LINE_RE.match(line)
        if not m:
            continue
        host = m.group("host")
        loss_pct = float(m.group("loss"))
        is_dead = loss_pct >= 100.0 or host in ("???", "*")
        # mtr still reports an "Avg" RTT column even at 100% loss (it's
        # just 0.0/stale from a prior cycle), so treat full loss as no
        # usable RTT sample rather than trusting that number.
        avg_rtt = None if is_dead else float(m.group("avg"))
        hops.append(
            {
                "hop_index": int(m.group("hop")),
                "ip_address": None if host in ("???", "*") else host,
                "rtt_ms": avg_rtt,
                "loss_pct": loss_pct,
                # Extra per-hop mtr statistics -- sent-probe count plus
                # last/best/worst/stddev RTT, all discarded until now even
                # though mtr's report-mode output already includes them.
                "sent": int(m.group("snt")),
                "last_rtt_ms": None if is_dead else float(m.group("last")),
                "best_rtt_ms": None if is_dead else float(m.group("best")),
                "worst_rtt_ms": None if is_dead else float(m.group("wrst")),
                "stddev_rtt_ms": None if is_dead or not m.group("stdev") else float(m.group("stdev")),
            }
        )
    return hops or None


# --- Method 2: real traceroute ---------------------------------------------

_TRACEROUTE_LINE_RE = re.compile(
    r"^\s*(?P<hop>\d+)\s+"
    r"(?:(?P<host>\S+)\s+\((?P<ip>[\d.]+)\)|(?P<ip_only>[\d.]+)|(?P<star>\*))"
    r"(?P<rtts>(?:\s+[\d.]+\s*ms)*)"
)


def _run_traceroute(target_ip: str) -> list[dict] | None:
    """Returns parsed hops from a real traceroute/tracepath run, or None
    if neither binary is present or the run failed outright (caller
    falls back to the topology method in that case)."""
    binary = shutil.which("traceroute") or shutil.which("tracepath")
    if not binary:
        return None

    cmd = [binary, "-n", "-m", str(_MAX_HOPS), target_ip] if "traceroute" in binary else [binary, "-n", target_ip]
    try:
        result = subprocess.run(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=_TRACE_TOOL_TIMEOUT_SECONDS, text=True
        )
    except (subprocess.TimeoutExpired, OSError):
        return None

    hops: list[dict] = []
    for line in (result.stdout or "").splitlines():
        m = _TRACEROUTE_LINE_RE.match(line)
        if not m:
            continue
        ip = m.group("ip") or m.group("ip_only")
        rtts = [float(x) for x in re.findall(r"([\d.]+)\s*ms", m.group("rtts") or "")]
        avg_rtt = sum(rtts) / len(rtts) if rtts else None
        # A traceroute hop line lists up to 3 probes; missing probes
        # (fewer "ms" tokens than sent) count as partial loss for that hop.
        probes_sent = 3
        loss_pct = round((1 - (len(rtts) / probes_sent)) * 100, 1) if not m.group("star") else 100.0
        hops.append({"hop_index": int(m.group("hop")), "ip_address": ip, "rtt_ms": avg_rtt, "loss_pct": loss_pct})
    return hops or None


# --- Method 2: topology-graph BFS fallback --------------------------------


def _shortest_device_path(db: Session, source_device: Device, target_device: Device) -> list[Device] | None:
    """BFS over the existing topology graph (topology_service.build_topology)
    from source to target device, returning the ordered list of Device
    rows along the shortest confirmed/inferred path, or None if they're
    not connected in the graph this app currently knows about (e.g. no
    LLDP/CDP discovery run yet, or genuinely on separate unlinked
    segments)."""
    graph = topology_service.build_topology(db)
    adjacency: dict[str, set[str]] = {}
    for edge in graph.edges:
        adjacency.setdefault(edge.source, set()).add(edge.target)
        adjacency.setdefault(edge.target, set()).add(edge.source)

    start, goal = str(source_device.id), str(target_device.id)
    if start == goal:
        return [source_device]

    visited = {start}
    queue: deque[list[str]] = deque([[start]])
    while queue:
        path = queue.popleft()
        for neighbor in adjacency.get(path[-1], ()):
            if neighbor in visited:
                continue
            new_path = path + [neighbor]
            if neighbor == goal:
                devices_by_id = {str(d.id): d for d in db.query(Device).filter(Device.id.in_(new_path)).all()}
                return [devices_by_id[node_id] for node_id in new_path if node_id in devices_by_id]
            visited.add(neighbor)
            queue.append(new_path)
    return None


def _topology_trace(db: Session, source_device: Device, target_device: Device | None, target_ip: str) -> list[dict]:
    """Builds hops from the topology graph when a real traceroute isn't
    available. If target_device is a managed device reachable via the
    graph, walks that exact device path; otherwise falls back to a
    single "last known hop" entry -- the source device itself -- plus a
    final synthetic hop probing the raw target IP directly, since with
    no graph path to walk there's nothing else this app can claim to
    know about the intermediate hops without fabricating them.
    """
    device_path: list[Device] | None = None
    if target_device is not None:
        device_path = _shortest_device_path(db, source_device, target_device)

    hops: list[dict] = []
    if device_path:
        for idx, device in enumerate(device_path, start=1):
            rtt_ms, loss_pct = _icmp_rtt_ms(device.ip_address)
            if rtt_ms is None and reachability_service.is_reachable(device.ip_address, timeout=1.0):
                # TCP-reachable but ICMP gave nothing (no `ping` binary, or
                # the device answers TCP but not ICMP) -- still a live hop,
                # just without an RTT sample to show.
                loss_pct = 0.0
            hops.append(
                {
                    "hop_index": idx,
                    "ip_address": device.ip_address,
                    "hostname": device.hostname,
                    "device_id": device.id,
                    "rtt_ms": rtt_ms,
                    "loss_pct": loss_pct,
                }
            )
        return hops

    # No graph path (or target isn't a managed device at all) -- this app
    # can only honestly report the source device as hop 1 and the target
    # itself as the final hop, both independently probed. No fabricated
    # intermediate hops.
    rtt_source, loss_source = _icmp_rtt_ms(source_device.ip_address)
    hops.append(
        {
            "hop_index": 1,
            "ip_address": source_device.ip_address,
            "hostname": source_device.hostname,
            "device_id": source_device.id,
            "rtt_ms": rtt_source,
            "loss_pct": loss_source,
        }
    )
    rtt_target, loss_target = _icmp_rtt_ms(target_ip)
    hops.append(
        {
            "hop_index": 2,
            "ip_address": target_ip,
            "hostname": target_device.hostname if target_device else None,
            "device_id": target_device.id if target_device else None,
            "rtt_ms": rtt_target,
            "loss_pct": loss_target,
        }
    )
    return hops


def _longest_prefix_next_hop(routes: list[dict], target_ip: str) -> str | None:
    """Finds the best longest-prefix-match next hop for `target_ip` from a list
    of SNMP routing table dicts (dest, mask, next_hop)."""
    try:
        target_addr = ipaddress.ip_address(target_ip)
    except ValueError:
        return None
    best_len = -1
    best_nh: str | None = None
    for r in routes:
        dest = r.get("dest") or r.get("network")
        mask = r.get("mask") or r.get("prefix")
        nh = r.get("next_hop")
        if not dest or not nh:
            continue
        try:
            net = ipaddress.ip_network(f"{dest}/{mask}" if mask else str(dest), strict=False)
        except ValueError:
            continue
        if target_addr in net and net.prefixlen > best_len:
            best_len = net.prefixlen
            best_nh = str(nh)
    return best_nh


def _l3_routing_trace(db: Session, source_device: Device, target_ip: str, device_by_ip: dict[str, Device]) -> list[dict] | None:
    """Walks live L3 routing tables via SNMP (_discover_routing_table) across
    managed routers using longest-prefix-match until reaching target_ip or
    leaving managed L3 hops."""
    if not getattr(source_device, "supports_snmp", False):
        return None
    from app.services import metrics_service, snmp_service
    from app.services.wireless_service import build_snmp_auth

    hops: list[dict] = []
    visited: set[uuid.UUID] = set()
    current: Device | None = source_device
    hop_idx = 1

    while current is not None and current.id not in visited and hop_idx <= _MAX_HOPS:
        visited.add(current.id)
        rtt, loss = _icmp_rtt_ms(current.ip_address)
        hops.append({
            "hop_index": hop_idx,
            "ip_address": current.ip_address,
            "hostname": current.hostname,
            "device_id": current.id,
            "rtt_ms": rtt,
            "loss_pct": loss,
        })
        if current.ip_address == target_ip:
            return hops

        auth = None
        if getattr(current, "supports_snmp", False):
            try:
                auth = metrics_service.build_snmp_auth(current)
            except Exception:  # noqa: BLE001
                auth = build_snmp_auth(db, current)
        if auth is None:
            break
        try:
            routes = snmp_service._discover_routing_table(current.ip_address, auth, timeout=2.0)
        except Exception:  # noqa: BLE001
            break
        if not routes:
            break
        nh_ip = _longest_prefix_next_hop(routes, target_ip)
        if not nh_ip or nh_ip == "0.0.0.0":
            break
        hop_idx += 1
        next_dev = device_by_ip.get(nh_ip)
        if next_dev is None:
            nh_rtt, nh_loss = _icmp_rtt_ms(nh_ip)
            hops.append({
                "hop_index": hop_idx,
                "ip_address": nh_ip,
                "hostname": None,
                "device_id": None,
                "rtt_ms": nh_rtt,
                "loss_pct": nh_loss,
            })
            if nh_ip != target_ip:
                t_rtt, t_loss = _icmp_rtt_ms(target_ip)
                hops.append({
                    "hop_index": hop_idx + 1,
                    "ip_address": target_ip,
                    "hostname": None,
                    "device_id": None,
                    "rtt_ms": t_rtt,
                    "loss_pct": t_loss,
                })
            return hops
        current = next_dev

    return hops if len(hops) > 1 else None


def _reverse_dns_one(ip: str) -> str | None:
    try:
        host, _, _ = socket.gethostbyaddr(ip)
        return host.rstrip(".") if host and host != ip else None
    except OSError:
        return None


def _reverse_dns_map(ips: list[str], timeout: float = 3.0) -> dict[str, str]:
    """Best-effort parallel PTR lookup for unique hop IPs. Kept separate from
    `mtr` so `mtr` itself continues to run with `-n` and never blocks.
    Uses a non-blocking shutdown on timeout so slow DNS never stalls the API
    or mutates the process-global socket timeout."""
    unique_ips: list[str] = []
    seen: set[str] = set()
    for ip in ips:
        if not ip or ip in seen:
            continue
        seen.add(ip)
        unique_ips.append(ip)
    if not unique_ips:
        return {}
    resolved: dict[str, str] = {}
    pool = ThreadPoolExecutor(max_workers=min(8, len(unique_ips)), thread_name_prefix="trace-rdns")
    try:
        futures = {pool.submit(_reverse_dns_one, ip): ip for ip in unique_ips}
        try:
            for fut in as_completed(futures, timeout=timeout):
                ip = futures[fut]
                try:
                    host = fut.result()
                    if host:
                        resolved[ip] = host
                except Exception:  # noqa: BLE001
                    continue
        except TimeoutError:
            pass
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    return resolved


# --- Entry point -----------------------------------------------------------


def run_trace(
    db: Session,
    *,
    source_device_id: uuid.UUID | None,
    target_input: str,
    target_device_id: uuid.UUID | None,
    requested_by: str | None,
    resolve_hostnames: bool = False,
) -> PathTrace:
    """Runs one path trace and persists the full result (PathTrace +
    ordered PathHop rows). `target_input` is whatever the operator typed
    (hostname, IP, or picked from the managed-device list) -- kept
    verbatim on the trace even after resolution, so a trace against a
    since-renamed/deleted device is still legible in history.
    """
    source_device = db.get(Device, source_device_id) if source_device_id else None
    target_device = db.get(Device, target_device_id) if target_device_id else None

    target_ip = target_device.ip_address if target_device else _resolve_target_ip(target_input)

    trace = PathTrace(
        source_device_id=source_device.id if source_device else None,
        source_ip=source_device.ip_address if source_device else "unknown",
        target_device_id=target_device.id if target_device else None,
        target_input=target_input,
        target_resolved_ip=target_ip,
        requested_by=requested_by,
    )

    if target_ip is None:
        trace.status = PathTraceStatus.FAILED
        trace.hop_source = "topology"
        trace.total_hops = 0
        db.add(trace)
        db.commit()
        db.refresh(trace)
        return trace

    raw_hops = _run_mtr(target_ip)
    hop_source = "mtr"
    device_by_ip = {d.ip_address: d for d in db.query(Device).all()}

    if raw_hops is None:
        tr_hops = _run_traceroute(target_ip)
        if tr_hops is not None:
            raw_hops = tr_hops
            hop_source = "traceroute"

    if raw_hops is None and source_device is not None:
        l3_hops = _l3_routing_trace(db, source_device, target_ip, device_by_ip)
        if l3_hops is not None:
            raw_hops = l3_hops
            hop_source = "l3_routing"

    if raw_hops is None:
        # mtr, traceroute & L3 routing table unavailable -- fall back to topology graph
        hop_source = "topology"
        if source_device is None:
            # No managed source device to anchor the graph walk from and
            # mtr is unavailable -- the only thing left to honestly report
            # is a direct probe of the target itself.
            rtt, loss = _icmp_rtt_ms(target_ip)
            raw_hops = [
                {
                    "hop_index": 1,
                    "ip_address": target_ip,
                    "hostname": target_device.hostname if target_device else None,
                    "device_id": target_device.id if target_device else None,
                    "rtt_ms": rtt,
                    "loss_pct": loss,
                }
            ]
        else:
            raw_hops = _topology_trace(db, source_device, target_device, target_ip)

    rdns_map: dict[str, str] = {}
    if resolve_hostnames:
        ips_to_resolve = [
            h["ip_address"]
            for h in raw_hops
            if h.get("ip_address") and not h.get("hostname") and h["ip_address"] not in device_by_ip
        ]
        rdns_map = _reverse_dns_map(ips_to_resolve)

    hop_rows: list[PathHop] = []
    reached_target = False
    for h in raw_hops:
        ip = h.get("ip_address")
        device = h.get("device_id") and db.get(Device, h["device_id"]) or (device_by_ip.get(ip) if ip else None)
        rtt_ms = h.get("rtt_ms")
        loss_pct = h.get("loss_pct")
        status = _hop_status_for(rtt_ms, loss_pct)

        # Overlay live flow/bandwidth data when this hop is a managed
        # device that's also an active flow exporter -- turns "here's the
        # path" into "here's the path and which hop is actually
        # congested", using the same data the Traffic Analysis page
        # (app.services.flow_service) is built on. Best-effort: a device
        # with no flow data (not exporting, or exporting nothing in the
        # window) just leaves these fields None rather than failing the
        # trace.
        flow_bytes_per_sec = None
        flow_top_protocol = None
        if device is not None:
            bandwidth = flow_service.recent_bandwidth_for_device(db, device.id)
            if bandwidth is not None:
                flow_bytes_per_sec = bandwidth["bytes_per_sec"]
                flow_top_protocol = bandwidth["top_protocol"]

        hop_rows.append(
            PathHop(
                hop_index=h["hop_index"],
                ip_address=ip,
                hostname=h.get("hostname") or (device.hostname if device else None) or (rdns_map.get(ip) if ip else None),
                device_id=device.id if device else None,
                rtt_ms=rtt_ms,
                packet_loss_pct=loss_pct,
                status=status,
                sent=h.get("sent"),
                last_rtt_ms=h.get("last_rtt_ms"),
                best_rtt_ms=h.get("best_rtt_ms"),
                worst_rtt_ms=h.get("worst_rtt_ms"),
                stddev_rtt_ms=h.get("stddev_rtt_ms"),
                flow_bytes_per_sec=flow_bytes_per_sec,
                flow_top_protocol=flow_top_protocol,
            )
        )
        if ip == target_ip:
            reached_target = True

    trace.hop_source = hop_source
    trace.total_hops = len(hop_rows)
    trace.reached_target = reached_target
    trace.status = (
        PathTraceStatus.COMPLETE
        if reached_target
        else (PathTraceStatus.PARTIAL if hop_rows else PathTraceStatus.FAILED)
    )
    trace.hops = hop_rows

    db.add(trace)
    db.commit()
    db.refresh(trace)
    return trace
