"""Packet capture storage, pure-Python PCAP/PCAPNG summary parser,
Wireshark status check, vendor CLI capture command builder, and GNS3
virtual-link capture runner.

All capture files live in `settings.CAPTURE_STORAGE_DIR` under generated
UUID filenames (`.pcap` or `.pcapng`), alongside a `<id>.json` metadata
sidecar. That directory is backed by the shared `netguard_captures`
Docker volume mounted at `/captures` inside the companion `wireshark`
container, so every uploaded or captured trace can be inspected both
inline inside NetGuard's Topology drawer and interactively inside the
full browser-based Wireshark UI.
"""
from __future__ import annotations

import datetime
import ipaddress
import json
import os
import re
import socket
import struct
import time
import uuid
from collections import Counter
from pathlib import Path

import httpx

from app.core.config import settings
from app.services import gns3_service

# Classic PCAP magic headers (little/big endian, micro/nanosecond)
_PCAP_MAGICS = {
    b"\xd4\xc3\xb2\xa1": ("<", 1e-6),
    b"\xa1\xb2\xc3\xd4": (">", 1e-6),
    b"\x4d\x3c\xb2\xa1": ("<", 1e-9),
    b"\xa1\xb2\x3c\x4d": (">", 1e-9),
}
_PCAPNG_MAGIC = b"\x0a\x0d\x0d\x0a"

_SAFE_IFACE_RE = re.compile(r"^[A-Za-z0-9_./:-]{1,64}$")
_SAFE_CAPTURE_ID_RE = re.compile(r"^[0-9a-f-]{36}$")

_WELL_KNOWN_TCP_PORTS = {
    20: "FTP-DATA",
    21: "FTP",
    22: "SSH",
    23: "Telnet",
    25: "SMTP",
    49: "TACACS+",
    53: "DNS",
    80: "HTTP",
    110: "POP3",
    143: "IMAP",
    179: "BGP",
    389: "LDAP",
    443: "HTTPS",
    514: "Syslog-TCP",
    636: "LDAPS",
    830: "NETCONF",
    1812: "RADIUS",
    3306: "MySQL",
    4222: "NATS",
    5432: "PostgreSQL",
    6379: "Redis",
    8000: "HTTP-Alt",
    8080: "HTTP-Proxy",
    8181: "OPA",
    8200: "OpenBao",
    8428: "VictoriaMetrics",
    8443: "HTTPS-Alt",
}

_WELL_KNOWN_UDP_PORTS = {
    53: "DNS",
    67: "DHCP",
    68: "DHCP",
    69: "TFTP",
    123: "NTP",
    161: "SNMP",
    162: "SNMP-Trap",
    443: "QUIC",
    500: "ISAKMP",
    514: "Syslog",
    520: "RIP",
    1514: "Syslog",
    1620: "SNMP-Trap",
    1812: "RADIUS",
    1813: "RADIUS-Acct",
    1985: "HSRP",
    2055: "NetFlow",
    3222: "GLBP",
    3784: "BFD",
    3785: "BFD-Echo",
    4739: "IPFIX",
    4789: "VXLAN",
    6343: "sFlow",
}

_IP_PROTO_NAMES = {
    1: "ICMP",
    2: "IGMP",
    6: "TCP",
    17: "UDP",
    47: "GRE",
    50: "ESP",
    51: "AH",
    58: "ICMPv6",
    88: "EIGRP",
    89: "OSPF",
    103: "PIM",
    112: "VRRP",
    132: "SCTP",
}

_ICMP_TYPES = {
    0: "Echo reply",
    3: "Destination unreachable",
    5: "Redirect",
    8: "Echo request",
    11: "Time exceeded",
}

_ICMPV6_TYPES = {
    1: "Destination unreachable",
    3: "Time exceeded",
    128: "Echo request",
    129: "Echo reply",
    133: "Router solicitation",
    134: "Router advertisement",
    135: "Neighbor solicitation",
    136: "Neighbor advertisement",
}


class CaptureError(Exception):
    """Raised on invalid capture files, missing records, or failed captures."""


def _storage_dir() -> Path:
    path = Path(settings.CAPTURE_STORAGE_DIR).resolve()
    path.mkdir(parents=True, exist_ok=True)
    return path


def _validate_capture_id(capture_id: str) -> str:
    if not _SAFE_CAPTURE_ID_RE.match(capture_id or ""):
        raise CaptureError("Invalid capture ID.")
    return capture_id


def _meta_path(capture_id: str) -> Path:
    return _storage_dir() / f"{_validate_capture_id(capture_id)}.json"


def _is_valid_ip(value: str | None) -> bool:
    if not value:
        return False
    try:
        ipaddress.ip_address(value.strip())
        return True
    except ValueError:
        return False


def _is_valid_subnet(value: str | None) -> bool:
    if not value:
        return False
    try:
        ipaddress.ip_network(value.strip(), strict=False)
        return True
    except ValueError:
        return False


def _sanitize_interface(name: str | None) -> str | None:
    if not name:
        return None
    cleaned = name.strip()
    return cleaned if _SAFE_IFACE_RE.match(cleaned) else None


def detect_capture_format(data: bytes) -> str | None:
    if len(data) < 12:
        return None
    magic = data[:4]
    if magic in _PCAP_MAGICS:
        return "pcap"
    if magic == _PCAPNG_MAGIC:
        return "pcapng"
    return None


def _mac_str(raw: bytes) -> str:
    return ":".join(f"{b:02x}" for b in raw)


def _format_tcp_flags(flags: int) -> str:
    names = []
    if flags & 0x02:
        names.append("SYN")
    if flags & 0x10:
        names.append("ACK")
    if flags & 0x01:
        names.append("FIN")
    if flags & 0x04:
        names.append("RST")
    if flags & 0x08:
        names.append("PSH")
    if flags & 0x20:
        names.append("URG")
    return ",".join(names)


def _decode_frame(raw: bytes, linktype: int) -> dict:
    """Decode L2/L3/L4 headers into a compact summary dict."""
    ethertype: int | None = None
    offset = 0
    vlan: int | None = None
    src = "unknown"
    dst = "unknown"

    if linktype == 1:  # Ethernet
        if len(raw) < 14:
            return {"src": src, "dst": dst, "protocol": "ETH", "vlan": None, "info": f"Truncated frame ({len(raw)} bytes)", "tcp_flags": []}
        dst = _mac_str(raw[0:6])
        src = _mac_str(raw[6:12])
        ethertype = struct.unpack("!H", raw[12:14])[0]
        offset = 14
        # Unwrap 802.1Q / QinQ VLAN tags (up to 2)
        for _ in range(2):
            if ethertype in (0x8100, 0x88A8) and len(raw) >= offset + 4:
                tci, ethertype = struct.unpack("!HH", raw[offset : offset + 4])
                if vlan is None:
                    vlan = tci & 0x0FFF
                offset += 4
            else:
                break
    elif linktype == 113:  # Linux cooked capture (SLL)
        if len(raw) < 16:
            return {"src": src, "dst": dst, "protocol": "SLL", "vlan": None, "info": f"Truncated SLL ({len(raw)} bytes)", "tcp_flags": []}
        ethertype = struct.unpack("!H", raw[14:16])[0]
        offset = 16
    elif linktype == 101:  # Raw IP
        if not raw:
            return {"src": src, "dst": dst, "protocol": "RAW", "vlan": None, "info": "Empty frame", "tcp_flags": []}
        ver = raw[0] >> 4
        ethertype = 0x0800 if ver == 4 else 0x86DD if ver == 6 else None
        offset = 0
    else:
        return {"src": src, "dst": dst, "protocol": f"LINK-{linktype}", "vlan": None, "info": f"{len(raw)} bytes", "tcp_flags": []}

    # IEEE 802.3 length field -> LLC/STP
    if ethertype is not None and ethertype <= 1500:
        if len(raw) >= offset + 2 and raw[offset : offset + 2] == b"\x42\x42":
            return {"src": src, "dst": dst, "protocol": "STP", "vlan": vlan, "info": "Spanning Tree BPDU", "tcp_flags": []}
        return {"src": src, "dst": dst, "protocol": "LLC", "vlan": vlan, "info": f"802.3 frame ({ethertype} bytes)", "tcp_flags": []}

    if ethertype == 0x88CC:
        return {"src": src, "dst": dst, "protocol": "LLDP", "vlan": vlan, "info": "LLDP neighbor discovery", "tcp_flags": []}
    if ethertype == 0x8809:
        return {"src": src, "dst": dst, "protocol": "LACP", "vlan": vlan, "info": "Slow Protocol / LACP", "tcp_flags": []}
    if ethertype == 0x888E:
        return {"src": src, "dst": dst, "protocol": "EAPOL", "vlan": vlan, "info": "802.1X EAPOL", "tcp_flags": []}

    if ethertype == 0x0806 and len(raw) >= offset + 28:  # ARP
        opcode = struct.unpack("!H", raw[offset + 6 : offset + 8])[0]
        spa = socket.inet_ntop(socket.AF_INET, raw[offset + 14 : offset + 18])
        tpa = socket.inet_ntop(socket.AF_INET, raw[offset + 24 : offset + 28])
        info = f"Who has {tpa}? Tell {spa}" if opcode == 1 else f"{spa} is at {_mac_str(raw[offset + 8 : offset + 14])}" if opcode == 2 else f"ARP op {opcode}"
        return {"src": spa, "dst": tpa, "protocol": "ARP", "vlan": vlan, "info": info, "tcp_flags": []}

    ip_proto: int | None = None
    l4_offset = offset
    if ethertype == 0x0800 and len(raw) >= offset + 20:  # IPv4
        ihl = (raw[offset] & 0x0F) * 4
        ip_proto = raw[offset + 9]
        src = socket.inet_ntop(socket.AF_INET, raw[offset + 12 : offset + 16])
        dst = socket.inet_ntop(socket.AF_INET, raw[offset + 16 : offset + 20])
        l4_offset = offset + max(ihl, 20)
    elif ethertype == 0x86DD and len(raw) >= offset + 40:  # IPv6
        ip_proto = raw[offset + 6]
        src = socket.inet_ntop(socket.AF_INET6, raw[offset + 8 : offset + 24])
        dst = socket.inet_ntop(socket.AF_INET6, raw[offset + 24 : offset + 40])
        l4_offset = offset + 40
    else:
        proto = f"0x{ethertype:04x}" if ethertype is not None else "OTHER"
        return {"src": src, "dst": dst, "protocol": proto, "vlan": vlan, "info": f"EtherType {proto}", "tcp_flags": []}

    if ip_proto == 6 and len(raw) >= l4_offset + 14:  # TCP
        sport, dport = struct.unpack("!HH", raw[l4_offset : l4_offset + 4])
        flags = raw[l4_offset + 13]
        flag_str = _format_tcp_flags(flags)
        proto = _WELL_KNOWN_TCP_PORTS.get(dport) or _WELL_KNOWN_TCP_PORTS.get(sport) or "TCP"
        info = f"{sport} → {dport}" + (f" [{flag_str}]" if flag_str else "")
        return {"src": src, "dst": dst, "protocol": proto, "vlan": vlan, "info": info, "tcp_flags": flag_str.split(",") if flag_str else []}

    if ip_proto == 17 and len(raw) >= l4_offset + 8:  # UDP
        sport, dport, ulen = struct.unpack("!HHH", raw[l4_offset : l4_offset + 6])
        proto = _WELL_KNOWN_UDP_PORTS.get(dport) or _WELL_KNOWN_UDP_PORTS.get(sport) or "UDP"
        return {"src": src, "dst": dst, "protocol": proto, "vlan": vlan, "info": f"{sport} → {dport} Len={max(ulen - 8, 0)}", "tcp_flags": []}

    if ip_proto == 1 and len(raw) >= l4_offset + 2:  # ICMP
        icmp_type, icmp_code = raw[l4_offset], raw[l4_offset + 1]
        desc = _ICMP_TYPES.get(icmp_type, f"type={icmp_type} code={icmp_code}")
        return {"src": src, "dst": dst, "protocol": "ICMP", "vlan": vlan, "info": desc, "tcp_flags": []}

    if ip_proto == 58 and len(raw) >= l4_offset + 2:  # ICMPv6
        icmp_type, icmp_code = raw[l4_offset], raw[l4_offset + 1]
        desc = _ICMPV6_TYPES.get(icmp_type, f"type={icmp_type} code={icmp_code}")
        return {"src": src, "dst": dst, "protocol": "ICMPv6", "vlan": vlan, "info": desc, "tcp_flags": []}

    proto = _IP_PROTO_NAMES.get(ip_proto, f"IP-{ip_proto}")
    return {"src": src, "dst": dst, "protocol": proto, "vlan": vlan, "info": f"IP protocol {ip_proto}", "tcp_flags": []}


def _iter_pcap_packets(data: bytes):
    endian, scale = _PCAP_MAGICS[data[:4]]
    if len(data) < 24:
        return
    _vmaj, _vmin, _tz, _sig, _snap, linktype = struct.unpack(f"{endian}HHIIII", data[4:24])
    pos = 24
    total = len(data)
    while pos + 16 <= total:
        ts_sec, ts_sub, incl_len, orig_len = struct.unpack(f"{endian}IIII", data[pos : pos + 16])
        pos += 16
        if incl_len > total - pos:
            break
        frame = data[pos : pos + incl_len]
        pos += incl_len
        yield ts_sec + ts_sub * scale, orig_len, linktype, frame


def _iter_pcapng_packets(data: bytes):
    pos = 0
    total = len(data)
    endian = "<"
    interfaces: list[tuple[int, float]] = []
    while pos + 12 <= total:
        btype = struct.unpack(f"{endian}I", data[pos : pos + 4])[0]
        if btype == 0x0A0D0D0A and pos + 12 <= total:
            bom = data[pos + 8 : pos + 12]
            if bom == b"\x4d\x3c\x2b\x1a":
                endian = "<"
            elif bom == b"\x1a\x2b\x3c\x4d":
                endian = ">"
            interfaces = []
        blen = struct.unpack(f"{endian}I", data[pos + 4 : pos + 8])[0]
        if blen < 12 or pos + blen > total:
            break
        body = data[pos + 8 : pos + blen - 4]
        pos += blen

        if btype == 0x00000001 and len(body) >= 8:  # Interface Description Block
            linktype = struct.unpack(f"{endian}H", body[0:2])[0]
            ts_scale = 1e-6
            # Parse optional if_tsresol (code 9)
            opt_pos = 8
            while opt_pos + 4 <= len(body):
                opt_code, opt_len = struct.unpack(f"{endian}HH", body[opt_pos : opt_pos + 4])
                opt_pos += 4
                if opt_code == 0:
                    break
                if opt_code == 9 and opt_len == 1 and opt_pos < len(body):
                    val = body[opt_pos]
                    if val & 0x80:
                        ts_scale = 2.0 ** -(val & 0x7F)
                    else:
                        ts_scale = 10.0 ** -val
                opt_pos += (opt_len + 3) & ~3
            interfaces.append((linktype, ts_scale))
        elif btype == 0x00000006 and len(body) >= 20:  # Enhanced Packet Block
            if_id, ts_hi, ts_lo, cap_len, orig_len = struct.unpack(f"{endian}IIIII", body[:20])
            frame = body[20 : 20 + cap_len]
            if len(frame) < cap_len:
                continue
            linktype, ts_scale = interfaces[if_id] if if_id < len(interfaces) else (1, 1e-6)
            ts = ((ts_hi << 32) | ts_lo) * ts_scale
            yield ts, orig_len, linktype, frame
        elif btype == 0x00000003 and len(body) >= 4:  # Simple Packet Block
            orig_len = struct.unpack(f"{endian}I", body[:4])[0]
            frame = body[4:]
            linktype = interfaces[0][0] if interfaces else 1
            yield 0.0, orig_len, linktype, frame


def parse_capture_summary(
    path: Path,
    *,
    max_packets: int = 200,
    protocol_filter: str | None = None,
    search: str | None = None,
) -> dict:
    """Parse a `.pcap`/`.pcapng` file into summary metrics and decoded rows."""
    data = path.read_bytes()
    fmt = detect_capture_format(data)
    if fmt is None:
        raise CaptureError("Unsupported or corrupted capture file (expected PCAP or PCAPNG).")

    iterator = _iter_pcap_packets(data) if fmt == "pcap" else _iter_pcapng_packets(data)

    proto_counts: Counter[str] = Counter()
    talkers: Counter[str] = Counter()
    flag_counts: Counter[str] = Counter()
    packets: list[dict] = []

    packet_count = 0
    byte_count = 0
    first_ts: float | None = None
    last_ts: float | None = None

    proto_q = protocol_filter.strip().lower() if protocol_filter else None
    search_q = search.strip().lower() if search else None

    for idx, (ts, orig_len, linktype, frame) in enumerate(iterator, start=1):
        packet_count += 1
        byte_count += orig_len
        if ts > 0:
            if first_ts is None or ts < first_ts:
                first_ts = ts
            if last_ts is None or ts > last_ts:
                last_ts = ts

        decoded = _decode_frame(frame, linktype)
        proto_counts[decoded["protocol"]] += 1
        if decoded["src"] != "unknown":
            talkers[decoded["src"]] += 1
        if decoded["dst"] != "unknown":
            talkers[decoded["dst"]] += 1
        for flag in decoded["tcp_flags"]:
            flag_counts[flag] += 1

        if len(packets) >= max_packets:
            continue
        if proto_q and decoded["protocol"].lower() != proto_q:
            continue
        if search_q:
            haystack = f"{decoded['src']} {decoded['dst']} {decoded['protocol']} {decoded['info']}".lower()
            if search_q not in haystack:
                continue

        rel_ts = round(ts - first_ts, 6) if (first_ts is not None and ts > 0) else 0.0
        abs_ts = (
            datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc).isoformat()
            if ts > 1_000_000
            else None
        )
        packets.append(
            {
                "index": idx,
                "timestamp": abs_ts,
                "relative_seconds": rel_ts,
                "src": decoded["src"],
                "dst": decoded["dst"],
                "protocol": decoded["protocol"],
                "length": orig_len,
                "vlan": decoded["vlan"],
                "info": decoded["info"],
            }
        )

    duration = round(last_ts - first_ts, 4) if (first_ts is not None and last_ts is not None and last_ts >= first_ts) else 0.0
    return {
        "format": fmt,
        "packet_count": packet_count,
        "byte_count": byte_count,
        "duration_seconds": duration,
        "protocol_counts": [{"protocol": p, "count": c} for p, c in proto_counts.most_common(12)],
        "top_talkers": [{"address": a, "packets": c} for a, c in talkers.most_common(10)],
        "tcp_flag_counts": dict(flag_counts),
        "packets": packets,
    }


def build_capture_filters(
    *,
    vendor: str | None = None,
    device_ip: str | None = None,
    peer_ip: str | None = None,
    subnet: str | None = None,
    interface_name: str | None = None,
    vlan: str | None = None,
    packet_count: int = 200,
) -> dict:
    """Compute ready-to-use Wireshark display filter, BPF capture filter,
    and vendor-specific CLI capture command for a link or interface.
    """
    display_parts: list[str] = []
    bpf_parts: list[str] = []

    src_ok = _is_valid_ip(device_ip)
    dst_ok = _is_valid_ip(peer_ip)
    if src_ok and dst_ok:
        a, b = device_ip.strip(), peer_ip.strip()
        display_parts.append(f"(ip.addr == {a} && ip.addr == {b})")
        bpf_parts.append(f"host {a} and host {b}")
    elif src_ok:
        a = device_ip.strip()
        display_parts.append(f"ip.addr == {a}")
        bpf_parts.append(f"host {a}")
    elif dst_ok:
        b = peer_ip.strip()
        display_parts.append(f"ip.addr == {b}")
        bpf_parts.append(f"host {b}")
    elif _is_valid_subnet(subnet):
        net = str(ipaddress.ip_network(subnet.strip(), strict=False))
        display_parts.append(f"ip.addr == {net}")
        bpf_parts.append(f"net {net}")

    if vlan and vlan.strip().isdigit():
        vid = int(vlan.strip())
        if 1 <= vid <= 4094:
            display_parts.append(f"vlan.id == {vid}")
            bpf_parts.append(f"vlan {vid}")

    display_filter = " && ".join(display_parts) if display_parts else "frame"
    bpf_filter = " and ".join(bpf_parts) if bpf_parts else ""
    safe_iface = _sanitize_interface(interface_name) or "<interface>"
    count = max(1, min(int(packet_count), 5000))

    v = (vendor or "").lower().strip()
    if v == "juniper":
        match_clause = f' matching "{bpf_filter}"' if bpf_filter else ""
        vendor_command = (
            f"monitor traffic interface {safe_iface} no-resolve count {count}"
            f"{match_clause} write-file /var/tmp/netguard-capture.pcap"
        )
    elif v == "cisco":
        vendor_command = (
            f"monitor capture NETGUARD_CAP interface {safe_iface} both match any\n"
            f"monitor capture NETGUARD_CAP limit packets {count}\n"
            f"monitor capture NETGUARD_CAP start\n"
            f"! After capture:\n"
            f"monitor capture NETGUARD_CAP export flash:netguard-capture.pcap"
        )
    elif v == "fortinet":
        vendor_command = f"diagnose sniffer packet {safe_iface} '{bpf_filter or 'none'}' 6 {count} l"
    elif v == "paloalto":
        vendor_command = (
            "debug dataplane packet-diag set capture stage receive file netguard-rx.pcap\n"
            "debug dataplane packet-diag set capture on"
        )
    else:
        filter_tail = f" '{bpf_filter}'" if bpf_filter else ""
        vendor_command = f"tcpdump -i {safe_iface} -c {count} -w /tmp/netguard-capture.pcap{filter_tail}"

    return {
        "display_filter": display_filter,
        "bpf_filter": bpf_filter,
        "vendor_command": vendor_command,
        "span_command": f"tshark -i {settings.WIRESHARK_CAPTURE_INTERFACE} -c {count} -w /captures/span-capture.pcapng"
        + (f" -f '{bpf_filter}'" if bpf_filter else ""),
        "wireshark_url": settings.WIRESHARK_PUBLIC_URL if settings.WIRESHARK_ENABLED else None,
        "shared_volume_dir": "/captures",
    }


def check_wireshark_status(tenant_id: str | None = None) -> dict:
    """Check whether the companion `wireshark` web-UI container is reachable."""
    captures = list_captures(tenant_id=tenant_id)
    if not settings.WIRESHARK_ENABLED:
        return {
            "enabled": False,
            "reachable": False,
            "wireshark_url": None,
            "shared_volume_dir": "/captures",
            "capture_count": len(captures),
            "gns3_enabled": settings.GNS3_ENABLED,
            "hint": "Download .pcap/.pcapng traces to open them in your local Wireshark.",
        }

    reachable = False
    try:
        resp = httpx.get(settings.WIRESHARK_INTERNAL_URL, timeout=2.0, follow_redirects=False)
        reachable = resp.status_code in (200, 301, 302, 401)
    except httpx.HTTPError:
        reachable = False

    return {
        "enabled": True,
        "reachable": reachable,
        "wireshark_url": settings.WIRESHARK_PUBLIC_URL,
        "shared_volume_dir": "/captures",
        "capture_count": len(captures),
        "gns3_enabled": settings.GNS3_ENABLED,
        "hint": None if reachable else "Start Wireshark with: docker compose --profile capture up -d wireshark",
    }


def _safe_filename_stem(label: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", (label or "capture").strip()).strip("-.")
    return slug[:60] or "capture"


def save_capture_bytes(
    data: bytes,
    *,
    original_filename: str,
    source: str,
    created_by: str,
    tenant_id: str | None = None,
    device_id: str | None = None,
    device_hostname: str | None = None,
    peer_device_id: str | None = None,
    peer_hostname: str | None = None,
    interface_name: str | None = None,
    peer_interface: str | None = None,
    display_filter: str | None = None,
    bpf_filter: str | None = None,
    notes: str | None = None,
) -> dict:
    """Persist validated PCAP/PCAPNG bytes and metadata sidecar."""
    if not data:
        raise CaptureError("Capture file is empty.")
    if len(data) > settings.CAPTURE_MAX_FILE_BYTES:
        mb = settings.CAPTURE_MAX_FILE_BYTES // (1024 * 1024)
        raise CaptureError(f"Capture exceeds the maximum allowed size of {mb} MB.")

    fmt = detect_capture_format(data)
    if fmt is None:
        raise CaptureError("File is not a valid PCAP or PCAPNG capture.")

    capture_id = str(uuid.uuid4())
    ext = ".pcapng" if fmt == "pcapng" else ".pcap"
    stem = _safe_filename_stem(Path(original_filename).stem or device_hostname or "capture")
    stored_filename = f"{stem}-{capture_id[:8]}{ext}"
    file_path = _storage_dir() / stored_filename
    file_path.write_bytes(data)
    try:
        # Ensure the companion Wireshark container (different UID) can read the file.
        os.chmod(file_path, 0o644)
    except OSError:
        pass

    summary = parse_capture_summary(file_path, max_packets=settings.CAPTURE_MAX_PACKETS)
    meta = {
        "id": capture_id,
        "stored_filename": stored_filename,
        "original_filename": Path(original_filename).name[:120],
        "wireshark_path": f"/captures/{stored_filename}",
        "wireshark_url": settings.WIRESHARK_PUBLIC_URL if settings.WIRESHARK_ENABLED else None,
        "source": source,
        "format": fmt,
        "size_bytes": len(data),
        "packet_count": summary["packet_count"],
        "byte_count": summary["byte_count"],
        "duration_seconds": summary["duration_seconds"],
        "tenant_id": tenant_id,
        "device_id": device_id,
        "device_hostname": device_hostname,
        "peer_device_id": peer_device_id,
        "peer_hostname": peer_hostname,
        "interface_name": interface_name,
        "peer_interface": peer_interface,
        "display_filter": display_filter,
        "bpf_filter": bpf_filter,
        "notes": notes,
        "created_by": created_by,
        "created_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    }
    _meta_path(capture_id).write_text(json.dumps(meta, indent=2), encoding="utf-8")
    prune_expired_captures()
    return {**meta, "summary": summary}


def list_captures(
    *,
    tenant_id: str | None = None,
    device_id: str | None = None,
    peer_device_id: str | None = None,
    interface_name: str | None = None,
) -> list[dict]:
    items: list[dict] = []
    for meta_file in _storage_dir().glob("*.json"):
        try:
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if tenant_id is not None and meta.get("tenant_id") not in (None, tenant_id):
            continue
        if device_id:
            if peer_device_id:
                pair = {meta.get("device_id"), meta.get("peer_device_id")}
                if pair != {device_id, peer_device_id}:
                    continue
            elif meta.get("device_id") != device_id and meta.get("peer_device_id") != device_id:
                continue
        if interface_name:
            iface_l = interface_name.strip().lower()
            if (meta.get("interface_name") or "").lower() != iface_l and (meta.get("peer_interface") or "").lower() != iface_l:
                continue
        items.append(meta)
    items.sort(key=lambda m: m.get("created_at") or "", reverse=True)
    return items


def get_capture_meta(capture_id: str, *, tenant_id: str | None = None) -> dict:
    meta_file = _meta_path(capture_id)
    if not meta_file.exists():
        raise CaptureError("Capture not found.")
    meta = json.loads(meta_file.read_text(encoding="utf-8"))
    if tenant_id is not None and meta.get("tenant_id") not in (None, tenant_id):
        raise CaptureError("Capture not found.")
    return meta


def get_capture_file_path(meta: dict) -> Path:
    filename = Path(meta.get("stored_filename") or "").name
    path = (_storage_dir() / filename).resolve()
    if path.parent != _storage_dir() or not path.exists():
        raise CaptureError("Capture file is missing on disk.")
    return path


def delete_capture(capture_id: str, *, tenant_id: str | None = None) -> dict:
    meta = get_capture_meta(capture_id, tenant_id=tenant_id)
    filename = Path(meta.get("stored_filename") or "").name
    file_path = (_storage_dir() / filename).resolve()
    if file_path.parent == _storage_dir() and file_path.exists():
        file_path.unlink(missing_ok=True)
    _meta_path(capture_id).unlink(missing_ok=True)
    return meta


def prune_expired_captures() -> int:
    retention_days = max(1, int(settings.CAPTURE_RETENTION_DAYS))
    cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=retention_days)
    removed = 0
    for meta_file in _storage_dir().glob("*.json"):
        try:
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
            created_raw = meta.get("created_at")
            if not created_raw:
                continue
            created = datetime.datetime.fromisoformat(created_raw)
            if created.tzinfo is None:
                created = created.replace(tzinfo=datetime.timezone.utc)
            if created < cutoff:
                filename = Path(meta.get("stored_filename") or "").name
                file_path = (_storage_dir() / filename).resolve()
                if file_path.parent == _storage_dir():
                    file_path.unlink(missing_ok=True)
                meta_file.unlink(missing_ok=True)
                removed += 1
        except (OSError, ValueError):
            continue
    return removed


def capture_gns3_link(
    *,
    project_id: str,
    source_node_id: str,
    target_node_id: str | None,
    duration_seconds: int,
    device_id: str | None,
    device_hostname: str | None,
    peer_device_id: str | None,
    peer_hostname: str | None,
    interface_name: str | None,
    peer_interface: str | None,
    display_filter: str | None,
    bpf_filter: str | None,
    created_by: str,
    tenant_id: str | None,
) -> dict:
    """Capture packets on a GNS3 virtual link and persist the resulting PCAP."""
    if not settings.GNS3_ENABLED:
        raise CaptureError("GNS3 integration is disabled (GNS3_ENABLED=false).")
    links = gns3_service.list_links(project_id)
    matched_link_id: str | None = None
    for link in links:
        nodes = link.get("nodes") or []
        node_ids = {str(n.get("node_id") or "") for n in nodes}
        if target_node_id:
            if {source_node_id, target_node_id}.issubset(node_ids):
                matched_link_id = str(link.get("link_id") or "")
                break
        elif source_node_id in node_ids:
            if interface_name:
                labels = [str((n.get("label") or {}).get("text") or "").lower() for n in nodes if str(n.get("node_id") or "") == source_node_id]
                if not any(interface_name.lower() in lbl for lbl in labels):
                    continue
            matched_link_id = str(link.get("link_id") or "")
            break

    if not matched_link_id:
        raise CaptureError("No matching GNS3 link was found for the selected endpoints/interface.")

    bounded_duration = max(1, min(int(duration_seconds), settings.CAPTURE_MAX_DURATION_SECONDS))
    cap_name = f"netguard-{_safe_filename_stem(device_hostname or 'link')}-{int(time.time())}.pcap"
    gns3_service.start_link_capture(project_id, matched_link_id, capture_file_name=cap_name)
    try:
        time.sleep(bounded_duration)
    finally:
        try:
            gns3_service.stop_link_capture(project_id, matched_link_id)
        except gns3_service.GNS3Error:
            pass

    raw_bytes = gns3_service.download_link_capture(
        project_id,
        matched_link_id,
        max_bytes=settings.CAPTURE_MAX_FILE_BYTES,
    )
    return save_capture_bytes(
        raw_bytes,
        original_filename=cap_name,
        source="gns3_link",
        created_by=created_by,
        tenant_id=tenant_id,
        device_id=device_id,
        device_hostname=device_hostname,
        peer_device_id=peer_device_id,
        peer_hostname=peer_hostname,
        interface_name=interface_name,
        peer_interface=peer_interface,
        display_filter=display_filter,
        bpf_filter=bpf_filter,
        notes=f"GNS3 link {matched_link_id} ({bounded_duration}s capture)",
    )
