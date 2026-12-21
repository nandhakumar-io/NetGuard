"""Excel (.xlsx) template generation & bulk import for Devices, Groups, and IPAM.

Uses openpyxl with read-only / data-only parsing and strict size/row caps so
uploaded spreadsheets cannot exhaust memory or execute formulas.
"""
from __future__ import annotations

import io
import ipaddress
import json
from typing import Any

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from sqlalchemy.orm import Session

from app.models.device import Device, DeviceLifecycleState, DeviceVendor
from app.models.device_group import DeviceGroup
from app.models.subnet import IPAddressState, IPReservation, Subnet

MAX_XLSX_BYTES = 5 * 1024 * 1024  # 5 MiB upload cap
MAX_XLSX_ROWS = 5000

_HEADER_FILL = PatternFill(start_color="0F2744", end_color="0F2744", fill_type="solid")
_HEADER_FONT = Font(color="FFFFFF", bold=True, size=11)
_TITLE_FONT = Font(color="0F2744", bold=True, size=13)


def _style_sheet(ws, headers: list[str], examples: list[list[Any]]) -> None:
    ws.append(headers)
    for col_idx, header in enumerate(headers, start=1):
        cell = ws.cell(row=1, column=col_idx)
        cell.fill = _HEADER_FILL
        cell.font = _HEADER_FONT
        cell.alignment = Alignment(horizontal="left", vertical="center")
        ws.column_dimensions[get_column_letter(col_idx)].width = max(16, min(36, len(header) + 6))
    for row in examples:
        ws.append(row)
    ws.freeze_panes = "A2"


def _add_instructions_sheet(wb: Workbook, title: str, notes: list[tuple[str, str]]) -> None:
    ws = wb.create_sheet("Instructions")
    ws["A1"] = title
    ws["A1"].font = _TITLE_FONT
    ws.append([])
    ws.append(["Field / Rule", "Description"])
    ws.cell(row=3, column=1).fill = _HEADER_FILL
    ws.cell(row=3, column=1).font = _HEADER_FONT
    ws.cell(row=3, column=2).fill = _HEADER_FILL
    ws.cell(row=3, column=2).font = _HEADER_FONT
    for field, desc in notes:
        ws.append([field, desc])
    ws.column_dimensions["A"].width = 28
    ws.column_dimensions["B"].width = 72


def _wb_to_bytes(wb: Workbook) -> bytes:
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _cell_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _load_sheet_rows(file_bytes: bytes, preferred_sheet: str) -> tuple[list[str], list[tuple[int, dict[str, Any]]]]:
    if len(file_bytes) > MAX_XLSX_BYTES:
        raise ValueError(f"Excel file too large (max {MAX_XLSX_BYTES // (1024 * 1024)} MB)")
    wb = load_workbook(io.BytesIO(file_bytes), read_only=True, data_only=True)
    try:
        sheet_name = preferred_sheet if preferred_sheet in wb.sheetnames else wb.sheetnames[0]
        ws = wb[sheet_name]
        rows_iter = ws.iter_rows(values_only=True)
        raw_headers = next(rows_iter, None)
        if not raw_headers:
            raise ValueError(f"Sheet '{sheet_name}' is empty")
        headers = [str(h).strip().lower() if h is not None else "" for h in raw_headers]
        parsed: list[tuple[int, dict[str, Any]]] = []
        for idx, values in enumerate(rows_iter, start=2):
            if idx - 1 > MAX_XLSX_ROWS:
                raise ValueError(f"Sheet '{sheet_name}' exceeds max {MAX_XLSX_ROWS} rows")
            if not values or all(v is None or str(v).strip() == "" for v in values):
                continue
            row = {headers[i]: values[i] if i < len(values) else None for i in range(len(headers)) if headers[i]}
            parsed.append((idx, row))
        return headers, parsed
    finally:
        wb.close()


# ---------------------------------------------------------------------------
# Templates
# ---------------------------------------------------------------------------


def build_devices_template_xlsx() -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "Devices"
    headers = [
        "hostname",
        "ip_address",
        "vendor",
        "group",
        "site",
        "device_type",
        "device_role",
        "lifecycle_state",
        "block",
        "data_center",
        "rack",
        "rack_position",
        "platform",
        "model",
        "serial_number",
        "os_version",
        "tags",
    ]
    examples = [
        [
            "core-sw-01",
            "10.10.0.10",
            "juniper",
            "Core Switches",
            "HQ",
            "switch",
            "core",
            "production",
            "Block A",
            "DC1",
            "R01",
            42,
            "junos",
            "EX4300-48P",
            "SN12345678",
            "21.4R3",
            "core;uplink",
        ],
        [
            "access-sw-01",
            "10.10.1.11",
            "cisco",
            "Access Switches",
            "HQ",
            "switch",
            "access",
            "production",
            "Block A",
            "DC1",
            "R02",
            24,
            "ios",
            "C9200L-48P",
            "FCW2345A001",
            "17.9.4",
            "floor1;poe",
        ],
    ]
    _style_sheet(ws, headers, examples)
    _add_instructions_sheet(
        wb,
        "NetGuard Devices Import Template",
        [
            ("hostname (required)", "Unique device hostname. Existing hostnames are updated in place."),
            ("ip_address (required for new)", "Management IPv4/IPv6 address (e.g. 10.10.0.10)."),
            ("vendor", f"Allowed: {', '.join(v.value for v in DeviceVendor)}"),
            ("group", "Optional group name. If the group does not exist yet, it is created automatically."),
            ("lifecycle_state", f"Allowed: {', '.join(s.value for s in DeviceLifecycleState)}"),
            ("rack_position", "Optional integer rack unit (U) position."),
            ("tags", "Optional semicolon-separated tags (e.g. core;uplink;floor1)."),
            ("Credentials", "Credentials are NOT imported via Excel for security. Configure SSH/SNMP in the UI."),
        ],
    )
    return _wb_to_bytes(wb)


def build_groups_template_xlsx() -> bytes:
    wb = Workbook()
    # Sheet 1: Physical Hierarchy (Org/Site -> Block -> Data Center -> Rack -> Switch)
    ws_hier = wb.active
    ws_hier.title = "Hierarchy"
    _style_sheet(
        ws_hier,
        [
            "site",
            "block",
            "data_center",
            "rack",
            "rack_position",
            "device_hostname",
            "ip_address",
            "vendor",
            "device_role",
            "group_name",
        ],
        [
            ["HQ Campus", "Block A", "DC1", "R01", 42, "core-sw-01", "10.10.0.10", "juniper", "core", "Core Switches"],
            ["HQ Campus", "Block A", "DC1", "R01", 38, "dist-sw-01", "10.10.0.11", "juniper", "distribution", "Core Switches"],
            ["HQ Campus", "Block B", "IDF-1", "R02", 24, "access-sw-01", "10.10.1.11", "cisco", "access", "Floor 1 Access"],
        ],
    )
    # Sheet 2: Logical Groups (independent of physical rack layout)
    ws_grp = wb.create_sheet("Groups")
    _style_sheet(
        ws_grp,
        ["name", "description", "parent_group", "device_hostnames"],
        [
            ["Core Switches", "Primary campus & DC core switches", "", "core-sw-01;dist-sw-01"],
            ["Floor 1 Access", "Edge access switches on Floor 1", "Core Switches", "access-sw-01"],
        ],
    )
    _add_instructions_sheet(
        wb,
        "NetGuard Hierarchy & Groups Import Template",
        [
            ("Hierarchy sheet", "Define your physical placement: Site/Org → Block → Data Center → Rack → U-Position → Switch."),
            ("Hierarchy.device_hostname", "Existing switch is updated & moved into the specified rack/group. New switch is created if ip_address is provided."),
            ("Hierarchy.rack_position", "Optional rack unit (U) integer (e.g. 42)."),
            ("Hierarchy.vendor", f"Optional for existing devices. Allowed: {', '.join(v.value for v in DeviceVendor)}"),
            ("Hierarchy.group_name", "Optional logical group name. Created automatically if it does not exist yet."),
            ("Groups sheet (optional)", "Define extra logical groups (name, description, parent_group, semicolon-separated device_hostnames)."),
            ("Tip", "Delete example rows or replace them with your real topology before uploading."),
        ],
    )
    return _wb_to_bytes(wb)


def build_ipam_template_xlsx() -> bytes:
    wb = Workbook()
    ws_sub = wb.active
    ws_sub.title = "Subnets"
    _style_sheet(
        ws_sub,
        ["cidr", "name", "site", "vlan_id", "description"],
        [
            ["10.10.0.0/24", "Management VLAN", "HQ", 10, "Out-of-band switch management network"],
            ["10.10.10.0/24", "User LAN Floor 1", "HQ", 100, "Workstations and VoIP phones"],
        ],
    )
    ws_res = wb.create_sheet("Reservations")
    _style_sheet(
        ws_res,
        ["subnet_cidr", "ip_address", "state", "note"],
        [
            ["10.10.0.0/24", "10.10.0.1", "gateway", "Core L3 gateway"],
            ["10.10.0.0/24", "10.10.0.250", "reserved", "Reserved VIP for NetGuard"],
        ],
    )
    _add_instructions_sheet(
        wb,
        "NetGuard IPAM Import Template",
        [
            ("Subnets.cidr (required)", "Valid IPv4/IPv6 CIDR (e.g. 10.10.0.0/24). Existing CIDRs are updated."),
            ("Subnets.vlan_id", "Optional integer VLAN ID (1-4094)."),
            ("Reservations sheet (optional)", "Optional tab to reserve/label individual IPs inside imported or existing subnets."),
            ("Reservations.state", "Allowed: reserved, gateway, dhcp_pool (defaults to reserved)."),
            ("Overwrite behavior", "Delete the example rows or replace them with your own data before uploading."),
        ],
    )
    return _wb_to_bytes(wb)


# ---------------------------------------------------------------------------
# Importers
# ---------------------------------------------------------------------------


def import_devices_xlsx(db: Session, file_bytes: bytes) -> dict:
    headers, rows = _load_sheet_rows(file_bytes, "Devices")
    if "hostname" not in headers:
        raise ValueError("Excel sheet must include a 'hostname' column")

    created: list[str] = []
    updated: list[str] = []
    groups_created: list[str] = []
    errors: list[dict] = []

    existing_by_hostname = {d.hostname: d for d in db.query(Device).all()}
    groups_by_name = {g.name.lower(): g for g in db.query(DeviceGroup).all()}

    for row_num, row in rows:
        hostname = _cell_str(row.get("hostname"))
        if not hostname:
            errors.append({"row": row_num, "key": None, "error": "hostname is required"})
            continue
        try:
            vendor_raw = _cell_str(row.get("vendor"))
            vendor = DeviceVendor(vendor_raw.lower()) if vendor_raw else None
            lifecycle_raw = _cell_str(row.get("lifecycle_state"))
            lifecycle = DeviceLifecycleState(lifecycle_raw.lower()) if lifecycle_raw else None
            rack_pos_raw = _cell_str(row.get("rack_position"))
            rack_pos = int(float(rack_pos_raw)) if rack_pos_raw else None
            tags_raw = _cell_str(row.get("tags"))
            tags_json = json.dumps([t.strip() for t in tags_raw.replace(",", ";").split(";") if t.strip()]) if tags_raw else None

            group_name = _cell_str(row.get("group"))
            group_id = None
            if group_name:
                grp = groups_by_name.get(group_name.lower())
                if grp is None:
                    grp = DeviceGroup(name=group_name, group_type="static", is_dynamic=False)
                    db.add(grp)
                    db.flush()
                    groups_by_name[group_name.lower()] = grp
                    groups_created.append(group_name)
                group_id = grp.id

            device = existing_by_hostname.get(hostname)
            ip_val = _cell_str(row.get("ip_address"))
            if device is None:
                if not ip_val:
                    raise ValueError("ip_address is required when creating a new device")
                ipaddress.ip_address(ip_val)
                device = Device(
                    hostname=hostname,
                    ip_address=ip_val,
                    vendor=vendor or DeviceVendor.CISCO,
                    site=_cell_str(row.get("site")),
                    device_type=_cell_str(row.get("device_type")),
                    device_role=_cell_str(row.get("device_role")),
                    lifecycle_state=lifecycle or DeviceLifecycleState.PRODUCTION,
                    block=_cell_str(row.get("block")),
                    data_center=_cell_str(row.get("data_center")),
                    rack=_cell_str(row.get("rack")),
                    rack_position=rack_pos,
                    platform=_cell_str(row.get("platform")),
                    model=_cell_str(row.get("model")),
                    serial_number=_cell_str(row.get("serial_number")),
                    os_version=_cell_str(row.get("os_version")),
                    tags=tags_json,
                    group_id=group_id,
                )
                db.add(device)
                db.flush()
                existing_by_hostname[hostname] = device
                created.append(hostname)
            else:
                if ip_val:
                    ipaddress.ip_address(ip_val)
                    device.ip_address = ip_val
                if vendor is not None:
                    device.vendor = vendor
                if lifecycle is not None:
                    device.lifecycle_state = lifecycle
                for field in (
                    "site",
                    "device_type",
                    "device_role",
                    "block",
                    "data_center",
                    "rack",
                    "platform",
                    "model",
                    "serial_number",
                    "os_version",
                ):
                    val = _cell_str(row.get(field))
                    if val is not None:
                        setattr(device, field, val)
                if rack_pos is not None:
                    device.rack_position = rack_pos
                if tags_json is not None:
                    device.tags = tags_json
                if group_id is not None:
                    device.group_id = group_id
                updated.append(hostname)
        except Exception as exc:  # noqa: BLE001
            errors.append({"row": row_num, "key": hostname, "error": str(exc)})

    db.commit()
    return {
        "total_rows": len(rows),
        "created": created,
        "updated": updated,
        "groups_created": groups_created,
        "errors": errors,
    }


def import_groups_xlsx(db: Session, file_bytes: bytes) -> dict:
    if len(file_bytes) > MAX_XLSX_BYTES:
        raise ValueError(f"Excel file too large (max {MAX_XLSX_BYTES // (1024 * 1024)} MB)")
    wb_check = load_workbook(io.BytesIO(file_bytes), read_only=True, data_only=True)
    sheet_names = list(wb_check.sheetnames)
    wb_check.close()

    has_hierarchy = "Hierarchy" in sheet_names
    has_groups = "Groups" in sheet_names
    if not has_hierarchy and not has_groups:
        # Fallback to first sheet if user renamed it
        has_groups = True

    created: list[str] = []
    updated: list[str] = []
    assigned_devices = 0
    total_rows = 0
    errors: list[dict] = []

    groups_by_name = {g.name.lower(): g for g in db.query(DeviceGroup).all()}
    devices_by_hostname = {d.hostname.lower(): d for d in db.query(Device).all()}

    def _get_or_create_group(gname: str) -> DeviceGroup:
        grp = groups_by_name.get(gname.lower())
        if grp is None:
            grp = DeviceGroup(name=gname, group_type="static", is_dynamic=False)
            db.add(grp)
            db.flush()
            groups_by_name[gname.lower()] = grp
            created.append(f"group:{gname}")
        return grp

    # 1. Process Hierarchy sheet (Org/Site -> Block -> DC -> Rack -> Switch)
    if has_hierarchy:
        h_headers, h_rows = _load_sheet_rows(file_bytes, "Hierarchy")
        total_rows += len(h_rows)
        if "device_hostname" in h_headers or "hostname" in h_headers:
            for row_num, row in h_rows:
                hostname = _cell_str(row.get("device_hostname")) or _cell_str(row.get("hostname"))
                if not hostname:
                    continue
                try:
                    site = _cell_str(row.get("site")) or _cell_str(row.get("org"))
                    block = _cell_str(row.get("block"))
                    data_center = _cell_str(row.get("data_center")) or _cell_str(row.get("dc"))
                    rack = _cell_str(row.get("rack"))
                    rack_pos_raw = _cell_str(row.get("rack_position"))
                    rack_pos = int(float(rack_pos_raw)) if rack_pos_raw else None
                    role = _cell_str(row.get("device_role")) or _cell_str(row.get("role"))
                    vendor_raw = _cell_str(row.get("vendor"))
                    vendor = DeviceVendor(vendor_raw.lower()) if vendor_raw else None
                    group_name = _cell_str(row.get("group_name")) or _cell_str(row.get("group"))
                    grp_id = _get_or_create_group(group_name).id if group_name else None

                    dev = devices_by_hostname.get(hostname.lower())
                    ip_val = _cell_str(row.get("ip_address"))
                    if dev is None:
                        if not ip_val:
                            raise ValueError("ip_address is required to create a new switch")
                        ipaddress.ip_address(ip_val)
                        dev = Device(
                            hostname=hostname,
                            ip_address=ip_val,
                            vendor=vendor or DeviceVendor.CISCO,
                            site=site,
                            block=block,
                            data_center=data_center,
                            rack=rack,
                            rack_position=rack_pos,
                            device_role=role,
                            group_id=grp_id,
                            lifecycle_state=DeviceLifecycleState.PRODUCTION,
                        )
                        db.add(dev)
                        db.flush()
                        devices_by_hostname[hostname.lower()] = dev
                        created.append(f"device:{hostname}")
                        assigned_devices += 1
                    else:
                        if ip_val:
                            ipaddress.ip_address(ip_val)
                            dev.ip_address = ip_val
                        if vendor is not None:
                            dev.vendor = vendor
                        if site is not None:
                            dev.site = site
                        if block is not None:
                            dev.block = block
                        if data_center is not None:
                            dev.data_center = data_center
                        if rack is not None:
                            dev.rack = rack
                        if rack_pos is not None:
                            dev.rack_position = rack_pos
                        if role is not None:
                            dev.device_role = role
                        if grp_id is not None:
                            dev.group_id = grp_id
                        updated.append(f"device:{hostname}")
                        assigned_devices += 1
                except Exception as exc:  # noqa: BLE001
                    errors.append({"row": row_num, "key": f"Hierarchy:{hostname}", "error": str(exc)})

    # 2. Process Logical Groups sheet
    if has_groups:
        headers, rows = _load_sheet_rows(file_bytes, "Groups")
        total_rows += len(rows)
        if "name" not in headers and not has_hierarchy:
            raise ValueError("Excel sheet must include a 'Hierarchy' sheet or a 'Groups' sheet with a 'name' column")
        if "name" in headers:
            for row_num, row in rows:
                name = _cell_str(row.get("name"))
                if not name:
                    errors.append({"row": row_num, "key": None, "error": "name is required"})
                    continue
                try:
                    parent_name = _cell_str(row.get("parent_group"))
                    parent_id = None
                    if parent_name and parent_name.lower() != name.lower():
                        parent_id = _get_or_create_group(parent_name).id

                    grp = groups_by_name.get(name.lower())
                    if grp is None:
                        grp = DeviceGroup(
                            name=name,
                            description=_cell_str(row.get("description")),
                            group_type="static",
                            is_dynamic=False,
                            parent_group_id=parent_id,
                        )
                        db.add(grp)
                        db.flush()
                        groups_by_name[name.lower()] = grp
                        created.append(name)
                    else:
                        desc = _cell_str(row.get("description"))
                        if desc is not None:
                            grp.description = desc
                        if parent_id is not None:
                            grp.parent_group_id = parent_id
                        updated.append(name)

                    members_raw = _cell_str(row.get("device_hostnames"))
                    if members_raw:
                        missing_hosts = []
                        for host in [h.strip() for h in members_raw.replace(",", ";").split(";") if h.strip()]:
                            dev = devices_by_hostname.get(host.lower())
                            if dev is not None:
                                dev.group_id = grp.id
                                assigned_devices += 1
                            else:
                                missing_hosts.append(host)
                        if missing_hosts:
                            errors.append(
                                {
                                    "row": row_num,
                                    "key": name,
                                    "error": f"Unknown device hostname(s) skipped: {', '.join(missing_hosts)}",
                                }
                            )
                except Exception as exc:  # noqa: BLE001
                    errors.append({"row": row_num, "key": name, "error": str(exc)})

    db.commit()
    return {
        "total_rows": total_rows,
        "created": created,
        "updated": updated,
        "assigned_devices": assigned_devices,
        "errors": errors,
    }


def import_ipam_xlsx(db: Session, file_bytes: bytes) -> dict:
    headers, sub_rows = _load_sheet_rows(file_bytes, "Subnets")
    if "cidr" not in headers:
        raise ValueError("Subnets sheet must include a 'cidr' column")

    created: list[str] = []
    updated: list[str] = []
    reservations_upserted = 0
    errors: list[dict] = []

    subnets_by_cidr = {s.cidr: s for s in db.query(Subnet).all()}

    for row_num, row in sub_rows:
        raw_cidr = _cell_str(row.get("cidr"))
        if not raw_cidr:
            errors.append({"row": row_num, "key": None, "error": "cidr is required"})
            continue
        try:
            net = ipaddress.ip_network(raw_cidr, strict=False)
            cidr = str(net)
            vlan_raw = _cell_str(row.get("vlan_id"))
            vlan_id = int(float(vlan_raw)) if vlan_raw else None
            if vlan_id is not None and not (1 <= vlan_id <= 4094):
                raise ValueError("vlan_id must be between 1 and 4094")

            sub = subnets_by_cidr.get(cidr)
            if sub is None:
                sub = Subnet(
                    cidr=cidr,
                    name=_cell_str(row.get("name")),
                    site=_cell_str(row.get("site")),
                    vlan_id=vlan_id,
                    description=_cell_str(row.get("description")),
                )
                db.add(sub)
                db.flush()
                subnets_by_cidr[cidr] = sub
                created.append(cidr)
            else:
                for field in ("name", "site", "description"):
                    val = _cell_str(row.get(field))
                    if val is not None:
                        setattr(sub, field, val)
                if vlan_id is not None:
                    sub.vlan_id = vlan_id
                updated.append(cidr)
        except Exception as exc:  # noqa: BLE001
            errors.append({"row": row_num, "key": raw_cidr, "error": str(exc)})

    # Optional Reservations sheet
    wb_check = load_workbook(io.BytesIO(file_bytes), read_only=True, data_only=True)
    has_reservations = "Reservations" in wb_check.sheetnames
    wb_check.close()
    if has_reservations:
        res_headers, res_rows = _load_sheet_rows(file_bytes, "Reservations")
        if "subnet_cidr" in res_headers and "ip_address" in res_headers:
            allowed_states = {
                "reserved": IPAddressState.RESERVED,
                "gateway": IPAddressState.GATEWAY,
                "dhcp_pool": IPAddressState.DHCP_POOL,
            }
            for row_num, row in res_rows:
                raw_cidr = _cell_str(row.get("subnet_cidr"))
                ip_str = _cell_str(row.get("ip_address"))
                if not raw_cidr or not ip_str:
                    continue
                try:
                    net = ipaddress.ip_network(raw_cidr, strict=False)
                    addr = ipaddress.ip_address(ip_str)
                    if addr not in net:
                        raise ValueError(f"{ip_str} is not inside {net}")
                    sub = subnets_by_cidr.get(str(net))
                    if sub is None:
                        raise ValueError(f"Subnet {net} not found")
                    state_raw = (_cell_str(row.get("state")) or "reserved").lower()
                    state = allowed_states.get(state_raw)
                    if state is None:
                        raise ValueError(f"Invalid reservation state '{state_raw}'")
                    existing_res = (
                        db.query(IPReservation)
                        .filter(IPReservation.subnet_id == sub.id, IPReservation.ip_address == str(addr))
                        .first()
                    )
                    if existing_res is None:
                        db.add(
                            IPReservation(
                                subnet_id=sub.id,
                                ip_address=str(addr),
                                state=state,
                                note=_cell_str(row.get("note")),
                            )
                        )
                    else:
                        existing_res.state = state
                        note = _cell_str(row.get("note"))
                        if note is not None:
                            existing_res.note = note
                    reservations_upserted += 1
                except Exception as exc:  # noqa: BLE001
                    errors.append({"row": row_num, "key": f"Reservations:{ip_str}", "error": str(exc)})

    db.commit()
    return {
        "total_rows": len(sub_rows),
        "created": created,
        "updated": updated,
        "reservations_upserted": reservations_upserted,
        "errors": errors,
    }
