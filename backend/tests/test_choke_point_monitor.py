"""Tests for the Campus Network Choke-Point Monitor & Bottleneck Identifier Engine.

Covers:
1. Exact bottleneck identifier tags across links & switches (saturation, speed
   downgrade, packet error storm, duplex/L1 errors, port flaps, SPOF bridges,
   fan-in aggregation choke, CPU/memory/thermal/PSU/unstable, wireless AP
   backhaul congestion, and stale telemetry blind spots).
2. 300-switch campus scale test verifying O(1) TSDB round-trips, iterative
   Tarjan articulation/SPOF solving without recursion overflow, accurate
   downstream blast-radius counting, and fast execution.
3. `vm_client.fleet_latest_interface_metrics()` PromQL parser behavior.
4. Alert sync lifecycle (`raise_alert` -> dedup -> `auto_resolve`).
5. Redis caching, tenant scoping, and all `/api/v1/choke-points*` FastAPI routes.
"""
from __future__ import annotations

import datetime
import time
import uuid
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core import vm_client
from app.core.database import Base, get_db
from app.core.deps import get_current_tenant_id, get_current_user
from app.main import app
from app.models.alert import Alert
from app.models.device import Device, DeviceLifecycleState, DeviceStatus, DeviceVendor
from app.models.discovered_neighbor import DiscoveredNeighbor
from app.models.interface_status import InterfaceOperStatus, InterfaceStatus
from app.models.tenant import Tenant
from app.models.user import User, UserRole
from app.models.wireless import WirelessAP
from app.services import choke_point_service


@pytest.fixture()
def db_session():
    engine = create_engine(
        "sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(bind=engine)
    db = SessionLocal()
    yield db
    db.close()


def _make_switch(
    db,
    hostname: str,
    *,
    site: str = "HQ-Campus",
    role: str = "access",
    vendor: DeviceVendor = DeviceVendor.CISCO,
    ip: str = "10.10.0.1",
    is_uplink: bool = False,
    status: DeviceStatus = DeviceStatus.ONLINE,
    flagged_unstable: bool = False,
    tenant_id: uuid.UUID | None = None,
    last_snmp_poll_at: datetime.datetime | None = None,
) -> Device:
    d = Device(
        hostname=hostname,
        ip_address=ip,
        vendor=vendor,
        site=site,
        device_type="switch",
        device_role=role,
        is_uplink=is_uplink,
        status=status,
        lifecycle_state=DeviceLifecycleState.PRODUCTION,
        flagged_unstable=flagged_unstable,
        tenant_id=tenant_id,
        supports_snmp=True,
        last_snmp_poll_at=last_snmp_poll_at,
    )
    db.add(d)
    db.flush()
    return d


def test_vm_client_fleet_latest_interface_metrics_parses_newest_samples():
    sw1 = uuid.uuid4()
    sw2 = uuid.uuid4()
    fake_series = [
        {
            "metric": {
                "__name__": "netguard_interface_utilization_pct",
                "device_id": str(sw1),
                "if_index": "10",
                "if_descr": "Gi1/0/10",
            },
            "value": [1700000100, "93.4"],
        },
        {
            "metric": {
                "__name__": "netguard_interface_speed_bps",
                "device_id": str(sw1),
                "if_index": "10",
                "if_descr": "Gi1/0/10",
            },
            "value": [1700000100, "1000000000"],
        },
        {
            "metric": {
                "__name__": "netguard_interface_errors",
                "device_id": str(sw1),
                "if_index": "10",
                "if_descr": "Gi1/0/10",
            },
            "value": [1700000050, "5"],
        },
        {
            "metric": {
                "__name__": "netguard_interface_errors",
                "device_id": str(sw1),
                "if_index": "10",
                "if_descr": "GigabitEthernet1/0/10",
            },
            "value": [1700000200, "640"],
        },
        {
            "metric": {
                "__name__": "netguard_interface_utilization_pct",
                "device_id": str(sw2),
                "if_index": "1",
                "if_descr": "xe-0/0/0",
            },
            "value": [1700000100, "42.0"],
        },
        {
            "metric": {
                "__name__": "netguard_interface_utilization_pct",
                "device_id": "not-a-uuid",
                "if_index": "1",
                "if_descr": "bad",
            },
            "value": [1700000100, "99.0"],
        },
    ]

    with patch.object(vm_client, "_instant_query", return_value=fake_series):
        result = vm_client.fleet_latest_interface_metrics()

    assert set(result.keys()) == {sw1, sw2}
    assert len(result[sw1]) == 1
    iface = result[sw1][0]
    assert iface["if_index"] == "10"
    assert iface["if_descr"] == "GigabitEthernet1/0/10"
    assert iface["utilization_pct"] == pytest.approx(93.4)
    assert iface["speed_bps"] == 1_000_000_000
    assert isinstance(iface["speed_bps"], int)
    assert iface["errors"] == 640
    assert isinstance(iface["errors"], int)


def test_exact_bottleneck_tags_all_detected(db_session):
    now = datetime.datetime.now(datetime.timezone.utc)

    # Core <- Dist-SPOF <- (6 access switches so Dist-SPOF has fan-in >= 5 and is a bridge)
    core = _make_switch(db_session, "core-sw-01", role="core", is_uplink=True, last_snmp_poll_at=now)
    dist = _make_switch(db_session, "dist-bldg1", role="distribution", site="Building-1", last_snmp_poll_at=now)
    access_switches = [
        _make_switch(
            db_session,
            f"acc-b1-{i:02d}",
            role="access",
            site="Building-1",
            ip=f"10.10.1.{i+1}",
            last_snmp_poll_at=now,
            flagged_unstable=(i == 0),
        )
        for i in range(6)
    ]

    # Link core <-> dist
    db_session.add_all(
        [
            DiscoveredNeighbor(
                device_id=core.id,
                protocol="lldp",
                local_port="Te1/0/1",
                neighbor_name=dist.hostname,
                neighbor_port="Te1/1/1",
                neighbor_device_id=dist.id,
                port_mode="trunk",
            ),
            DiscoveredNeighbor(
                device_id=dist.id,
                protocol="lldp",
                local_port="Te1/1/1",
                neighbor_name=core.hostname,
                neighbor_port="Te1/0/1",
                neighbor_device_id=core.id,
                port_mode="trunk",
            ),
        ]
    )
    for idx, acc in enumerate(access_switches):
        db_session.add_all(
            [
                DiscoveredNeighbor(
                    device_id=dist.id,
                    protocol="lldp",
                    local_port=f"Gi1/0/{idx+1}",
                    neighbor_name=acc.hostname,
                    neighbor_port="Gi1/0/48",
                    neighbor_device_id=acc.id,
                    port_mode="trunk",
                ),
                DiscoveredNeighbor(
                    device_id=acc.id,
                    protocol="lldp",
                    local_port="Gi1/0/48",
                    neighbor_name=dist.hostname,
                    neighbor_port=f"Gi1/0/{idx+1}",
                    neighbor_device_id=dist.id,
                    port_mode="trunk",
                ),
            ]
        )

    # Attach 3 Wi-Fi 6E APs to acc-b1-01 to trigger WIRELESS_UPLINK_AP_CONGESTION
    acc_ap = access_switches[1]
    for ap_idx in range(3):
        mac = f"aa:bb:cc:dd:ee:{ap_idx+10:02x}"
        db_session.add(
            WirelessAP(
                ap_name=f"AP-B1-{ap_idx+1}",
                mac_address=mac,
                vendor="cisco",
                client_count=25,
                channel_util_5g=82,
            )
        )
        db_session.add(
            DiscoveredNeighbor(
                device_id=acc_ap.id,
                protocol="lldp",
                local_port=f"Gi1/0/{ap_idx+1}",
                neighbor_name=f"AP-B1-{ap_idx+1}",
                neighbor_port="eth0",
                neighbor_chassis_id=mac,
            )
        )

    # Port flap transitions on acc-b1-02 (3 on Gi1/0/5 + 3 on Gi1/0/6 = 6 total -> STP_OR_TOPOLOGY_CHURN)
    acc_flap = access_switches[2]
    for port_idx, descr in [("5", "Gi1/0/5"), ("6", "Gi1/0/6")]:
        for t in range(3):
            db_session.add(
                InterfaceStatus(
                    device_id=acc_flap.id,
                    if_index=port_idx,
                    if_descr=descr,
                    status=InterfaceOperStatus.DOWN if t % 2 == 0 else InterfaceOperStatus.UP,
                    previous_status=InterfaceOperStatus.UP if t % 2 == 0 else InterfaceOperStatus.DOWN,
                    is_transition=True,
                    changed_at=now - datetime.timedelta(minutes=20 - t),
                )
            )

    # One orphaned stale core/dist switch -> STALE_TELEMETRY_BLIND_SPOT
    stale_dist = _make_switch(
        db_session,
        "dist-stale",
        role="distribution",
        site="Building-2",
        ip="10.10.2.2",
        last_snmp_poll_at=now - datetime.timedelta(minutes=45),
    )
    db_session.commit()

    dev_metrics = {
        core.id: {
            "polled_at": now,
            "cpu_utilization_pct": 92.0,
            "memory_utilization_pct": 94.0,
            "temperature_celsius": 76.0,
            "fan_status": "warning",
            "power_supply_status": "ok",
            "health_color": "red",
        },
        dist.id: {
            "polled_at": now,
            "cpu_utilization_pct": 45.0,
            "memory_utilization_pct": 50.0,
            "temperature_celsius": 42.0,
            "fan_status": "ok",
            "power_supply_status": "ok",
            "health_color": "green",
        },
        access_switches[0].id: {"polled_at": now, "cpu_utilization_pct": 30.0},
        acc_ap.id: {"polled_at": now, "cpu_utilization_pct": 40.0},
        acc_flap.id: {"polled_at": now, "cpu_utilization_pct": 35.0},
    }
    if_metrics = {
        core.id: [
            {
                "if_index": "1",
                "if_descr": "Te1/0/1",
                "speed_bps": 10_000_000_000,
                "utilization_pct": 93.5,
                "errors": 0,
                "error_delta": 0,
            }
        ],
        dist.id: [
            # 1G link on distribution switch that also has 10G ports -> LOW_LINK_SPEED_DOWNGRADE + FAN_IN_AGGREGATION_CHOKE + SINGLE_UPLINK_SPOF
            {
                "if_index": "1",
                "if_descr": "Te1/1/1",
                "speed_bps": 1_000_000_000,
                "utilization_pct": 81.0,
                "errors": 800,
                "error_delta": 75,
            },
            {
                "if_index": "2",
                "if_descr": "Te1/1/2",
                "speed_bps": 10_000_000_000,
                "utilization_pct": 20.0,
                "errors": 0,
                "error_delta": 0,
            },
        ],
        access_switches[0].id: [
            {
                "if_index": "48",
                "if_descr": "Gi1/0/48",
                "speed_bps": 100_000_000,
                "utilization_pct": 60.0,
                "errors": 150,
                "error_delta": 5,
            }
        ],
        acc_ap.id: [
            {
                "if_index": "1",
                "if_descr": "Gi1/0/1",
                "speed_bps": 1_000_000_000,
                "utilization_pct": 68.0,
                "errors": 0,
                "error_delta": 0,
            },
            {
                "if_index": "48",
                "if_descr": "Gi1/0/48",
                "speed_bps": 1_000_000_000,
                "utilization_pct": 72.0,
                "errors": 0,
                "error_delta": 0,
            },
        ],
        acc_flap.id: [
            {
                "if_index": "5",
                "if_descr": "Gi1/0/5",
                "speed_bps": 1_000_000_000,
                "utilization_pct": 40.0,
                "errors": 0,
                "error_delta": 0,
            },
            {
                "if_index": "6",
                "if_descr": "Gi1/0/6",
                "speed_bps": 1_000_000_000,
                "utilization_pct": 35.0,
                "errors": 0,
                "error_delta": 0,
            },
        ],
    }

    with (
        patch.object(vm_client, "fleet_latest_metrics", return_value=dev_metrics),
        patch.object(vm_client, "fleet_latest_interface_metrics", return_value=if_metrics),
        patch("app.services.redis_cache.get_chokepoint_cache", return_value=None),
        patch("app.services.redis_cache.set_chokepoint_cache"),
    ):
        report = choke_point_service.analyze_campus_choke_points(db_session, refresh=True)

    by_host = {s["hostname"]: s for s in report["switches"]}

    # Core node control-plane + uplink saturation tags
    assert {
        "CPU_CONTROL_PLANE_SATURATION",
        "MEMORY_TCAM_EXHAUSTION_RISK",
        "THERMAL_THROTTLING_RISK",
        "PSU_OR_FAN_REDUNDANCY_LOSS",
        "SWITCH_CIRCUIT_BREAKER_UNSTABLE",
        "UPLINK_SATURATION_CRITICAL",
    }.issubset(set(by_host["core-sw-01"]["bottleneck_tags"]))
    assert by_host["core-sw-01"]["severity"] == "critical"

    # Distribution node SPOF + fan-in + 1G downgrade + error storm
    dist_sw = by_host["dist-bldg1"]
    assert dist_sw["is_spof"] is True
    assert dist_sw["downstream_impacted"] == 6
    assert {
        "SINGLE_UPLINK_SPOF",
        "FAN_IN_AGGREGATION_CHOKE",
        "UPLINK_SATURATION_HIGH",
        "LOW_LINK_SPEED_DOWNGRADE",
        "PACKET_ERROR_STORM",
    }.issubset(set(dist_sw["bottleneck_tags"]))

    # Access-00: 100M uplink + duplex/L1 errors + circuit breaker unstable
    assert {
        "LOW_LINK_SPEED_DOWNGRADE",
        "DUPLEX_OR_PHYSICAL_LAYER_ERRORS",
        "SWITCH_CIRCUIT_BREAKER_UNSTABLE",
    }.issubset(set(by_host["acc-b1-00"]["bottleneck_tags"]))

    # Access-01: Wi-Fi AP congestion
    assert "WIRELESS_UPLINK_AP_CONGESTION" in by_host["acc-b1-01"]["bottleneck_tags"]
    assert by_host["acc-b1-01"]["attached_aps"] == 3
    assert by_host["acc-b1-01"]["ap_clients"] == 75

    # Access-02: Port flap & STP churn
    assert {
        "PORT_FLAP_INSTABILITY",
        "STP_OR_TOPOLOGY_CHURN",
    }.issubset(set(by_host["acc-b1-02"]["bottleneck_tags"]))

    # Stale distribution switch
    assert "STALE_TELEMETRY_BLIND_SPOT" in by_host[stale_dist.hostname]["bottleneck_tags"]

    # Every catalog tag should have been exercised!
    observed_tags = set(report["summary"]["tag_counts"].keys())
    assert observed_tags == set(choke_point_service.BOTTLENECK_TAG_CATALOG.keys())


def test_300_switch_campus_scale_and_o1_tsdb_queries(db_session):
    """Build a realistic 300-switch campus (core pair + 28 distribution + 270 access),
    mixing dual-homed rings and single-uplink SPOF trees, and verify exact
    SPOF/blast-radius calculation, 600 interfaces, and O(1) TSDB round-trips."""
    now = datetime.datetime.now(datetime.timezone.utc)
    switches: list[Device] = []
    neighbors: list[DiscoveredNeighbor] = []

    # 2 Core switches in a dual-homed pair
    core0 = _make_switch(db_session, "campus-core-01", role="core", site="MDF", ip="10.0.0.1", is_uplink=True, last_snmp_poll_at=now)
    core1 = _make_switch(db_session, "campus-core-02", role="core", site="MDF", ip="10.0.0.2", is_uplink=True, last_snmp_poll_at=now)
    switches.extend([core0, core1])
    neighbors.append(
        DiscoveredNeighbor(device_id=core0.id, protocol="lldp", local_port="Hu1/0/1", neighbor_name=core1.hostname, neighbor_port="Hu1/0/1", neighbor_device_id=core1.id)
    )
    neighbors.append(
        DiscoveredNeighbor(device_id=core1.id, protocol="lldp", local_port="Hu1/0/1", neighbor_name=core0.hostname, neighbor_port="Hu1/0/1", neighbor_device_id=core0.id)
    )

    # 28 Distribution switches: 27 dual-homed to both cores + 1 SPOF distribution switch (dist-spof) single-homed to core0
    dists: list[Device] = []
    for d in range(28):
        site_name = f"Building-{(d % 5) + 1}"
        sw = _make_switch(
            db_session,
            f"campus-dist-{d:02d}",
            role="distribution",
            site=site_name,
            ip=f"10.1.{d}.1",
            last_snmp_poll_at=now,
        )
        dists.append(sw)
        switches.append(sw)
        neighbors.append(
            DiscoveredNeighbor(device_id=sw.id, protocol="lldp", local_port="Te1/1/1", neighbor_name=core0.hostname, neighbor_port=f"Te1/0/{d+1}", neighbor_device_id=core0.id)
        )
        if d != 27:
            # Dual-homed (redundant, NOT SPOF bridge between core & dist)
            neighbors.append(
                DiscoveredNeighbor(device_id=sw.id, protocol="lldp", local_port="Te1/1/2", neighbor_name=core1.hostname, neighbor_port=f"Te1/0/{d+1}", neighbor_device_id=core1.id)
            )

    # 270 Access switches:
    # - First 15 attach exclusively under dist-27 (creating a 15-switch SPOF tree!)
    # - Remaining 255 attach under dual-homed dists 0..26 (and form paired access rings for redundancy on even/odd pairs)
    for a in range(270):
        parent_dist = dists[27] if a < 15 else dists[a % 27]
        acc = _make_switch(
            db_session,
            f"campus-acc-{a:03d}",
            role="access",
            site=parent_dist.site,
            ip=f"10.2.{a // 250}.{a % 250 + 1}",
            last_snmp_poll_at=now,
        )
        switches.append(acc)
        neighbors.append(
            DiscoveredNeighbor(
                device_id=acc.id,
                protocol="lldp",
                local_port="Gi1/0/48",
                neighbor_name=parent_dist.hostname,
                neighbor_port=f"Gi1/0/{(a % 48) + 1}",
                neighbor_device_id=parent_dist.id,
            )
        )
        neighbors.append(
            DiscoveredNeighbor(
                device_id=parent_dist.id,
                protocol="lldp",
                local_port=f"Gi1/0/{(a % 48) + 1}",
                neighbor_name=acc.hostname,
                neighbor_port="Gi1/0/48",
                neighbor_device_id=acc.id,
            )
        )
        # Every redundant pair of access switches shares an east-west ring link to two different dists
        if a >= 15 and a % 2 == 1:
            alt_dist = dists[(a + 1) % 27]
            neighbors.append(
                DiscoveredNeighbor(
                    device_id=acc.id,
                    protocol="lldp",
                    local_port="Gi1/0/47",
                    neighbor_name=alt_dist.hostname,
                    neighbor_port="Gi2/0/47",
                    neighbor_device_id=alt_dist.id,
                )
            )

    assert len(switches) == 300
    db_session.add_all(neighbors)
    db_session.commit()

    # Build TSDB dicts: 300 devices, 600 interfaces (2 per switch)
    dev_metrics = {
        sw.id: {"polled_at": now, "cpu_utilization_pct": 25.0, "memory_utilization_pct": 40.0}
        for sw in switches
    }
    if_metrics = {}
    for idx, sw in enumerate(switches):
        # Inject real choke conditions on 3 switches (including SPOF dist-27)
        if sw.id == dists[27].id:
            if_metrics[sw.id] = [
                {"if_index": "1", "if_descr": "Te1/1/1", "speed_bps": 10_000_000_000, "utilization_pct": 94.0, "errors": 0, "error_delta": 0},
                {"if_index": "2", "if_descr": "Te1/1/2", "speed_bps": 10_000_000_000, "utilization_pct": 22.0, "errors": 0, "error_delta": 0},
            ]
        elif idx == 50:
            if_metrics[sw.id] = [
                {"if_index": "48", "if_descr": "Gi1/0/48", "speed_bps": 100_000_000, "utilization_pct": 88.0, "errors": 700, "error_delta": 80},
                {"if_index": "47", "if_descr": "Gi1/0/47", "speed_bps": 1_000_000_000, "utilization_pct": 12.0, "errors": 0, "error_delta": 0},
            ]
        else:
            if_metrics[sw.id] = [
                {"if_index": "1", "if_descr": "Gi1/0/48", "speed_bps": 10_000_000_000, "utilization_pct": 18.0, "errors": 0, "error_delta": 0},
                {"if_index": "2", "if_descr": "Gi1/0/1", "speed_bps": 1_000_000_000, "utilization_pct": 10.0, "errors": 0, "error_delta": 0},
            ]

    with (
        patch.object(vm_client, "fleet_latest_metrics", return_value=dev_metrics) as mock_dev,
        patch.object(vm_client, "fleet_latest_interface_metrics", return_value=if_metrics) as mock_if,
        patch("app.services.redis_cache.get_chokepoint_cache", return_value=None),
        patch("app.services.redis_cache.set_chokepoint_cache"),
    ):
        t0 = time.perf_counter()
        report = choke_point_service.analyze_campus_choke_points(db_session, limit=300, refresh=True)
        wall_s = time.perf_counter() - t0

    assert mock_dev.call_count == 1
    assert mock_if.call_count == 1
    assert report["summary"]["total_switches"] == 300
    assert report["summary"]["total_links_evaluated"] == 600
    assert wall_s < 2.0

    by_host = {s["hostname"]: s for s in report["switches"]}
    spof_dist = by_host["campus-dist-27"]
    assert spof_dist["is_spof"] is True
    assert spof_dist["downstream_impacted"] == 15
    assert "SINGLE_UPLINK_SPOF" in spof_dist["bottleneck_tags"]
    assert "UPLINK_SATURATION_CRITICAL" in spof_dist["bottleneck_tags"]
    assert "FAN_IN_AGGREGATION_CHOKE" in spof_dist["bottleneck_tags"]
    assert spof_dist["severity"] == "critical"

    # Dual-homed core-02 has zero single-homed dependents -> NOT a SPOF;
    # core-01 exclusively feeds dist-27 + its 15 access switches -> SPOF (16 impacted)
    assert by_host["campus-core-02"]["is_spof"] is False
    assert by_host["campus-core-01"]["is_spof"] is True
    assert by_host["campus-core-01"]["downstream_impacted"] == 16


def test_sync_choke_point_alerts_raise_dedup_and_autoresolve(db_session):
    now = datetime.datetime.now(datetime.timezone.utc)
    sw = _make_switch(db_session, "dist-alert-01", role="distribution", last_snmp_poll_at=now)
    db_session.commit()

    hot_metrics = {sw.id: {"polled_at": now, "cpu_utilization_pct": 93.0}}
    hot_ifaces = {
        sw.id: [
            {"if_index": "1", "if_descr": "Te1/0/1", "speed_bps": 10_000_000_000, "utilization_pct": 95.0, "errors": 0, "error_delta": 0}
        ]
    }

    with (
        patch.object(vm_client, "fleet_latest_metrics", return_value=hot_metrics),
        patch.object(vm_client, "fleet_latest_interface_metrics", return_value=hot_ifaces),
        patch("app.services.alert_service.event_bus.publish_event"),
        patch("app.services.alert_service._dispatch_notification"),
        patch("app.services.redis_cache.invalidate_chokepoint_cache"),
    ):
        res1 = choke_point_service.sync_choke_point_alerts(db_session)
        assert res1["alerts_raised"] == 2
        assert res1["alerts_deduped"] == 0

        res2 = choke_point_service.sync_choke_point_alerts(db_session)
        assert res2["alerts_raised"] == 0
        assert res2["alerts_deduped"] == 2

    cool_metrics = {sw.id: {"polled_at": now, "cpu_utilization_pct": 18.0}}
    cool_ifaces = {
        sw.id: [
            {"if_index": "1", "if_descr": "Te1/0/1", "speed_bps": 10_000_000_000, "utilization_pct": 15.0, "errors": 0, "error_delta": 0}
        ]
    }
    with (
        patch.object(vm_client, "fleet_latest_metrics", return_value=cool_metrics),
        patch.object(vm_client, "fleet_latest_interface_metrics", return_value=cool_ifaces),
        patch("app.services.alert_service.event_bus.publish_event"),
        patch("app.services.redis_cache.invalidate_chokepoint_cache"),
    ):
        res3 = choke_point_service.sync_choke_point_alerts(db_session)
    assert res3["alerts_resolved"] == 2
    assert db_session.query(Alert).filter(Alert.resolved.is_(False)).count() == 0


def test_choke_point_api_endpoints_cache_filters_and_rbac(db_session):
    now = datetime.datetime.now(datetime.timezone.utc)
    tenant = Tenant(name="Campus-Prod", slug="campus-prod", is_active=True)
    db_session.add(tenant)
    db_session.flush()

    sw1 = _make_switch(db_session, "bldg-a-sw1", site="Building-A", role="access", tenant_id=tenant.id, last_snmp_poll_at=now)
    other_sw = _make_switch(db_session, "other-tenant-sw", site="Building-Z", role="access", ip="10.99.0.1", tenant_id=uuid.uuid4(), last_snmp_poll_at=now)
    db_session.commit()

    admin_user = User(
        email="admin@campus.local",
        hashed_password="x",
        role=UserRole.NETWORK_ADMIN,
        tenant_id=tenant.id,
        is_msp_staff=False,
    )
    viewer_user = User(
        email="auditor@campus.local",
        hashed_password="x",
        role=UserRole.AUDITOR,
        tenant_id=tenant.id,
        is_msp_staff=False,
    )
    active_user = {"user": viewer_user}

    def _override_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_user] = lambda: active_user["user"]
    app.dependency_overrides[get_current_tenant_id] = lambda: tenant.id

    dev_metrics = {sw1.id: {"polled_at": now, "cpu_utilization_pct": 85.0}, other_sw.id: {"polled_at": now, "cpu_utilization_pct": 99.0}}
    if_metrics = {
        sw1.id: [{"if_index": "1", "if_descr": "Gi1/0/48", "speed_bps": 1_000_000_000, "utilization_pct": 92.0, "errors": 0, "error_delta": 0}]
    }

    cache_store: dict[str, dict] = {}

    def _fake_get(key: str):
        return cache_store.get(key)

    def _fake_set(key: str, val: dict, ttl_seconds: int = 15):
        cache_store[key] = val

    try:
        client = TestClient(app)
        with (
            patch.object(vm_client, "fleet_latest_metrics", return_value=dev_metrics),
            patch.object(vm_client, "fleet_latest_interface_metrics", return_value=if_metrics),
            patch("app.services.redis_cache.get_chokepoint_cache", side_effect=_fake_get),
            patch("app.services.redis_cache.set_chokepoint_cache", side_effect=_fake_set),
            patch("app.services.redis_cache.invalidate_chokepoint_cache", side_effect=lambda *_: cache_store.clear()),
            patch("app.services.alert_service.event_bus.publish_event"),
            patch("app.services.alert_service._dispatch_notification"),
        ):
            r_tags = client.get("/api/v1/choke-points/tags")
            assert r_tags.status_code == 200
            assert r_tags.json()["count"] == len(choke_point_service.BOTTLENECK_TAG_CATALOG)

            r_list = client.get("/api/v1/choke-points?tag=UPLINK_SATURATION_CRITICAL")
            assert r_list.status_code == 200
            body = r_list.json()
            assert body["cached"] is False
            # Tenant isolation verified: other_sw is excluded
            assert body["summary"]["total_switches"] == 1
            assert body["switches"][0]["hostname"] == "bldg-a-sw1"

            # Second hit comes from Redis snapshot cache
            r_cached = client.get("/api/v1/choke-points/summary")
            assert r_cached.status_code == 200
            assert r_cached.json()["cached"] is True

            r_detail = client.get(f"/api/v1/choke-points/devices/{sw1.id}")
            assert r_detail.status_code == 200
            assert any(t["tag"] == "CPU_CONTROL_PLANE_SATURATION" for t in r_detail.json()["tag_details"])

            # Viewer cannot trigger alert sync; admin can
            r_forbidden = client.post("/api/v1/choke-points/sync-alerts")
            assert r_forbidden.status_code == 403

            active_user["user"] = admin_user
            r_sync = client.post("/api/v1/choke-points/sync-alerts")
            assert r_sync.status_code == 200
            assert r_sync.json()["alerts_raised"] >= 1
    finally:
        app.dependency_overrides.clear()
