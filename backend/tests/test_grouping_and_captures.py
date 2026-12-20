"""Regression tests for physical grouping fixes and packet capture / Wireshark service."""
from __future__ import annotations

import socket
import struct
import uuid
from unittest.mock import patch

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api import devices as devices_api
from app.core.database import Base
from app.models.device import Device, DeviceVendor
from app.models.physical_location import PhysicalLocation
from app.models.tenant import Tenant
from app.schemas.device import DeviceCreate, DeviceRead, DeviceUpdate
from app.schemas.physical_location import (
    PhysicalLocationBlockCreate,
    PhysicalLocationRename,
)
from app.services import capture_service, device_csv_service


@pytest.fixture()
def db():
    engine = create_engine(
        "sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine)
    session = Session()
    yield session
    session.close()


def test_device_schemas_preserve_block():
    created = DeviceCreate(
        hostname="sw-1",
        ip_address="10.0.0.1",
        block="Campus-A",
        data_center="DC1",
        rack="R01",
    )
    assert created.block == "Campus-A"

    updated = DeviceUpdate(block="Campus-B", data_center="DC2", rack="R02")
    assert updated.model_dump(exclude_unset=True) == {
        "block": "Campus-B",
        "data_center": "DC2",
        "rack": "R02",
    }

    device = Device(
        id=uuid.uuid4(),
        hostname="sw-1",
        ip_address="10.0.0.1",
        vendor=DeviceVendor.JUNIPER,
        block="Campus-B",
        data_center="DC2",
        rack="R02",
    )
    read = DeviceRead.from_device(device)
    assert read.block == "Campus-B"


def test_csv_round_trips_block(db):
    dev = Device(
        hostname="core-1",
        ip_address="10.1.1.1",
        vendor=DeviceVendor.JUNIPER,
        block="North",
        data_center="DC-1",
        rack="Rack-A",
    )
    db.add(dev)
    db.commit()

    exported = device_csv_service.export_devices_csv([dev])
    assert "block" in exported.splitlines()[0].split(",")
    assert "North" in exported

    result = device_csv_service.import_devices_csv(
        db,
        "hostname,ip_address,vendor,block,data_center,rack\n"
        "core-2,10.1.1.2,juniper,South,DC-2,Rack-B\n",
    )
    assert result["created"] == ["core-2"]
    core2 = db.query(Device).filter(Device.hostname == "core-2").one()
    assert core2.block == "South"
    assert core2.data_center == "DC-2"
    assert core2.rack == "Rack-B"


@patch("app.api.devices.event_bus.publish_event")
def test_rename_and_delete_dc_under_unassigned_block(mock_pub, db):
    dev = Device(
        hostname="mech-distribution",
        ip_address="172.16.101.182",
        vendor=DeviceVendor.JUNIPER,
        block=None,
        data_center="SF",
        rack=None,
    )
    db.add(dev)
    db.commit()

    devices_api.rename_data_center(
        block="Unassigned",
        data_center="SF",
        payload=PhysicalLocationRename(name="SF-Main"),
        db=db,
        _=None,
    )
    db.refresh(dev)
    assert dev.block is None
    assert dev.data_center == "SF-Main"
    mock_pub.assert_called()

    devices_api.delete_data_center(block="Unassigned", data_center="SF-Main", db=db, _=None)
    db.refresh(dev)
    assert dev.data_center is None


@patch("app.api.devices.event_bus.publish_event")
def test_rename_block_collision_guard_and_blank_rejection(mock_pub, db):
    devices_api.create_block(PhysicalLocationBlockCreate(name="Alpha"), db=db, _=None)
    devices_api.create_block(PhysicalLocationBlockCreate(name="Beta"), db=db, _=None)

    with pytest.raises(HTTPException) as exc_dup:
        devices_api.rename_block(
            block="Alpha",
            payload=PhysicalLocationRename(name="Beta"),
            db=db,
            _=None,
        )
    assert exc_dup.value.status_code == 409
    assert db.query(PhysicalLocation).filter(PhysicalLocation.block == "Beta").count() == 1

    with pytest.raises(HTTPException) as exc_blank:
        devices_api.rename_block(
            block="Alpha",
            payload=PhysicalLocationRename(name="   "),
            db=db,
            _=None,
        )
    assert exc_blank.value.status_code == 422


@patch("app.api.devices.event_bus.publish_event")
def test_get_device_groups_sorts_unassigned_last_and_scopes_tenant(mock_pub, db):
    t1 = Tenant(id=uuid.uuid4(), name="T1", slug="t1")
    t2 = Tenant(id=uuid.uuid4(), name="T2", slug="t2")
    db.add_all([t1, t2])
    db.commit()

    db.add_all(
        [
            Device(hostname="d-unassigned", ip_address="10.0.0.1", vendor=DeviceVendor.JUNIPER, tenant_id=t1.id),
            Device(hostname="d-zeta", ip_address="10.0.0.2", vendor=DeviceVendor.JUNIPER, block="Zeta", data_center="DC1", rack="R1", tenant_id=t1.id),
            Device(hostname="d-other", ip_address="10.0.0.3", vendor=DeviceVendor.JUNIPER, block="OtherTenant", data_center="DC9", rack="R9", tenant_id=t2.id),
        ]
    )
    db.commit()

    summary_t1 = devices_api.get_device_groups(db=db, _=None, tenant_id=t1.id)
    assert [b["name"] for b in summary_t1] == ["Zeta", "Unassigned"]


def _eth_vlan_ipv4_tcp(src_ip: str, dst_ip: str, sport: int, dport: int, flags: int, vlan: int = 100) -> bytes:
    eth_hdr = b"\xaa\xbb\xcc\xdd\xee\xff\x11\x22\x33\x44\x55\x66" + struct.pack("!HHH", 0x8100, vlan, 0x0800)
    ip_hdr = struct.pack(
        "!BBHHHBBH4s4s",
        0x45, 0, 40, 1, 0, 64, 6, 0,
        socket.inet_aton(src_ip),
        socket.inet_aton(dst_ip),
    )
    tcp_hdr = struct.pack("!HHIIBBHHH", sport, dport, 1, 0, 0x50, flags, 65535, 0, 0)
    return eth_hdr + ip_hdr + tcp_hdr


def _eth_ipv4_udp(src_ip: str, dst_ip: str, sport: int, dport: int) -> bytes:
    eth_hdr = b"\xaa\xbb\xcc\xdd\xee\xff\x11\x22\x33\x44\x55\x66" + struct.pack("!H", 0x0800)
    ip_hdr = struct.pack(
        "!BBHHHBBH4s4s",
        0x45, 0, 28, 2, 0, 64, 17, 0,
        socket.inet_aton(src_ip),
        socket.inet_aton(dst_ip),
    )
    udp_hdr = struct.pack("!HHHH", sport, dport, 8, 0)
    return eth_hdr + ip_hdr + udp_hdr


def _eth_lldp() -> bytes:
    return b"\x01\x80\xc2\x00\x00\x0e\x11\x22\x33\x44\x55\x66" + struct.pack("!H", 0x88CC) + b"\x00\x00"


def _build_pcap(frames: list[tuple[int, int, bytes]]) -> bytes:
    out = [struct.pack("<IHHiIII", 0xA1B2C3D4, 2, 4, 0, 0, 65535, 1)]
    for sec, usec, frame in frames:
        out.append(struct.pack("<IIII", sec, usec, len(frame), len(frame)))
        out.append(frame)
    return b"".join(out)


def _build_pcapng(frame: bytes) -> bytes:
    # Section Header Block (little-endian)
    shb_body = struct.pack("<IHHiQ", 0x1A2B3C4D, 1, 0, 0, 0xFFFFFFFFFFFFFFFF)[:16]
    # Exact SHB layout: BOM(4) + major(2) + minor(2) + section_len(8)
    shb_body = struct.pack("<IHHq", 0x1A2B3C4D, 1, 0, -1)
    shb = struct.pack("<II", 0x0A0D0D0A, 12 + len(shb_body)) + shb_body + struct.pack("<I", 12 + len(shb_body))

    # Interface Description Block (Ethernet linktype=1)
    idb_body = struct.pack("<HHI", 1, 0, 65535)
    idb = struct.pack("<II", 0x00000001, 12 + len(idb_body)) + idb_body + struct.pack("<I", 12 + len(idb_body))

    # Enhanced Packet Block
    pad = (4 - (len(frame) % 4)) % 4
    epb_body = struct.pack("<IIIII", 0, 0, 1000, len(frame), len(frame)) + frame + (b"\x00" * pad)
    epb = struct.pack("<II", 0x00000006, 12 + len(epb_body)) + epb_body + struct.pack("<I", 12 + len(epb_body))
    return shb + idb + epb


def test_capture_service_pcap_pcapng_storage_and_filters(tmp_path, monkeypatch):
    monkeypatch.setattr(capture_service.settings, "CAPTURE_STORAGE_DIR", str(tmp_path))

    f1 = _eth_vlan_ipv4_tcp("172.16.100.194", "172.16.101.182", 54321, 179, 0x02, vlan=100)  # BGP SYN
    f2 = _eth_ipv4_udp("172.16.101.182", "172.16.100.194", 51000, 161)  # SNMP
    f3 = _eth_lldp()
    pcap_bytes = _build_pcap([(1700000000, 0, f1), (1700000001, 500000, f2), (1700000002, 0, f3)])

    saved = capture_service.save_capture_bytes(
        pcap_bytes,
        original_filename="../../evil name.pcap",
        source="upload",
        created_by="admin@netguard.io",
        tenant_id="tenant-1",
        device_id="dev-a",
        device_hostname="nmc-core1",
        peer_device_id="dev-b",
        peer_hostname="mech-distribution",
        interface_name="xe-0/0/1",
        peer_interface="xe-0/0/2",
    )
    assert "/" not in saved["stored_filename"]
    assert saved["summary"]["packet_count"] == 3
    assert saved["summary"]["duration_seconds"] == 2.0
    protos = {p["protocol"] for p in saved["summary"]["protocol_counts"]}
    assert {"BGP", "SNMP", "LLDP"} == protos
    assert saved["summary"]["packets"][0]["vlan"] == 100
    assert saved["summary"]["tcp_flag_counts"] == {"SYN": 1}

    # Tenant isolation
    assert capture_service.list_captures(tenant_id="tenant-2") == []
    assert len(capture_service.list_captures(tenant_id="tenant-1", device_id="dev-b", peer_device_id="dev-a")) == 1

    # Filtered summary
    meta = capture_service.get_capture_meta(saved["id"], tenant_id="tenant-1")
    filtered = capture_service.parse_capture_summary(
        capture_service.get_capture_file_path(meta),
        protocol_filter="BGP",
    )
    assert len(filtered["packets"]) == 1

    # Invalid format rejected
    with pytest.raises(capture_service.CaptureError):
        capture_service.save_capture_bytes(b"not a pcap at all", original_filename="bad.pcap", source="upload", created_by="x")

    # Path traversal ID rejected
    with pytest.raises(capture_service.CaptureError):
        capture_service.get_capture_meta("../etc/passwd")

    # PCAPNG support
    ng_saved = capture_service.save_capture_bytes(
        _build_pcapng(f2),
        original_filename="trace.pcapng",
        source="upload",
        created_by="admin@netguard.io",
        tenant_id="tenant-1",
    )
    assert ng_saved["format"] == "pcapng"
    assert ng_saved["summary"]["packet_count"] == 1
    assert ng_saved["summary"]["packets"][0]["protocol"] == "SNMP"

    # Cleanup
    capture_service.delete_capture(saved["id"], tenant_id="tenant-1")
    capture_service.delete_capture(ng_saved["id"], tenant_id="tenant-1")
    assert capture_service.list_captures(tenant_id="tenant-1") == []

    # Vendor filter builder sanitizes interface & creates Juniper command
    flt = capture_service.build_capture_filters(
        vendor="juniper",
        device_ip="172.16.100.194",
        peer_ip="172.16.101.182",
        interface_name="xe-0/0/1",
        vlan="100",
        packet_count=150,
    )
    assert "(ip.addr == 172.16.100.194 && ip.addr == 172.16.101.182)" in flt["display_filter"]
    assert "vlan.id == 100" in flt["display_filter"]
    assert "monitor traffic interface xe-0/0/1" in flt["vendor_command"]

    bad_iface = capture_service.build_capture_filters(
        vendor="linux",
        interface_name="eth0; rm -rf /",
    )
    assert "rm -rf" not in bad_iface["vendor_command"]
    assert "<interface>" in bad_iface["vendor_command"]
