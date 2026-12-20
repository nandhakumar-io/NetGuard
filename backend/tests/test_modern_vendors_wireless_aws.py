"""Comprehensive test suite for modern Cisco/Juniper, Wi-Fi 6E/7 wireless,
cloud network devices (Meraki, Mist, UniFi, AWS), and AWS service integrations.
"""
from __future__ import annotations

import datetime
import gzip
import io
import json
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.config import settings
from app.core.database import Base, get_db
from app.core.deps import get_current_tenant_id, get_current_user
from app.main import app
from app.models.device import Device, DeviceVendor
from app.models.tenant import Tenant
from app.models.user import User, UserRole
from app.models.wireless import WirelessAP, WirelessSSID
from app.services import (
    aws_service,
    config_format_service,
    credential_service,
    netconf_service,
    network_discovery_service,
    oui_lookup,
    platform_drivers,
    protocol_manager,
    restconf_service,
    snmp_service,
    validation_engine,
    wireless_service,
)
from app.services.config_intent_service import (
    ConfigIntent,
    IntentKind,
    render_intent,
)
from app.services.config_intent_service import (
    Vendor as IntentVendor,
)
from app.services.risk_engine import LLMScorer
from app.services.snmp_service import SnmpAuthConfig


@pytest.fixture()
def db_session():
    engine = create_engine(
        "sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(bind=engine)
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


@pytest.fixture()
def api_client():
    engine = create_engine(
        "sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(bind=engine)

    def _override_db():
        db = SessionLocal()
        try:
            yield db
        finally:
            db.close()

    db = SessionLocal()
    tenant = Tenant(id=uuid.uuid4(), name="CloudCorp", slug="cloudcorp")
    admin = User(
        id=uuid.uuid4(),
        email="netadmin@cloudcorp.test",
        full_name="Net Admin",
        hashed_password="x",
        role=UserRole.NETWORK_ADMIN,
        tenant_id=tenant.id,
    )
    db.add_all([tenant, admin])
    db.commit()
    tenant_id, user_id = tenant.id, admin.id
    db.close()

    def _get_admin():
        s = SessionLocal()
        try:
            return s.get(User, user_id)
        finally:
            s.close()

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_user] = _get_admin
    app.dependency_overrides[get_current_tenant_id] = lambda: tenant_id

    yield TestClient(app), SessionLocal, tenant_id

    app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# 1. Platform driver resolution & ProtocolManager
# ---------------------------------------------------------------------------


def test_resolve_platform_profile_modern_cisco_juniper_cloud():
    iosxr = platform_drivers.resolve_platform_profile("cisco", "IOS-XR", "ASR9902")
    assert iosxr.netmiko_device_type == "cisco_xr"
    assert iosxr.netconf_device_params == "iosxr"
    assert iosxr.default_gnmi_port == 57400

    c9800 = platform_drivers.resolve_platform_profile("cisco", "IOS-XE Wireless", "C9800-40-K9")
    assert c9800.netmiko_device_type == "cisco_xe"
    assert c9800.restconf_dialect == "iosxe"

    nxos = platform_drivers.resolve_platform_profile("cisco", "NX-OS", "N9K-C93180YC-FX3")
    assert nxos.netmiko_device_type == "cisco_nxos"
    assert nxos.netconf_device_params == "nexus"
    assert nxos.default_gnmi_port == 50051

    evo = platform_drivers.resolve_platform_profile("juniper", "Junos OS Evolved", "PTX10004")
    assert evo.netmiko_device_type == "juniper_junos"
    assert evo.netconf_device_params == "junos"
    assert evo.restconf_dialect == "openconfig"

    meraki = platform_drivers.resolve_platform_profile("meraki", "Meraki Cloud")
    assert meraki.is_cloud_managed is True
    assert meraki.restconf_dialect == "cloud_api"


def test_netconf_device_params_uses_platform_awareness():
    assert netconf_service._device_params_for_vendor("cisco", "IOS-XR") == {"name": "iosxr"}
    assert netconf_service._device_params_for_vendor("cisco", "NX-OS") == {"name": "nexus"}
    assert netconf_service._device_params_for_vendor("juniper", "Junos EVO") == {"name": "junos"}


def test_protocol_manager_select_and_openconfig_json():
    cloud_dev = SimpleNamespace(
        vendor=DeviceVendor.MERAKI,
        platform="Meraki MR57",
        model="MR57",
        supports_cloud_api=True,
        supports_netconf=False,
        supports_restconf=False,
        supports_ssm=False,
        supports_ssh=False,
        ssh_username=None,
    )
    assert protocol_manager.select_protocol(cloud_dev) == "cloud_api"

    ssm_dev = SimpleNamespace(
        vendor=DeviceVendor.CISCO,
        platform="C8000v",
        model="C8000v",
        supports_cloud_api=False,
        supports_netconf=False,
        supports_restconf=False,
        supports_ssm=True,
        cloud_resource_id="i-0abc123def456",
        supports_ssh=False,
        ssh_username=None,
    )
    assert protocol_manager.select_protocol(ssm_dev) == "ssm"

    xr_dev = SimpleNamespace(vendor=DeviceVendor.CISCO, platform="IOS-XR", model="NCS5500")
    assert protocol_manager._netmiko_device_type(xr_dev) == "cisco_xr"

    oc_payload = json.dumps(
        {
            "openconfig-interfaces:interfaces": {
                "interface": [
                    {
                        "name": "Ethernet1/1",
                        "state": {"oper-status": "UP", "admin-status": "UP"},
                        "subinterfaces": {
                            "subinterface": [
                                {
                                    "index": 0,
                                    "openconfig-if-ip:ipv4": {
                                        "addresses": {
                                            "address": [{"ip": "10.1.1.1", "config": {"prefix-length": 30}}]
                                        }
                                    },
                                }
                            ]
                        },
                    }
                ]
            }
        }
    )
    parsed = config_format_service._parse_interfaces_json(oc_payload)
    assert len(parsed) == 1
    assert parsed[0].name == "Ethernet1/1"
    assert "10.1.1.1/30" in parsed[0].ip_addresses


def test_restconf_bearer_and_api_key_auth():
    fake_resp = MagicMock(status_code=200, text='{"ok": true}')
    fake_client = MagicMock()
    fake_client.__enter__.return_value.request.return_value = fake_resp
    with patch("app.services.restconf_service.httpx.Client", return_value=fake_client):
        res = restconf_service.get(
            "https://controller.example.com/restconf",
            "data/ietf-interfaces:interfaces",
            "",
            "secret-tok",
            auth_type="bearer",
        )
    assert res.success is True
    call_headers = fake_client.__enter__.return_value.request.call_args.kwargs["headers"]
    assert call_headers["Authorization"] == "Bearer secret-tok"

    with patch("app.services.restconf_service.httpx.Client", return_value=fake_client):
        res2 = restconf_service.get(
            "https://controller.example.com/restconf",
            "data/ietf-interfaces:interfaces",
            None,
            None,
            auth_type="api_key",
            token="k-123",
        )
    assert res2.success is True
    call_headers2 = fake_client.__enter__.return_value.request.call_args.kwargs["headers"]
    assert call_headers2["X-API-Key"] == "k-123"


# ---------------------------------------------------------------------------
# 2. Validation Engine & Config Intents (NX-OS, IOS-XR, Junos stanzas, JSON)
# ---------------------------------------------------------------------------


def test_validation_engine_and_intents_for_modern_platforms():
    nxos_cfg = "feature bgp\nvpc domain 10\ninterface Ethernet1/1\n no shutdown\n"
    assert validation_engine.validate_syntax(nxos_cfg, vendor="cisco").passed is True

    xr_cfg = "router bgp 65001\n interface GigabitEthernet0/0/0/0\ncommit\n"
    assert validation_engine.validate_syntax(xr_cfg, vendor="cisco").passed is True

    junos_ok = "interfaces {\n    et-0/0/0 {\n        description uplink;\n    }\n}\n"
    assert validation_engine.validate_syntax(junos_ok, vendor="juniper").passed is True

    junos_bad = "interfaces {\n    et-0/0/0 {\n        description uplink;\n"
    res_bad = validation_engine.validate_syntax(junos_bad, vendor="juniper")
    assert res_bad.passed is False

    json_cfg = '{"ssids": [{"number": 0, "name": "Corp-6G"}]}'
    assert validation_engine.validate_syntax(json_cfg, vendor="meraki").passed is True

    rendered = render_intent(
        ConfigIntent(
            kind=IntentKind.SET_INTERFACE_DESCRIPTION,
            params={"interface": "GigabitEthernet0/0/0/0", "description": "PE-UPLINK"},
        ),
        IntentVendor.CISCO_IOSXR,
    )
    assert "GigabitEthernet0/0/0/0" in rendered
    assert "description PE-UPLINK" in rendered


# ---------------------------------------------------------------------------
# 3. SNMP Fallbacks (CISCO-ENTITY-SENSOR-MIB, Junos SRX/RE0) & Discovery
# ---------------------------------------------------------------------------


def test_snmp_entity_sensor_and_junos_srx_fallbacks(monkeypatch):
    def fake_get(ip, auth, oid, timeout):
        if oid == snmp_service.OIDS["sysUpTime"]:
            return "999900"
        return None

    def fake_walk(ip, auth, base_oid, timeout):
        return {
            snmp_service.OIDS["cpu_5min"]: {"1": "18"},
            snmp_service.OIDS["mem_used"]: {"1": "400"},
            snmp_service.OIDS["mem_free"]: {"1": "600"},
            "1.3.6.1.4.1.9.9.91.1.1.1.1.1": {"1001": "8"},
            "1.3.6.1.4.1.9.9.91.1.1.1.1.4": {"1001": "39"},
        }.get(base_oid, {})

    monkeypatch.setattr(snmp_service, "_get_via_pysnmp", fake_get)
    monkeypatch.setattr(snmp_service, "_walk", fake_walk)
    monkeypatch.setattr(
        snmp_service,
        "walk_interface_stats",
        lambda ip, auth, timeout=3.0: {"errors": 0, "octets_total": 100, "speed_bps": 1000, "interface_count": 1, "per_interface": []},
    )
    m_cisco = snmp_service.poll_health(
        "10.0.0.10", SnmpAuthConfig(version="v2c", community="public"), vendor="cisco"
    )
    assert m_cisco.reachable is True
    assert m_cisco.temperature_celsius == 39.0

    # Juniper SRX SPU CPU fallback + PEM power match
    def fake_walk_junos(ip, auth, base_oid, timeout):
        return {
            snmp_service.JUNIPER_OIDS["descr"]: {"0": "Chassis", "5": "PEM 0"},
            snmp_service.JUNIPER_OIDS["state"]: {"0": "2", "5": "2"},
            "1.3.6.1.4.1.2636.3.39.1.12.1.1.1.4": {"0": "44"},
        }.get(base_oid, {})

    monkeypatch.setattr(snmp_service, "_walk", fake_walk_junos)
    m_junos = snmp_service.poll_health(
        "10.0.0.11", SnmpAuthConfig(version="v2c", community="public"), vendor="juniper"
    )
    assert m_junos.cpu_utilization_pct == 44.0
    assert m_junos.power_supply_status == "ok"


def test_discovery_sysdescr_and_oui_modern_vendors():
    assert network_discovery_service._guess_vendor("Cisco IOS Software [Cupertino], C9800 Software", None) == "cisco"
    assert network_discovery_service._guess_vendor("Meraki MR57 Cloud Managed AP", None) == "meraki"
    assert network_discovery_service._guess_vendor("Juniper Mist AP45", None) == "mist"
    assert network_discovery_service._guess_vendor("Juniper Networks Junos OS Evolved", None) == "juniper"
    assert oui_lookup.lookup_oui("00:18:0A:11:22:33") == "Cisco Meraki"
    assert oui_lookup.lookup_oui("5C:5B:35:AA:BB:CC") == "Juniper Mist"
    assert oui_lookup.lookup_oui("74:83:C2:12:34:56") == "Ubiquiti"


# ---------------------------------------------------------------------------
# 4. Wireless Wi-Fi 6E/7 (6 GHz), C9800 RESTCONF, Meraki/Mist, Aruba, UniFi
# ---------------------------------------------------------------------------


def test_wireless_c9800_and_cloud_and_6g_summary(db_session, monkeypatch):
    tenant = Tenant(id=uuid.uuid4(), name="WLCorp", slug="wlcorp")
    db_session.add(tenant)
    db_session.flush()

    c9800 = Device(
        id=uuid.uuid4(),
        tenant_id=tenant.id,
        hostname="wlc-c9800-01",
        ip_address="10.10.1.5",
        vendor=DeviceVendor.CISCO,
        platform="C9800 IOS-XE",
        supports_restconf=True,
        restconf_url="https://10.10.1.5:443/restconf",
        ssh_username="admin",
    )
    meraki_ctrl = Device(
        id=uuid.uuid4(),
        tenant_id=tenant.id,
        hostname="meraki-hq",
        ip_address="api.meraki.com",
        vendor=DeviceVendor.MERAKI,
        cloud_provider="meraki",
        cloud_resource_id="N_123456",
        supports_cloud_api=True,
    )
    db_session.add_all([c9800, meraki_ctrl])
    db_session.commit()

    monkeypatch.setattr(credential_service, "get_ssh_password", lambda d: "pw")
    monkeypatch.setattr(credential_service, "get_api_token", lambda d: "meraki-key")

    # C9800 RESTCONF polling
    ap_resp = SimpleNamespace(
        success=True,
        response_body=json.dumps(
            {
                "Cisco-IOS-XE-wireless-ap-oper:capwap-data": [
                    {
                        "wtp-mac": "aa:bb:cc:dd:ee:01",
                        "name": "AP-FL1-01",
                        "ip-addr": "10.10.20.11",
                        "ap-state": {"ap-operation-state": "registered"},
                        "ap-static-info": {"board-data": {"ap-model": "C9166I-B", "wtp-serial-num": "KWC1234"}},
                        "tag-info": {"rf-tag-name": "HQ-6E-RF"},
                    }
                ]
            }
        ),
    )
    wlan_resp = SimpleNamespace(
        success=True,
        response_body=json.dumps(
            {
                "Cisco-IOS-XE-wireless-wlan-cfg:wlan-cfg-entry": [
                    {"wlan-id": 1, "profile-name": "Corp-WiFi6E", "apf-vap-id-data": {"wlan-status": True}}
                ]
            }
        ),
    )
    with patch("app.services.restconf_service.get", side_effect=[ap_resp, wlan_resp]):
        res = wireless_service.poll_wireless_controller(db_session, c9800)

    assert res["protocol"] == "restconf-c9800"
    assert res["ap_count"] == 1
    assert res["ssid_count"] == 1
    ap_row = db_session.query(WirelessAP).filter_by(controller_device_id=c9800.id).one()
    assert ap_row.rf_profile == "HQ-6E-RF"

    # Meraki cloud wireless controller with 6 GHz telemetry
    meraki_discovery = {
        "devices": [
            {
                "serial": "Q2KD-1111",
                "name": "MR57-Lobby",
                "model": "MR57",
                "lanIp": "10.10.30.10",
                "mac": "00:18:0a:aa:bb:01",
                "status": "online",
                "firmware": "MR 30.5",
                "clients": 25,
                "band_2g_clients": 5,
                "band_5g_clients": 12,
                "band_6g_clients": 8,
                "channel_6g": 37,
                "rfProfileId": "rf_prof_6e",
            }
        ],
        "ssids": [{"number": 0, "name": "Meraki-6E", "enabled": True, "authMode": "wpa3"}],
    }
    with patch("app.services.cloud_network_service.discover_meraki_network", return_value=meraki_discovery):
        m_res = wireless_service.poll_wireless_controller(db_session, meraki_ctrl)

    assert m_res["protocol"] == "cloud_meraki"
    assert m_res["ap_count"] == 1
    summary = wireless_service.get_wireless_summary(db_session, meraki_ctrl.id, meraki_ctrl.hostname)
    assert summary["band_6g_clients"] == 8
    assert summary["total_clients"] == 25
    assert isinstance(db_session.query(WirelessSSID).filter_by(controller_device_id=meraki_ctrl.id).one(), WirelessSSID)


# ---------------------------------------------------------------------------
# 5. AWS Services + Credential Secrets Manager + Bedrock LLMScorer + Cloud API
# ---------------------------------------------------------------------------


def test_aws_services_mocked_boto3_and_bedrock_and_secrets(monkeypatch):
    monkeypatch.setattr(settings, "AWS_REGION", "us-west-2")
    monkeypatch.setattr(settings, "AWS_SECRETS_MANAGER_ENABLED", True)
    monkeypatch.setattr(settings, "AWS_TELEMETRY_S3_BUCKET", "netguard-telemetry-archive")
    monkeypatch.setattr(settings, "RISK_ENGINE_LLM_PROVIDER", "bedrock")

    ec2_mock = MagicMock()
    ec2_mock.describe_vpcs.return_value = {
        "Vpcs": [{"VpcId": "vpc-111", "CidrBlock": "10.50.0.0/16", "State": "available", "OwnerId": "123456789012", "Tags": [{"Key": "Name", "Value": "prod-vpc"}]}]
    }
    ec2_mock.describe_transit_gateways.return_value = {
        "TransitGateways": [{"TransitGatewayId": "tgw-222", "State": "available", "OwnerId": "123456789012", "Tags": [{"Key": "Name", "Value": "core-tgw"}]}]
    }
    ec2_mock.describe_vpn_connections.return_value = {"VpnConnections": []}
    ec2_mock.describe_instances.return_value = {
        "Reservations": [
            {
                "Instances": [
                    {
                        "InstanceId": "i-0c8000v",
                        "InstanceType": "c5.xlarge",
                        "PrivateIpAddress": "10.50.1.5",
                        "State": {"Name": "running"},
                        "Tags": [{"Key": "Name", "Value": "edge-c8000v"}, {"Key": "netguard:role", "Value": "network-appliance"}],
                    }
                ]
            }
        ]
    }
    nfw_mock = MagicMock()
    nfw_mock.list_firewalls.return_value = {"Firewalls": []}

    ssm_mock = MagicMock()
    ssm_mock.send_command.return_value = {"Command": {"CommandId": "cmd-1"}}
    ssm_mock.get_command_invocation.return_value = {
        "Status": "Success",
        "StandardOutputContent": "hostname edge-c8000v\n",
        "StandardErrorContent": "",
    }

    s3_mock = MagicMock()
    bedrock_mock = MagicMock()
    bedrock_mock.converse.return_value = {
        "output": {
            "message": {
                "content": [
                    {"text": '{"findings": ["BGP AS path impact"], "additional_risk_points": 22}'}
                ]
            }
        }
    }
    sm_mock = MagicMock()
    sm_mock.get_secret_value.return_value = {"SecretString": json.dumps({"api_token": "sm-token-xyz"})}

    def _client_factory(service_name, region=None):
        return {
            "ec2": ec2_mock,
            "network-firewall": nfw_mock,
            "ssm": ssm_mock,
            "s3": s3_mock,
            "bedrock-runtime": bedrock_mock,
            "secretsmanager": sm_mock,
        }[service_name]

    with patch("app.services.aws_service.is_available", return_value=True), patch(
        "app.services.aws_service._boto_client", side_effect=_client_factory
    ), patch("app.services.aws_service.time.sleep"):
        resources = aws_service.discover_network_resources(region="us-west-2")
        assert {r["device_type"] for r in resources} == {"cloud-vpc", "cloud-router", "router"}
        ec2_res = next(r for r in resources if r["cloud_resource_id"] == "i-0c8000v")
        assert ec2_res["vendor"] == "cisco"
        assert ec2_res["supports_ssm"] is True

        ok, stdout, err = aws_service.ssm_run_command("i-0c8000v", ["show version"], region="us-west-2")
        assert ok is True and "edge-c8000v" in stdout and err is None

        s3_res = aws_service.archive_records_to_s3([{"src_ip": "10.0.0.1", "bytes": 500}], "flows")
        assert s3_res is not None
        assert s3_res.startswith("s3://netguard-telemetry-archive/")
        assert s3_res.endswith(".jsonl.gz")
        put_body = s3_mock.put_object.call_args.kwargs["Body"]
        raw = gzip.GzipFile(fileobj=io.BytesIO(put_body)).read().decode("utf-8")
        assert '"src_ip": "10.0.0.1"' in raw

        # Secrets Manager lookup in credential_service
        dev_stub = SimpleNamespace(
            id=uuid.uuid4(),
            hostname="meraki-hq",
            cloud_provider="meraki",
            ssh_credential_ref="meraki-hq",
            api_token_encrypted=None,
        )
        assert credential_service.get_api_token(dev_stub) == "sm-token-xyz"

        # Bedrock LLMScorer
        scorer = LLMScorer()
        scored = scorer.score(
            "router bgp 65001\n neighbor 10.0.0.2 remote-as 65100\n",
            current_config="router bgp 65001\n",
        )
        assert scored.llm_applied is True
        assert scored.llm_error is None
        assert "BGP AS path impact" in scored.findings
        assert scored.risk_score >= 22


def test_cloud_api_routes_and_device_cloud_credentials(api_client, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "CLOUD_FEATURES_ENABLED", True)
    client, SessionLocal, tenant_id = api_client

    caps = client.get("/api/v1/cloud/capabilities")
    assert caps.status_code == 200
    assert "aws" in caps.json()["supported_cloud_vendors"]

    fake_resources = [
        {
            "hostname": "aws-tgw-core",
            "ip_address": "169.254.0.1",
            "vendor": "aws",
            "platform": "AWS Transit Gateway",
            "device_type": "aws_tgw",
            "model": "TransitGateway",
            "cloud_provider": "aws",
            "cloud_region": "us-east-1",
            "cloud_account_id": "123456789012",
            "cloud_resource_id": "tgw-098765",
            "supports_ssm": False,
        }
    ]
    with patch("app.services.aws_service.discover_network_resources", return_value=fake_resources):
        imp = client.post("/api/v1/cloud/aws/import", json={"region": "us-east-1"})
    assert imp.status_code == 200
    body = imp.json()
    assert len(body) == 1
    assert body[0]["cloud_resource_id"] == "tgw-098765"
    assert body[0]["supports_cloud_api"] is True
    dev_id = body[0]["id"]

    cred_resp = client.post(
        f"/api/v1/devices/{dev_id}/cloud-credentials",
        json={
            "cloud_provider": "aws",
            "cloud_region": "us-east-1",
            "api_token": "tok-super-secret",
        },
    )
    assert cred_resp.status_code == 200
    assert cred_resp.json()["api_token_configured"] is True

    db = SessionLocal()
    try:
        stored = db.get(Device, uuid.UUID(dev_id))
        assert stored is not None
        assert stored.api_token_encrypted is not None
        assert credential_service.get_api_token(stored) == "tok-super-secret"
    finally:
        db.close()


def test_secrets_ttl_cache_and_invalidation_and_cloudwatch_batch(monkeypatch):
    monkeypatch.setattr(settings, "AWS_SECRETS_CACHE_TTL_SECONDS", 60)

    sm_mock = MagicMock()
    sm_mock.get_secret_value.side_effect = [
        {"SecretString": json.dumps({"api_token": "cached-v1"})},
        {"SecretString": json.dumps({"api_token": "fresh-v2"})},
    ]

    ec2_mock = MagicMock()
    ec2_mock.describe_instances.return_value = {
        "Reservations": [
            {
                "Instances": [
                    {
                        "InstanceId": "i-batch123",
                        "State": {"Name": "running"},
                        "NetworkInterfaces": [{"NetworkInterfaceId": "eni-1", "Status": "in-use", "PrivateIpAddress": "10.0.1.10"}],
                    }
                ]
            }
        ]
    }
    cw_mock = MagicMock()
    cw_mock.get_metric_data.return_value = {
        "MetricDataResults": [
            {"Id": "cpu", "Values": [27.5]},
            {"Id": "b_in", "Values": [1024.0]},
            {"Id": "b_out", "Values": [2048.0]},
        ]
    }

    def _client_factory(service_name, region=None):
        return {"secretsmanager": sm_mock, "ec2": ec2_mock, "cloudwatch": cw_mock}[service_name]

    with patch("app.services.aws_service.is_available", return_value=True), patch(
        "app.services.aws_service._boto_client", side_effect=_client_factory
    ):
        aws_service.invalidate_secret_cache()
        assert aws_service.get_secret_value("netguard/devices/demo") == {"api_token": "cached-v1"}
        assert aws_service.get_secret_value("netguard/devices/demo") == {"api_token": "cached-v1"}
        assert sm_mock.get_secret_value.call_count == 1

        aws_service.put_secret_value("netguard/devices/demo", {"api_token": "fresh-v2"})
        assert aws_service.get_secret_value("netguard/devices/demo") == {"api_token": "fresh-v2"}
        assert sm_mock.get_secret_value.call_count == 2

        ec2_dev = SimpleNamespace(cloud_region="us-east-1", cloud_resource_id="i-batch123")
        health = aws_service.poll_aws_device_health(ec2_dev)
        assert health["reachable"] is True
        assert health["cpu_utilization_pct"] == 27.5
        assert health["in_octets"] == 1024
        assert health["out_octets"] == 2048
        cw_mock.get_metric_data.assert_called_once()
        cw_mock.get_metric_statistics.assert_not_called()


def test_juniper_snmp_walks_descr_and_state_only_once(monkeypatch):
    walk_counts: dict[str, int] = {}

    def counting_get(ip, auth, oid, timeout):
        return "555500" if oid == snmp_service.OIDS["sysUpTime"] else None

    def counting_walk(ip, auth, base_oid, timeout):
        walk_counts[base_oid] = walk_counts.get(base_oid, 0) + 1
        return {
            snmp_service.JUNIPER_OIDS["descr"]: {"0": "Chassis", "2": "Routing Engine 0", "3": "Fan Tray 0", "4": "PEM 0"},
            snmp_service.JUNIPER_OIDS["cpu"]: {"2": "31"},
            snmp_service.JUNIPER_OIDS["buffer"]: {"2": "54"},
            snmp_service.JUNIPER_OIDS["temperature"]: {"2": "38"},
            snmp_service.JUNIPER_OIDS["state"]: {"3": "2", "4": "2"},
        }.get(base_oid, {})

    monkeypatch.setattr(snmp_service, "_get_via_pysnmp", counting_get)
    monkeypatch.setattr(snmp_service, "_walk", counting_walk)
    monkeypatch.setattr(
        snmp_service,
        "walk_interface_stats",
        lambda ip, auth, timeout=3.0: {"errors": 0, "octets_total": 0, "speed_bps": 1000, "interface_count": 1, "per_interface": []},
    )
    res = snmp_service.poll_health("10.0.0.12", SnmpAuthConfig(version="v2c", community="public"), vendor="juniper")
    assert res.cpu_utilization_pct == 31.0
    assert res.memory_utilization_pct == 54.0
    assert res.temperature_celsius == 38.0
    assert res.fan_status == "ok"
    assert res.power_supply_status == "ok"
    assert walk_counts[snmp_service.JUNIPER_OIDS["descr"]] == 1
    assert walk_counts[snmp_service.JUNIPER_OIDS["state"]] == 1


def test_multi_region_batch_cloud_and_wireless_fleet_and_sweep(api_client, monkeypatch):
    from app import tasks
    from app.core.config import settings

    monkeypatch.setattr(settings, "CLOUD_FEATURES_ENABLED", True)
    client, SessionLocal, tenant_id = api_client

    with patch(
        "app.services.aws_service.discover_network_resources",
        side_effect=lambda region=None, include_ec2_appliances=True: [
            {"hostname": f"vpc-{region}", "cloud_region": region, "cloud_resource_id": f"vpc-{region}"}
        ],
    ):
        resp = client.post("/api/v1/cloud/aws/discover-multi-region", json={"regions": ["us-east-1", "us-west-2"]})
    assert resp.status_code == 200
    assert resp.json()["count"] == 2

    db = SessionLocal()
    try:
        aws_dev = Device(
            id=uuid.uuid4(),
            tenant_id=tenant_id,
            hostname="aws-vpn-edge",
            ip_address="169.254.0.2",
            vendor=DeviceVendor.AWS,
            cloud_provider="aws",
            cloud_region="us-east-1",
            cloud_resource_id="vpn-abc",
            supports_cloud_api=True,
            supports_snmp=False,
        )
        plain_dev = Device(
            id=uuid.uuid4(),
            tenant_id=tenant_id,
            hostname="plain-no-poll",
            ip_address="10.99.99.99",
            vendor=DeviceVendor.LINUX,
            supports_cloud_api=False,
            supports_snmp=False,
        )
        db.add_all([aws_dev, plain_dev])
        db.commit()
        aws_dev_id = str(aws_dev.id)
    finally:
        db.close()

    with patch(
        "app.services.aws_service.poll_aws_device_health",
        return_value={"reachable": True, "cpu_utilization_pct": None, "in_octets": 100, "out_octets": 200, "interface_errors": 0, "interfaces": []},
    ):
        batch_resp = client.post("/api/v1/cloud/health/poll-batch")
    assert batch_resp.status_code == 200
    assert batch_resp.json()["count"] == 1
    assert batch_resp.json()["results"][0]["success"] is True

    with patch("app.api.wireless._do_poll_fleet") as mock_fleet:
        wl_resp = client.post("/api/v1/wireless/poll-fleet")
    assert wl_resp.status_code == 200
    assert wl_resp.json()["controller_count"] == 1
    mock_fleet.assert_called_once()

    db2 = SessionLocal()
    try:
        with patch("app.tasks.SessionLocal", return_value=db2), patch.object(
            db2, "close", lambda: None
        ), patch("app.tasks.snmp_poll_task.apply_async") as mock_apply:
            enqueued = tasks.run_snmp_poll_sweep_task()
        assert enqueued == 1
        assert mock_apply.call_args.kwargs["args"] == [aws_dev_id]
    finally:
        db2.close()


class _FakeRedis:
    def __init__(self):
        self.store: dict[str, str] = {}

    def get(self, key: str):
        return self.store.get(key)

    def setex(self, key: str, ttl: int, val: str):
        self.store[key] = val

    def delete(self, *keys: str):
        for k in keys:
            self.store.pop(k, None)

    def scan_iter(self, pattern: str, count: int = 100):
        prefix = pattern.rstrip("*")
        return [k for k in list(self.store.keys()) if k.startswith(prefix)]


def test_redis_session_fast_path_and_revocation(db_session):
    from fastapi import HTTPException

    from app.core.security import create_access_token
    from app.services import redis_cache

    tenant = Tenant(id=uuid.uuid4(), name="RedisCorp", slug="rediscorp")
    user = User(
        id=uuid.uuid4(),
        email="sess@rediscorp.test",
        full_name="Session Tester",
        hashed_password="x",
        role=UserRole.NETWORK_ADMIN,
        tenant_id=tenant.id,
    )
    db_session.add_all([tenant, user])
    db_session.commit()

    fake_redis = _FakeRedis()
    sid = str(uuid.uuid4())
    tok = create_access_token(subject=user.email, role=user.role.value, session_id=sid)

    with patch("app.services.redis_cache._get_client", return_value=fake_redis):
        redis_cache.mark_session_active(sid, str(user.id))
        assert redis_cache.is_session_active(sid) is True

        # Active Redis cache hit lets auth pass without needing a RefreshToken row in Postgres
        resolved = get_current_user(token=tok, db=db_session)
        assert resolved.email == user.email

        # Revocation in Redis rejects immediately even before JWT expires
        redis_cache.mark_session_revoked(sid)
        assert redis_cache.is_session_active(sid) is False
        with pytest.raises(HTTPException) as exc:
            get_current_user(token=tok, db=db_session)
        assert exc.value.status_code == 401


def test_redis_metric_cache_and_vm_6g_cloud_batch_sparklines():
    from app.core import vm_client
    from app.services import redis_cache

    fake_redis = _FakeRedis()
    dev_id = uuid.uuid4()
    now = datetime.datetime(2026, 12, 16, 10, 0, 0, tzinfo=datetime.timezone.utc)

    with patch("app.services.redis_cache._get_client", return_value=fake_redis), patch(
        "app.core.vm_client._write_samples"
    ) as mock_write:
        vm_client.write_device_poll(
            dev_id,
            "core-rtr-01",
            now,
            {
                "cpu_utilization_pct": 24.5,
                "memory_utilization_pct": 61.0,
                "health_score": 95,
                "health_color": "green",
            },
        )
        assert mock_write.called

        # Subsequent latest_device_metrics hits Redis directly without VictoriaMetrics query
        with patch("app.core.vm_client._instant_query") as mock_q:
            cached = vm_client.latest_device_metrics(dev_id)
            mock_q.assert_not_called()
        assert cached is not None
        assert cached["cpu_utilization_pct"] == 24.5
        assert cached["health_color"] == "green"

        # Verify 6 GHz wireless AP metrics & AWS cloud metrics export to VictoriaMetrics
        vm_client.write_ap_polls(
            dev_id,
            "wlc-01",
            now,
            [{"ap_id": "ap-1", "ap_name": "AP-Lobby", "client_count": 30, "band_6g_clients": 12, "channel_util_6g": 28}],
        )
        ap_samples = mock_write.call_args.args[0]
        ap_metric_names = {s[0] for s in ap_samples}
        assert "netguard_ap_band_6g_clients" in ap_metric_names
        assert "netguard_ap_channel_util_6g" in ap_metric_names

        vm_client.write_cloud_poll(
            dev_id,
            "aws-vpn-01",
            "aws",
            now,
            {"in_octets": 4096, "out_octets": 8192, "tunnel_up_count": 2, "tunnel_total_count": 2},
        )
        cloud_samples = mock_write.call_args.args[0]
        cloud_names = {s[0] for s in cloud_samples}
        assert "netguard_cloud_tunnel_up_count" in cloud_names
        assert "netguard_cloud_in_octets" in cloud_names

        with patch("app.core.vm_client._get_client"):
            vm_client.delete_device_series(dev_id)
        assert redis_cache.get_cached_device_metric(dev_id) is None

    # Batch sparkline query across 2 devices in 1 regex query
    dev2 = uuid.uuid4()
    fake_series = [
        {"metric": {"device_id": str(dev_id)}, "values": [[1700000000, "10.0"], [1700000060, "20.0"]]},
        {"metric": {"device_id": str(dev2)}, "values": [[1700000000, "55.0"], [1700000060, "65.0"]]},
    ]
    with patch("app.core.vm_client._range_query", return_value=fake_series) as mock_rq:
        sparks = vm_client.batch_device_sparklines([dev_id, dev2], "cpu_utilization_pct", now, now, 60)
    mock_rq.assert_called_once()
    assert sparks[dev_id] == [10.0, 20.0]
    assert sparks[dev2] == [55.0, 65.0]


