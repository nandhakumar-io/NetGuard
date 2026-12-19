"""Fleet-wide configuration search ("grep across all devices").

Answers questions like "which devices still have telnet enabled" or
"find every device with this ACL line" without opening each device's
Configuration tab one at a time. Built directly on the existing
ConfigSnapshot table -- each device's most recent snapshot is decrypted
in memory and scanned line-by-line; nothing new is persisted, so this
needed no migration.

Deliberately NOT a database LIKE/full-text-index query: running configs
are stored encrypted (ConfigSnapshot.running_config_encrypted), so any
SQL-level search would have to run against ciphertext, which can't match
anything meaningful. Decrypting per-device at search time is the only
correct option given the current storage model. For a fleet in the
hundreds of devices this is still sub-second; if that ever stops being
true, the fix is a background job that maintains a separate searchable
(plaintext or hashed-token) index, not changing this endpoint's contract.
"""
import re
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.deps import get_current_user
from app.models.device import Device
from app.models.snapshot import ConfigSnapshot
from app.services import snapshot_service

router = APIRouter(prefix="/config-search", tags=["configuration-search"])

MAX_MATCHES_PER_DEVICE = 25
MAX_QUERY_LENGTH = 200
MAX_BLOCK_LINES = 300
CONTEXT_CHARS = 0  # whole matched line is already the context; kept as a knob for later

_XML_OPEN_RE = re.compile(r"^\s*<([A-Za-z_][\w:.-]*)(?:\s[^<>]*)?>\s*(?:<!--.*?-->\s*)?$")
_XML_CLOSE_RE = re.compile(r"^\s*</([A-Za-z_][\w:.-]*)\s*>\s*$")


def _xml_open_tag(line: str) -> str | None:
    stripped = line.strip()
    if not stripped or stripped.startswith(("<?", "<!", "</")) or stripped.endswith("/>"):
        return None
    m = _XML_OPEN_RE.match(line)
    if not m:
        return None
    tag = m.group(1)
    if f"</{tag}>" in stripped:
        return None
    return tag


def _xml_close_tag(line: str) -> str | None:
    m = _XML_CLOSE_RE.match(line)
    return m.group(1) if m else None


def _detect_xml_block(lines: list[str], idx: int, max_block_lines: int) -> tuple[int, int] | None:
    total = len(lines)
    open_tag = _xml_open_tag(lines[idx])
    if open_tag:
        depth = 0
        limit = min(total, idx + max_block_lines)
        for j in range(idx, limit):
            if _xml_open_tag(lines[j]) == open_tag:
                depth += 1
            elif _xml_close_tag(lines[j]) == open_tag:
                depth -= 1
                if depth == 0:
                    return (idx + 1, j + 1) if j > idx else None
        return None

    close_tag = _xml_close_tag(lines[idx])
    if close_tag:
        depth = 0
        floor = max(-1, idx - max_block_lines)
        for j in range(idx, floor, -1):
            if _xml_close_tag(lines[j]) == close_tag:
                depth += 1
            elif _xml_open_tag(lines[j]) == close_tag:
                depth -= 1
                if depth == 0:
                    return (j + 1, idx + 1) if idx > j else None
        return None

    # Line is inside an XML element (e.g. <community>public</community> inside <snmp>)
    closed_counts: dict[str, int] = {}
    floor = max(-1, idx - max_block_lines)
    for j in range(idx - 1, floor, -1):
        c_tag = _xml_close_tag(lines[j])
        if c_tag:
            closed_counts[c_tag] = closed_counts.get(c_tag, 0) + 1
            continue
        o_tag = _xml_open_tag(lines[j])
        if o_tag:
            if closed_counts.get(o_tag, 0) > 0:
                closed_counts[o_tag] -= 1
            else:
                res = _detect_xml_block(lines, j, max_block_lines)
                if res and res[0] <= idx + 1 <= res[1]:
                    return res
    return None


def _detect_brace_block(lines: list[str], idx: int, max_block_lines: int) -> tuple[int, int] | None:
    total = len(lines)
    cur = lines[idx]
    delta = cur.count("{") - cur.count("}")
    if delta > 0:
        depth = 0
        limit = min(total, idx + max_block_lines)
        for j in range(idx, limit):
            depth += lines[j].count("{") - lines[j].count("}")
            if depth <= 0:
                return (idx + 1, j + 1) if j > idx else None
        return None

    if delta < 0:
        depth = 0
        floor = max(-1, idx - max_block_lines)
        for j in range(idx, floor, -1):
            depth += lines[j].count("}") - lines[j].count("{")
            if depth <= 0:
                return (j + 1, idx + 1) if idx > j else None
        return None

    # Check if inside an enclosing { ... } block
    balance = 0
    floor = max(-1, idx - max_block_lines)
    for j in range(idx - 1, floor, -1):
        balance += lines[j].count("{") - lines[j].count("}")
        if balance > 0:
            res = _detect_brace_block(lines, j, max_block_lines)
            if res and res[0] <= idx + 1 <= res[1]:
                return res
    return None


def _detect_indent_block(lines: list[str], idx: int, max_block_lines: int) -> tuple[int, int] | None:
    total = len(lines)
    raw = lines[idx]
    stripped = raw.strip()
    if not stripped or stripped == "!":
        return None
    indent = len(raw) - len(raw.lstrip(" \t"))

    start = idx
    if indent > 0:
        found_parent = None
        floor = max(-1, idx - max_block_lines)
        for j in range(idx - 1, floor, -1):
            s = lines[j].strip()
            if not s or s == "!":
                continue
            j_indent = len(lines[j]) - len(lines[j].lstrip(" \t"))
            if j_indent < indent:
                found_parent = (j, j_indent)
                break
        if found_parent is None:
            return None
        start, parent_indent = found_parent
    else:
        parent_indent = indent

    end = start
    limit = min(total, start + max_block_lines)
    for j in range(start + 1, limit):
        s = lines[j].strip()
        if not s:
            continue
        if s == "!":
            break
        j_indent = len(lines[j]) - len(lines[j].lstrip(" \t"))
        if j_indent <= parent_indent:
            break
        end = j

    if end > start:
        return (start + 1, end + 1)
    return None


def _detect_block_range(lines: list[str], line_no: int, max_block_lines: int = MAX_BLOCK_LINES) -> tuple[int, int] | None:
    """Return 1-indexed (start_line, end_line) for the enclosing XML, curly-brace,
    or indented config block around `line_no`, or None if standalone / oversized.
    """
    idx = line_no - 1
    if idx < 0 or idx >= len(lines):
        return None
    return (
        _detect_xml_block(lines, idx, max_block_lines)
        or _detect_brace_block(lines, idx, max_block_lines)
        or _detect_indent_block(lines, idx, max_block_lines)
    )


class _DeviceMatch:
    __slots__ = ("device_id", "hostname", "ip_address", "matches", "total_match_count", "vendor")

    def __init__(self, device_id, hostname, ip_address, vendor):
        self.device_id = device_id
        self.hostname = hostname
        self.ip_address = ip_address
        self.vendor = vendor
        self.matches: list[dict] = []
        self.total_match_count = 0


@router.get("")
def search_configs(
    query: str = Query(..., min_length=1, max_length=MAX_QUERY_LENGTH, description="Text or regex to search for"),
    regex: bool = Query(False, description="Treat `query` as a regular expression instead of a plain substring"),
    case_sensitive: bool = Query(False),
    device_id: uuid.UUID | None = Query(None, description="Limit the search to one device"),
    limit_devices: int = Query(200, le=500, description="Stop after this many matching devices"),
    db: Session = Depends(get_db),
    _=Depends(get_current_user),
):
    """Searches every device's most recent running-config snapshot for
    `query`, returning one entry per device that has at least one match,
    with the matching line(s) and their line numbers.

    Devices with no snapshot on file yet (never backed up / never
    deployed to) are silently skipped rather than reported as
    zero-match -- there's nothing to search, which is different from
    "searched and found nothing".
    """
    try:
        pattern = re.compile(query if regex else re.escape(query), 0 if case_sensitive else re.IGNORECASE)
    except re.error as exc:
        raise HTTPException(status_code=400, detail=f"Invalid regular expression: {exc}")

    devices_q = db.query(Device)
    if device_id is not None:
        devices_q = devices_q.filter(Device.id == device_id)
    devices = devices_q.order_by(Device.hostname.asc()).all()

    # One query per device for its latest snapshot -- SQLAlchemy has no
    # portable "greatest-n-per-group" without a window function subquery,
    # and this endpoint is already O(devices) on the decrypt step, so a
    # second O(devices) trip for snapshot lookup doesn't change the
    # overall complexity. Fine at MSP fleet scale (hundreds, not tens of
    # thousands, of devices).
    results: list[_DeviceMatch] = []
    devices_searched = 0
    devices_with_no_snapshot = 0

    for device in devices:
        if len(results) >= limit_devices:
            break
        snapshot = (
            db.query(ConfigSnapshot)
            .filter(ConfigSnapshot.device_id == device.id)
            .order_by(ConfigSnapshot.created_at.desc())
            .first()
        )
        if snapshot is None:
            devices_with_no_snapshot += 1
            continue

        devices_searched += 1
        try:
            config_text = snapshot_service.decrypt_config(snapshot.running_config_encrypted)
        except Exception:
            # A corrupt/unreadable snapshot shouldn't take down the whole
            # fleet search -- skip it, same "best-effort" posture as the
            # rest of the config-reading endpoints in this app.
            continue

        device_match = _DeviceMatch(
            device_id=device.id,
            hostname=device.hostname,
            ip_address=device.ip_address,
            vendor=device.vendor.value if hasattr(device.vendor, "value") else str(device.vendor),
        )
        lines = config_text.splitlines()
        for line_no, line in enumerate(lines, start=1):
            if pattern.search(line):
                device_match.total_match_count += 1
                if len(device_match.matches) < MAX_MATCHES_PER_DEVICE:
                    block_range = _detect_block_range(lines, line_no)
                    device_match.matches.append({
                        "line_number": line_no,
                        "text": line.strip(),
                        "block_start": block_range[0] if block_range else None,
                        "block_end": block_range[1] if block_range else None,
                    })

        if device_match.matches:
            results.append(device_match)

    return {
        "query": query,
        "regex": regex,
        "devices_searched": devices_searched,
        "devices_with_no_snapshot": devices_with_no_snapshot,
        "devices_matched": len(results),
        "results": [
            {
                "device_id": str(r.device_id),
                "hostname": r.hostname,
                "ip_address": r.ip_address,
                "vendor": r.vendor,
                "total_match_count": r.total_match_count,
                "truncated": r.total_match_count > len(r.matches),
                "matches": r.matches,
            }
            for r in results
        ],
    }


@router.get("/{device_id}/config")
def get_searchable_device_config(
    device_id: uuid.UUID,
    db: Session = Depends(get_db),
    _=Depends(get_current_user),
):
    """Returns the decrypted lines of the device's most recent ConfigSnapshot
    so Config Search can expand enclosing blocks or display the full config
    with exact line-number alignment to search results.
    """
    device = db.get(Device, device_id)
    if device is None:
        raise HTTPException(status_code=404, detail="Device not found")

    snapshot = (
        db.query(ConfigSnapshot)
        .filter(ConfigSnapshot.device_id == device.id)
        .order_by(ConfigSnapshot.created_at.desc())
        .first()
    )
    if snapshot is None:
        raise HTTPException(status_code=404, detail="No configuration snapshot on file for this device")

    try:
        config_text = snapshot_service.decrypt_config(snapshot.running_config_encrypted)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Failed to decrypt configuration snapshot: {exc}")

    lines = config_text.splitlines()
    return {
        "device_id": str(device.id),
        "hostname": device.hostname,
        "ip_address": device.ip_address,
        "vendor": device.vendor.value if hasattr(device.vendor, "value") else str(device.vendor),
        "snapshot_id": str(snapshot.id),
        "captured_at": snapshot.created_at.isoformat() if snapshot.created_at else None,
        "total_lines": len(lines),
        "lines": lines,
    }
