"""Tests for NetGuard Day-2 NOC & NetOps enhancements:
  - Native commit-confirmed / confirm_commit / validate_candidate
  - Operational state pre/post diff (BGP prefixes & OSPF FULL neighbors)
  - Persisted FHRP/PoE + cross-device split-brain detection
  - Optical transceiver DOM walking, persistence, and threshold alerts
  - End-host MAC/ARP/LLDP switchport correlation and fleet IP/MAC locator
  - Vendor PSIRT/CVE advisory matching
  - Vendor-aware firmware upgrade plan + sanitization + window gating
  - L3 routing-table longest-prefix-match path tracing
  - Mid-session terminal JIT expiry enforcement
  - Gateway validator checks for POE_CYCLE_PORT and CONFIRM_COMMIT
  - API endpoints for compliance remediation CR, dry-run, locate-endpoint, fhrp-fleet, advisories
"""
from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.database import Base, get_db
from app.core.deps import get_current_user
from app.device_gateway import terminal_executor, validator
from app.models.alert import Alert
from app.models.change_request import ChangePriority, ChangeRequest, ChangeStatus
from app.models.compliance_baseline import ComplianceBaseline
from app.models.device import Device, DeviceVendor, SnmpVersion
from app.models.discovered_neighbor import DiscoveredNeighbor
from app.models.jit_elevation import JitElevation, JitElevationStatus
from app.models.maintenance_window import MaintenanceWindow
from app.models.tenant import Tenant
from app.models.user import User, UserRole
from app.schemas.device_job import DeviceJobRequest, DeviceOperation, sign
from app.schemas.terminal_job import TerminalSessionMessage
from app.services import (
    advisory_service,
    deployment_engine,
    fhrp_poe_service,
    firmware_upgrade_service,
    health_monitor,
    mac_tracker_service,
    optics_service,
    path_trace_service,
    snapshot_service,
)
from app.services.snmp_service import SnmpAuthConfig


@pytest.fixture()
def db_session():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine)
    session = Session()
    yield session
    session.close()


def _make_tenant(db) -> Tenant:
    t = Tenant(name="Default Corp", slug=f"corp-{uuid.uuid4().hex[:6]}")
    db.add(t)
    db.commit()
    db.refresh(t)
    return t


def _make_user(db, *, role=UserRole.NETWORK_ADMIN, tenant_id=None, email=None) -> User:
    u = User(
        email=email or f"user-{uuid.uuid4().hex[:6]}@netguard.io",
        full_name="Test Engineer",
        hashed_password="x",
        role=role,
        tenant_id=tenant_id,
        is_approved=True,
    )
    db.add(u)
    db.commit()
    db.refresh(u)
    return u


def _make_device(
    db,
    *,
    hostname="sw-core-01",
    ip="10.0.0.10",
    vendor=DeviceVendor.CISCO,
    platform="IOS-XE",
    os_version="17.6.3",
    tenant_id=None,
    supports_snmp=True,
) -> Device:
    d = Device(
        hostname=hostname,
        ip_address=ip,
        vendor=vendor,
        platform=platform,
        os_version=os_version,
        tenant_id=tenant_id,
        supports_snmp=supports_snmp,
        snmp_version=SnmpVersion.V2C if supports_snmp else None,
        ssh_username="admin",
    )
    db.add(d)
    db.commit()
    db.refresh(d)
    return d


# ---------------------------------------------------------------------------
# 1. Native commit confirmed + operational state diff
# ---------------------------------------------------------------------------
def test_commit_confirm_support_and_op_state_diff():
    assert deployment_engine.supports_native_commit_confirm("juniper_junos") is True
    assert deployment_engine.supports_native_commit_confirm("cisco_xr") is True
    assert deployment_engine.supports_native_commit_confirm("cisco_ios") is False

    before = health_monitor.summarize_operational_state(
        {"global": {"peers": {"10.1.1.1": {"is_up": True, "address_family": {"ipv4 unicast": {"accepted_prefixes": 1000}}}}}},
        {"global": {"neighbors": {"0": [{"state": "Full"}]}}},
    )
    assert before["bgp_peers_up"] == 1
    assert before["bgp_prefixes"] == 1000
    assert before["ospf_neighbors_full"] == 1

    # Peers stay up, but 80% of BGP prefixes vanish -> must fail op_state_diff!
    after_bad = health_monitor.summarize_operational_state(
        {"global": {"peers": {"10.1.1.1": {"is_up": True, "address_family": {"ipv4 unicast": {"accepted_prefixes": 150}}}}}},
        {"global": {"neighbors": {"0": [{"state": "Full"}]}}},
    )
    outcome, report = health_monitor.compare_operational_state(before, after_bad)
    assert outcome.passed is False
    assert "BGP prefixes dropped" in outcome.detail
    assert report["deltas"]["bgp_prefixes"] == -850

    # Healthy post-deploy counts
    after_good = health_monitor.summarize_operational_state(
        {"global": {"peers": {"10.1.1.1": {"is_up": True, "address_family": {"ipv4 unicast": {"accepted_prefixes": 990}}}}}},
        {"global": {"neighbors": {"0": [{"state": "Full"}]}}},
    )
    ok_outcome, _ = health_monitor.compare_operational_state(before, after_good)
    assert ok_outcome.passed is True


# ---------------------------------------------------------------------------
# 2. Persisted FHRP + Cross-Device Split-Brain Detection
# ---------------------------------------------------------------------------
@patch("app.services.alert_service._dispatch_notification")
def test_fhrp_persistence_and_cross_device_split_brain(mock_notif, db_session):
    t = _make_tenant(db_session)
    r1 = _make_device(db_session, hostname="dist-sw-01", ip="10.0.1.1", tenant_id=t.id)
    r2 = _make_device(db_session, hostname="dist-sw-02", ip="10.0.1.2", tenant_id=t.id)

    # Both routers claim to be ACTIVE for HSRP group 10 VIP 10.0.10.1 -> split-brain!
    fhrp_poe_service.persist_fhrp_and_poe(
        db_session,
        r1,
        {
            "fhrp_groups": [{"protocol": "hsrp", "if_index": "10", "group": "10", "state": "active", "virtual_ip": "10.0.10.1", "is_active": True}],
            "poe": {"pses": [{"pse_index": "1", "consumption_mw": 120000, "usage_threshold_percent": 80}], "powered_port_count": 8},
        },
    )
    fhrp_poe_service.persist_fhrp_and_poe(
        db_session,
        r2,
        {
            "fhrp_groups": [{"protocol": "hsrp", "if_index": "10", "group": "10", "state": "active", "virtual_ip": "10.0.10.1", "is_active": True}],
            "poe": None,
        },
    )

    issues = fhrp_poe_service.detect_fleet_fhrp_anomalies(db_session, tenant_id=t.id, raise_alerts=True)
    assert len(issues) == 1
    assert issues[0]["issue"] == "split_brain"
    assert issues[0]["active_count"] == 2

    alert = db_session.query(Alert).filter(Alert.category == "FHRP Split-Brain").first()
    assert alert is not None
    assert "dist-sw-01" in alert.message and "dist-sw-02" in alert.message

    summary = fhrp_poe_service.get_fleet_fhrp_summary(db_session, tenant_id=t.id)
    assert len(summary["groups"]) == 2
    assert len(summary["poe_switches"]) == 1
    assert summary["poe_switches"][0]["consumption_watts"] == 120.0


# ---------------------------------------------------------------------------
# 3. Optical Transceiver DOM Monitoring
# ---------------------------------------------------------------------------
@patch("app.services.alert_service._dispatch_notification")
def test_optics_dom_walk_and_alerting(mock_notif, db_session, monkeypatch):
    dev = _make_device(db_session, hostname="core-junos-01", vendor=DeviceVendor.JUNIPER, platform="Junos")
    walks = {
        optics_service._OID_JNX_DOM_RX: {"501": "-2600", "502": "-350"},  # -26.0 dBm (critical), -3.5 dBm (ok)
        optics_service._OID_JNX_DOM_TX: {"501": "-200", "502": "-210"},
        optics_service._OID_JNX_DOM_TEMP: {"501": "42", "502": "38"},
        optics_service._OID_JNX_DOM_BIAS: {"501": "6500", "502": "6100"},
        optics_service._OID_IF_NAME: {"501": "xe-0/0/0", "502": "xe-0/0/1"},
    }
    monkeypatch.setattr(optics_service, "_walk", lambda ip, auth, oid, timeout=3.0: walks.get(oid, {}))

    rows = optics_service.sync_device_optics(db_session, dev, SnmpAuthConfig(version="v2c", community="public"))
    assert len(rows) == 2
    by_if = {r["interface_name"]: r for r in rows}
    assert by_if["xe-0/0/0"]["rx_power_dbm"] == -26.0
    assert by_if["xe-0/0/0"]["status"] == "critical"
    assert by_if["xe-0/0/1"]["status"] == "ok"

    alert = db_session.query(Alert).filter(Alert.category == "Optical DOM Degradation").first()
    assert alert is not None


# ---------------------------------------------------------------------------
# 4. End-Host Switchport Tracker (MAC + ARP + LLDP Trunk Filtering)
# ---------------------------------------------------------------------------
def test_mac_tracker_sync_and_locate_endpoint(db_session, monkeypatch):
    t = _make_tenant(db_session)
    sw = _make_device(db_session, hostname="acc-sw-01", ip="10.0.2.1", tenant_id=t.id)
    # Gi0/48 is an LLDP uplink -> should be marked is_trunk=True
    db_session.add(
        DiscoveredNeighbor(device_id=sw.id, protocol="lldp", local_port="Gi0/48", neighbor_name="core-01")
    )
    db_session.commit()

    # MACs in Q-BRIDGE-MIB format: <vlan>.<6 decimal octets> -> bridgePort
    walks = {
        mac_tracker_service._OID_DOT1D_BASE_PORT_IF: {"1": "101", "48": "148"},
        mac_tracker_service._OID_IF_NAME: {"101": "Gi0/1", "148": "Gi0/48"},
        mac_tracker_service._OID_DOT1Q_TP_FDB_PORT: {
            "10.170.187.204.17.34.51": "1",   # VLAN 10, aa:bb:cc:11:22:33 on Gi0/1 (access)
            "10.0.17.34.51.68.85": "48",      # VLAN 10, 00:11:22:33:44:55 on Gi0/48 (trunk)
        },
    }
    monkeypatch.setattr(mac_tracker_service, "_walk", lambda ip, auth, oid, timeout=3.0: walks.get(oid, {}))
    monkeypatch.setattr(
        mac_tracker_service,
        "_discover_arp_table",
        lambda ip, auth, timeout=3.0: [{"mac": "aa:bb:cc:11:22:33", "ip": "10.0.10.42"}],
    )
    monkeypatch.setattr(mac_tracker_service, "walk_switchport_vlans", lambda ip, auth, timeout=3.0: {})

    entries = mac_tracker_service.sync_device_mac_table(db_session, sw, SnmpAuthConfig(version="v2c", community="public"))
    assert len(entries) == 2

    # Search by Cisco dot-notation MAC -> finds access port Gi0/1, excludes trunk Gi0/48
    hits = mac_tracker_service.locate_endpoint(db_session, "aabb.cc11.2233", tenant_id=t.id)
    assert len(hits) == 1
    assert hits[0]["switch_hostname"] == "acc-sw-01"
    assert hits[0]["interface_name"] == "Gi0/1"
    assert hits[0]["ip_address"] == "10.0.10.42"
    assert hits[0]["vlan_id"] == 10

    # Search by IP
    ip_hits = mac_tracker_service.locate_endpoint(db_session, "10.0.10.42", tenant_id=t.id)
    assert len(ip_hits) == 1 and ip_hits[0]["mac_address"] == "aa:bb:cc:11:22:33"


# ---------------------------------------------------------------------------
# 5. Vendor PSIRT / CVE Matching
# ---------------------------------------------------------------------------
def test_advisory_matching(db_session):
    vuln_dev = _make_device(
        db_session, hostname="edge-xe-01", vendor=DeviceVendor.CISCO, platform="IOS-XE", os_version="17.6.3"
    )
    patched_dev = _make_device(
        db_session, hostname="edge-xe-02", ip="10.0.0.11", vendor=DeviceVendor.CISCO, platform="IOS-XE", os_version="17.9.4a"
    )

    hits = advisory_service.evaluate_device_advisories(vuln_dev)
    cves = {h["cve_id"] for h in hits}
    assert "CVE-2023-20198" in cves

    patched_hits = advisory_service.evaluate_device_advisories(patched_dev)
    assert all(h["cve_id"] != "CVE-2023-20198" for h in patched_hits)

    fleet = advisory_service.evaluate_fleet_advisories([vuln_dev, patched_dev])
    assert fleet["vulnerable_device_count"] == 1
    assert fleet["critical_count"] >= 1


# ---------------------------------------------------------------------------
# 6. Firmware Upgrade Planning & Maintenance Window Gating
# ---------------------------------------------------------------------------
def test_firmware_upgrade_plan_sanitization_and_window(db_session):
    dev = _make_device(db_session, hostname="cat9300-01", vendor=DeviceVendor.CISCO, platform="IOS-XE")
    plan = firmware_upgrade_service.build_vendor_upgrade_plan(
        dev, image_filename="cat9k_iosxe.17.09.04a.SPA.bin", target_version="17.9.4a", image_sha256="abc123"
    )
    assert "boot system flash:cat9k_iosxe.17.09.04a.SPA.bin" in plan["install_commands"]
    assert plan["verify_commands"] == ["verify /sha256 flash:cat9k_iosxe.17.09.04a.SPA.bin"]

    with pytest.raises(ValueError):
        firmware_upgrade_service.sanitize_image_filename("foo.bin; rm -rf /")

    # Attached future maintenance window must prevent premature upgrade execution
    future_win = MaintenanceWindow(
        device_id=dev.id,
        name="Sunday 2AM",
        starts_at=datetime.now(timezone.utc) + timedelta(hours=2),
        ends_at=datetime.now(timezone.utc) + timedelta(hours=4),
        created_by="admin@netguard.io",
    )
    db_session.add(future_win)
    db_session.commit()
    db_session.refresh(future_win)

    job = firmware_upgrade_service.create_job(
        db_session,
        device_id=dev.id,
        target_version="17.9.4a",
        image_filename="cat9k_iosxe.17.09.04a.SPA.bin",
        image_sha256=None,
        maintenance_window_id=future_win.id,
        scheduled_at=None,
        reboot_wait_seconds=30,
        initiated_by="admin@netguard.io",
    )
    with patch("app.services.firmware_upgrade_service.event_bus.publish_event"):
        result = firmware_upgrade_service.run_upgrade(db_session, job.id)
    assert result.status.value == "rolled_back"
    assert "not started yet" in (result.error_message or "")


# ---------------------------------------------------------------------------
# 7. L3 Routing-Table Longest-Prefix-Match Path Trace
# ---------------------------------------------------------------------------
def test_l3_routing_path_trace(db_session, monkeypatch):
    r1 = _make_device(db_session, hostname="rtr-1", ip="10.1.0.1", supports_snmp=True)
    r2 = _make_device(db_session, hostname="rtr-2", ip="10.1.0.2", supports_snmp=True)

    def fake_routes(ip, auth, timeout=2.0):
        if ip == "10.1.0.1":
            return [
                {"dest": "0.0.0.0", "mask": "0.0.0.0", "next_hop": "10.99.99.99"},
                {"dest": "10.20.0.0", "mask": "255.255.0.0", "next_hop": "10.1.0.2"},
            ]
        if ip == "10.1.0.2":
            return [
                {"dest": "10.20.5.0", "mask": "255.255.255.0", "next_hop": "10.20.5.10"},
            ]
        return []

    monkeypatch.setattr("app.services.snmp_service._discover_routing_table", fake_routes)
    monkeypatch.setattr(path_trace_service, "_run_mtr", lambda target_ip: None)
    monkeypatch.setattr(path_trace_service, "_icmp_rtt_ms", lambda ip, **kw: (1.2, 0.0))

    trace = path_trace_service.run_trace(
        db_session,
        source_device_id=r1.id,
        target_input="10.20.5.10",
        target_device_id=None,
        requested_by="noc@netguard.io",
    )
    assert trace.hop_source == "l3_routing"
    assert trace.reached_target is True
    ips = [h.ip_address for h in trace.hops]
    assert ips == ["10.1.0.1", "10.1.0.2", "10.20.5.10"]


# ---------------------------------------------------------------------------
# 8. Mid-Session JIT Expiry Enforcement & Gateway Validator
# ---------------------------------------------------------------------------
def test_mid_session_jit_expiry_terminates_terminal_pump(db_session):
    user = _make_user(db_session, role=UserRole.NETWORK_ENGINEER)
    elev = JitElevation(
        user_id=user.id,
        elevated_role="network_admin",
        reason="Emergency fix",
        requested_by=user.id,
        requested_duration_minutes=15,
        status=JitElevationStatus.ACTIVE,
        expires_at=datetime.now(timezone.utc) - timedelta(seconds=5),  # expired!
    )
    db_session.add(elev)
    db_session.commit()
    db_session.refresh(elev)

    assert terminal_executor._is_jit_still_valid(db_session, str(elev.id)) is False

    class _FakeSub:
        def __init__(self, payloads):
            self._payloads = payloads

        @property
        def messages(self):
            async def _gen():
                for p in self._payloads:
                    yield SimpleNamespace(data=p)
            return _gen()

    sent_to_device = []
    ctl_events = []

    class _FakeNC:
        async def publish(self, subject, data):
            ctl_events.append((subject, json.loads(data.decode())))

    msg_bytes = TerminalSessionMessage(data="show run\r").model_dump_json().encode()
    guard = terminal_executor.command_guard.LineGuardState(device_id="d1", username="admin")

    asyncio.run(
        terminal_executor._pump_nats_to_device(
            _FakeSub([msg_bytes]),
            sent_to_device.append,
            guard,
            _FakeNC(),
            "sess-1",
            db=db_session,
            jit_elevation_id=str(elev.id),
        )
    )
    assert sent_to_device == []
    assert any(ev[1].get("detail") == "jit_expired" for ev in ctl_events)


def test_gateway_validator_poe_cycle_and_confirm_commit(db_session):
    t = _make_tenant(db_session)
    dev = _make_device(db_session, tenant_id=t.id)
    auditor = _make_user(db_session, role=UserRole.AUDITOR, tenant_id=t.id)
    eng = _make_user(db_session, role=UserRole.NETWORK_ENGINEER, tenant_id=t.id)

    now = datetime.now(timezone.utc)
    bad_poe = sign(
        DeviceJobRequest(
            job_id=str(uuid.uuid4()),
            tenant_id=str(t.id),
            device_id=str(dev.id),
            operation=DeviceOperation.POE_CYCLE_PORT,
            params={"interface_name": "Gi0/1"},
            requested_by=str(auditor.id),
            issued_at=now.isoformat(),
            expires_at=(now + timedelta(minutes=2)).isoformat(),
        ),
        "test-key",
    )
    with pytest.raises(validator.JobRejected):
        validator.validate(bad_poe, db_session, "test-key")

    good_poe = sign(
        DeviceJobRequest(
            job_id=str(uuid.uuid4()),
            tenant_id=str(t.id),
            device_id=str(dev.id),
            operation=DeviceOperation.POE_CYCLE_PORT,
            params={"interface_name": "Gi0/1"},
            requested_by=str(eng.id),
            issued_at=now.isoformat(),
            expires_at=(now + timedelta(minutes=2)).isoformat(),
        ),
        "test-key",
    )
    assert validator.validate(good_poe, db_session, "test-key").id == dev.id


# ---------------------------------------------------------------------------
# 9. API Integration: Compliance Remediation CR, Dry-Run, Locator, FHRP Fleet
# ---------------------------------------------------------------------------
def test_api_endpoints_for_new_features(db_session):
    from app.main import app

    t = _make_tenant(db_session)
    admin = _make_user(db_session, role=UserRole.NETWORK_ADMIN, tenant_id=t.id)
    dev = _make_device(db_session, hostname="acc-01", ip="10.5.0.10", tenant_id=t.id, os_version="17.6.3")

    baseline = ComplianceBaseline(
        device_role="access",
        config_encrypted=snapshot_service.encrypt_config("ntp server 10.0.0.5\n"),
        checksum="abc123def456",
        set_by=admin.email,
    )
    db_session.add(baseline)
    db_session.commit()

    def _override_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_user] = lambda: admin
    try:
        client = TestClient(app)

        # Compliance remediation CR
        resp = client.post(f"/api/v1/compliance-baselines/access/remediate/{dev.id}")
        assert resp.status_code == 202
        cr_id = resp.json()["change_request_id"]
        assert db_session.get(ChangeRequest, uuid.UUID(cr_id)) is not None

        # Fleet advisories
        adv_resp = client.get("/api/v1/devices/advisories/fleet")
        assert adv_resp.status_code == 200
        assert adv_resp.json()["vulnerable_device_count"] == 1

        # Fleet FHRP summary
        fhrp_resp = client.get("/api/v1/devices/fhrp-fleet")
        assert fhrp_resp.status_code == 200
        assert "groups" in fhrp_resp.json()

        # Candidate Dry-Run (mocking Gateway submit)
        with patch("app.api.change_requests.device_job_service.submit_job_sync") as mock_sub:
            mock_sub.return_value = SimpleNamespace(success=True, output="configuration check succeeds", error=None)
            dr = client.post(f"/api/v1/change-requests/{cr_id}/dry-run")
        assert dr.status_code == 200
        assert dr.json()["passed"] is True
    finally:
        app.dependency_overrides.clear()
