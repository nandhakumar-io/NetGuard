"""Security regression tests for auth/RBAC gaps, upload bounds, probe guards, and HTTP hardening."""
from __future__ import annotations

import asyncio
import uuid
from unittest.mock import patch

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api import captures as captures_api
from app.api import devices as devices_api
from app.api import wireless as wireless_api
from app.core.config import Settings, settings
from app.core.database import Base, get_db
from app.core.deps import get_current_user
from app.main import app
from app.models.device import Device, DeviceStatus, DeviceVendor
from app.models.device_gateway_settings import SETTINGS_ROW_ID, DeviceGatewaySettings
from app.models.device_status_history import DeviceStatusHistory
from app.models.tenant import Tenant
from app.models.user import User, UserRole
from app.schemas.device import DeviceUpdate
from app.schemas.device_job import DeviceJobResult
from app.services import capture_service, device_job_service
from app.services.device_job_service import DeviceJobFailedError


@pytest.fixture()
def test_env():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine)
    db = Session()
    tenant = Tenant(id=uuid.uuid4(), name="SecCorp", slug="seccorp")
    db.add(tenant)
    db.commit()

    def _override_db():
        s = Session()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = _override_db
    try:
        yield TestClient(app), Session, tenant
    finally:
        app.dependency_overrides.clear()
        db.close()


def _make_user(role: UserRole, tenant_id) -> User:
    return User(
        id=uuid.uuid4(),
        email=f"{role.value}@seccorp.test",
        full_name=role.value,
        hashed_password="x",
        role=role,
        is_active="true",
        tenant_id=tenant_id,
    )


def test_previously_unguarded_endpoints_require_auth(test_env):
    client, _Session, _tenant = test_env
    fake_id = str(uuid.uuid4())
    cases = [
        ("GET", "/api/v1/dashboard/summary"),
        ("GET", "/api/v1/dashboard/timeline"),
        ("GET", f"/api/v1/devices/{fake_id}/discovery/cached"),
        ("GET", "/api/v1/wireless/controllers"),
        ("GET", f"/api/v1/wireless/summary/{fake_id}"),
        ("GET", "/api/v1/wireless/aps"),
        ("GET", "/api/v1/wireless/unregistered-aps"),
        ("GET", "/api/v1/wireless/aps/vendors"),
        ("POST", "/api/v1/wireless/aps"),
        ("PATCH", f"/api/v1/wireless/aps/{fake_id}"),
        ("PATCH", f"/api/v1/wireless/aps/{fake_id}/snmp-credentials"),
        ("DELETE", f"/api/v1/wireless/aps/{fake_id}"),
        ("GET", "/api/v1/wireless/ssids"),
        ("GET", "/api/v1/wireless/ssids/weak-security"),
        ("GET", f"/api/v1/wireless/aps/{fake_id}/history"),
        ("POST", f"/api/v1/wireless/aps/{fake_id}/check"),
        ("POST", f"/api/v1/wireless/poll/{fake_id}"),
        ("POST", "/api/v1/wireless/poll-fleet"),
    ]
    for method, path in cases:
        resp = client.request(method, path)
        assert resp.status_code == 401, f"{method} {path} returned {resp.status_code} instead of 401"


def test_wireless_writes_and_polls_require_network_admin(test_env):
    client, _Session, tenant = test_env
    auditor = _make_user(UserRole.AUDITOR, tenant.id)
    app.dependency_overrides[get_current_user] = lambda: auditor

    assert client.get("/api/v1/wireless/aps").status_code == 200
    assert client.get("/api/v1/wireless/aps/vendors").status_code == 200

    fake_id = str(uuid.uuid4())
    for method, path, kwargs in [
        ("POST", "/api/v1/wireless/aps", {"json": {"ap_name": "rogue", "vendor": "other"}}),
        ("PATCH", f"/api/v1/wireless/aps/{fake_id}/snmp-credentials", {"json": {"snmp_version": "v2c", "snmp_community": "pub"}}),
        ("DELETE", f"/api/v1/wireless/aps/{fake_id}", {}),
        ("POST", f"/api/v1/wireless/aps/{fake_id}/check", {}),
        ("POST", f"/api/v1/wireless/poll/{fake_id}", {}),
        ("POST", "/api/v1/wireless/poll-fleet", {}),
    ]:
        resp = client.request(method, path, **kwargs)
        assert resp.status_code == 403, f"{method} {path} returned {resp.status_code} instead of 403"


def test_cached_discovery_enforces_tenant_isolation(test_env):
    client, Session, tenant = test_env
    other_tenant = Tenant(id=uuid.uuid4(), name="Other", slug="other")
    db = Session()
    db.add(other_tenant)
    other_dev = Device(
        id=uuid.uuid4(),
        hostname="other-sw",
        ip_address="10.2.2.2",
        vendor=DeviceVendor.JUNIPER,
        tenant_id=other_tenant.id,
    )
    db.add(other_dev)
    db.commit()
    other_dev_id = str(other_dev.id)
    db.close()

    scoped_user = _make_user(UserRole.NOC_ENGINEER, tenant.id)
    app.dependency_overrides[get_current_user] = lambda: scoped_user
    resp = client.get(f"/api/v1/devices/{other_dev_id}/discovery/cached")
    assert resp.status_code == 404


def test_bulk_credential_rotation_is_limited_to_user_tenant(test_env):
    client, Session, tenant = test_env
    other_tenant = Tenant(id=uuid.uuid4(), name="Other", slug="other")
    db = Session()
    db.add(other_tenant)
    db.commit()
    own_device = Device(
        id=uuid.uuid4(),
        hostname="own-sw",
        ip_address="10.1.1.1",
        vendor=DeviceVendor.CISCO,
        tenant_id=tenant.id,
    )
    other_device = Device(
        id=uuid.uuid4(),
        hostname="other-sw",
        ip_address="10.2.2.2",
        vendor=DeviceVendor.JUNIPER,
        tenant_id=other_tenant.id,
    )
    db.add_all([own_device, other_device])
    db.commit()
    own_id, other_id = str(own_device.id), str(other_device.id)
    db.close()

    admin = _make_user(UserRole.NETWORK_ADMIN, tenant.id)
    app.dependency_overrides[get_current_user] = lambda: admin
    response = client.post(
        "/api/v1/devices/bulk",
        json={
            "device_ids": [own_id, other_id],
            "action": "rotate_credentials",
            "params": {"ssh_password": "updated-secret"},
        },
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["affected_device_ids"] == [own_id]
    assert payload["failed"] == {other_id: "Device not found"}

    db = Session()
    assert db.get(Device, uuid.UUID(own_id)).ssh_password_encrypted
    assert db.get(Device, uuid.UUID(other_id)).ssh_password_encrypted is None
    db.close()


def test_bulk_diagnostics_are_bounded_and_reject_arbitrary_commands(test_env):
    client, _Session, tenant = test_env
    app.dependency_overrides[get_current_user] = lambda: _make_user(UserRole.NOC_ENGINEER, tenant.id)

    over_limit = client.post(
        "/api/v1/devices/bulk/diagnostics",
        json={"device_ids": [str(uuid.uuid4()) for _ in range(11)], "operation": "get_facts"},
    )
    arbitrary_command = client.post(
        "/api/v1/devices/bulk/diagnostics",
        json={
            "device_ids": [str(uuid.uuid4())],
            "operation": "get_facts",
            "command": "show running-config",
        },
    )
    mutating_operation = client.post(
        "/api/v1/devices/bulk/diagnostics",
        json={"device_ids": [str(uuid.uuid4())], "operation": "deploy_config"},
    )

    assert over_limit.status_code == 422
    assert arbitrary_command.status_code == 422
    assert mutating_operation.status_code == 422


def test_bulk_diagnostics_is_tenant_scoped_and_reports_partial_results(test_env, monkeypatch):
    client, Session, tenant = test_env
    other_tenant = Tenant(id=uuid.uuid4(), name="Other", slug="other")
    db = Session()
    db.add(other_tenant)
    own_success = Device(
        id=uuid.uuid4(),
        hostname="own-success",
        ip_address="10.1.1.1",
        vendor=DeviceVendor.CISCO,
        tenant_id=tenant.id,
    )
    own_failure = Device(
        id=uuid.uuid4(),
        hostname="own-failure",
        ip_address="10.1.1.2",
        vendor=DeviceVendor.CISCO,
        tenant_id=tenant.id,
    )
    other_device = Device(
        id=uuid.uuid4(),
        hostname="other-tenant",
        ip_address="10.2.2.2",
        vendor=DeviceVendor.JUNIPER,
        tenant_id=other_tenant.id,
    )
    db.add_all([own_success, own_failure, other_device])
    db.commit()
    ids = [str(own_success.id), str(own_failure.id), str(other_device.id)]
    db.close()

    calls: list[str] = []

    async def fake_submit_job(**kwargs):
        calls.append(kwargs["device_id"])
        if kwargs["device_id"] == str(own_failure.id):
            raise DeviceJobFailedError("device unavailable")
        return DeviceJobResult(
            job_id="job-1",
            success=True,
            output="x" * 20_001,
            executed_at="2025-01-01T00:00:00Z",
            protocol="ssh",
            execution_time_ms=12.5,
        )

    monkeypatch.setattr(device_job_service, "submit_job", fake_submit_job)
    app.dependency_overrides[get_current_user] = lambda: _make_user(UserRole.NOC_ENGINEER, tenant.id)
    response = client.post(
        "/api/v1/devices/bulk/diagnostics",
        json={"device_ids": ids, "operation": "get_facts"},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["succeeded_count"] == 1
    assert payload["failed_count"] == 2
    assert set(calls) == {str(own_success.id), str(own_failure.id)}
    results = {result["device_id"]: result for result in payload["results"]}
    assert results[str(own_success.id)]["output_truncated"] is True
    assert len(results[str(own_success.id)]["output"]) == 20_000
    assert results[str(own_failure.id)]["error"] == "device unavailable"
    assert results[str(other_device.id)]["error"] == "Device not found or outside your tenant"


def test_gateway_poll_concurrency_is_global_and_msp_staff_only(test_env):
    client, Session, tenant = test_env
    tenant_admin = _make_user(UserRole.NETWORK_ADMIN, tenant.id)
    app.dependency_overrides[get_current_user] = lambda: tenant_admin

    endpoint = "/api/v1/device-gateway-settings/snmp-polling"
    assert client.get(endpoint).status_code == 403

    msp_admin = _make_user(UserRole.NETWORK_ADMIN, tenant.id)
    msp_admin.is_msp_staff = True
    app.dependency_overrides[get_current_user] = lambda: msp_admin

    initial = client.get(endpoint)
    assert initial.status_code == 200
    assert initial.json()["max_concurrent_polls"] == 32

    updated = client.put(endpoint, json={"max_concurrent_polls": 8})
    assert updated.status_code == 200
    assert updated.json()["effective_max_concurrent_polls"] == 8

    db = Session()
    row = db.get(DeviceGatewaySettings, SETTINGS_ROW_ID)
    assert row.max_concurrent_polls == 8
    db.close()

    invalid = client.put(endpoint, json={"max_concurrent_polls": 33})
    assert invalid.status_code == 422


def test_device_update_is_limited_to_user_tenant(test_env):
    _client, Session, tenant = test_env
    other_tenant = Tenant(id=uuid.uuid4(), name="Other", slug="other")
    db = Session()
    db.add(other_tenant)
    db.commit()
    other_device = Device(
        id=uuid.uuid4(),
        hostname="other-sw",
        ip_address="10.2.2.2",
        vendor=DeviceVendor.JUNIPER,
        tenant_id=other_tenant.id,
    )
    db.add(other_device)
    db.commit()

    admin = _make_user(UserRole.NETWORK_ADMIN, tenant.id)
    with pytest.raises(HTTPException) as exc:
        devices_api.update_device(
            device_id=other_device.id,
            payload=DeviceUpdate(site="unauthorized"),
            db=db,
            current_user=admin,
            _opa=admin,
            tenant_id=tenant.id,
        )
    assert exc.value.status_code == 404
    db.refresh(other_device)
    assert other_device.site is None
    db.close()


def test_device_degraded_status_is_an_operator_override(test_env, monkeypatch):
    _client, Session, tenant = test_env
    device = Device(
        id=uuid.uuid4(),
        hostname="manual-degraded-sw",
        ip_address="10.2.2.3",
        vendor=DeviceVendor.CISCO,
        tenant_id=tenant.id,
        status=DeviceStatus.ONLINE,
    )
    db = Session()
    db.add(device)
    db.commit()
    admin = _make_user(UserRole.NETWORK_ADMIN, tenant.id)
    monkeypatch.setattr(devices_api.event_bus, "publish_event", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(devices_api.audit_service, "record_event", lambda *_args, **_kwargs: None)

    marked = devices_api.update_device(
        device_id=device.id,
        payload=DeviceUpdate(manual_degraded=True),
        db=db,
        current_user=admin,
        _opa=admin,
        tenant_id=tenant.id,
    )
    assert marked.status == DeviceStatus.DEGRADED
    assert marked.manual_degraded is True

    cleared = devices_api.update_device(
        device_id=device.id,
        payload=DeviceUpdate(manual_degraded=False),
        db=db,
        current_user=admin,
        _opa=admin,
        tenant_id=tenant.id,
    )
    assert cleared.status == DeviceStatus.ONLINE
    assert cleared.manual_degraded is False
    assert db.query(DeviceStatusHistory).filter(DeviceStatusHistory.device_id == device.id).count() == 2
    db.close()


@pytest.mark.parametrize("bad_ip", ["127.0.0.1", "::1", "169.254.169.254", "0.0.0.0", "224.0.0.1", "not-an-ip"])
def test_wireless_probe_rejects_unsafe_ips(bad_ip: str):
    with pytest.raises(HTTPException) as exc:
        wireless_api._validate_probe_ip(bad_ip)
    assert exc.value.status_code == 422


@pytest.mark.parametrize("good_ip", ["10.10.1.5", "172.16.100.194", "192.168.1.25"])
def test_wireless_probe_allows_valid_device_ips(good_ip: str):
    wireless_api._validate_probe_ip(good_ip)


def test_bounded_upload_stops_reading_and_returns_413():
    class _HugeUpload:
        def __init__(self, limit_bytes: int):
            self.bytes_read = 0
            self._limit_bytes = limit_bytes

        async def read(self, size: int = -1) -> bytes:
            assert size > 0, "upload.read() must be called with a bounded size"
            self.bytes_read += size
            return b"A" * size

    upload = _HugeUpload(limit_bytes=1024)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(captures_api._read_upload_bounded(upload, 1024))
    assert exc.value.status_code == 413
    assert upload.bytes_read <= 1025


def test_capture_download_sets_safe_headers(test_env, tmp_path, monkeypatch):
    client, _Session, tenant = test_env
    admin = _make_user(UserRole.NETWORK_ADMIN, tenant.id)
    app.dependency_overrides[get_current_user] = lambda: admin
    monkeypatch.setattr(settings, "CAPTURE_STORAGE_DIR", str(tmp_path))

    # Minimal valid PCAP header (little-endian, Ethernet, 0 packets)
    import struct

    pcap_hdr = struct.pack("<IHHiIII", 0xA1B2C3D4, 2, 4, 0, 0, 65535, 1)
    saved = capture_service.save_capture_bytes(
        pcap_hdr,
        original_filename='test"evil.pcap',
        source="upload",
        created_by=admin.email,
        tenant_id=str(tenant.id),
    )
    resp = client.get(f"/api/v1/captures/{saved['id']}/download")
    assert resp.status_code == 200
    assert resp.headers.get("x-content-type-options") == "nosniff"
    cd = resp.headers.get("content-disposition", "")
    assert cd.startswith("attachment;")
    assert '"' not in cd.split('filename="', 1)[1].rstrip('"')


def test_validate_production_secrets_rejects_demo_mode_and_short_keys():
    s = Settings(
        ENVIRONMENT="production",
        DEMO_MODE=True,
        SECRET_KEY="short",
        SECRET_ENCRYPTION_KEY="k" * 44,
        DEVICE_JOB_SIGNING_KEY="also-short",
        CORS_ALLOWED_ORIGINS="https://netguard.example.com",
    )
    with pytest.raises(RuntimeError) as exc:
        s.validate_production_secrets()
    msg = str(exc.value)
    assert "DEMO_MODE" in msg
    assert "SECRET_KEY" in msg
    assert "DEVICE_JOB_SIGNING_KEY" in msg

    good = Settings(
        ENVIRONMENT="production",
        DEMO_MODE=False,
        SECRET_KEY="s" * 40,
        SECRET_ENCRYPTION_KEY="k" * 44,
        DEVICE_JOB_SIGNING_KEY="j" * 40,
        CORS_ALLOWED_ORIGINS="https://netguard.example.com",
    )
    good.validate_production_secrets()


def test_security_headers_and_invalid_content_length(test_env):
    client, _Session, _tenant = test_env
    resp = client.get("/health", headers={"X-Forwarded-Proto": "https"})
    assert resp.status_code == 200
    assert resp.headers.get("permissions-policy") == "camera=(), microphone=(), geolocation=()"
    assert resp.headers.get("cross-origin-opener-policy") == "same-origin"
    assert "max-age=31536000" in resp.headers.get("strict-transport-security", "")

    with patch.object(settings, "ENVIRONMENT", "production"):
        resp2 = client.get("/health", headers={"Content-Length": "abc"})
        assert resp2.status_code == 400


def test_cloud_disabled_by_default_and_fabric_wireshark_off(test_env, monkeypatch):
    client, _Session, tenant = test_env
    admin = _make_user(UserRole.NETWORK_ADMIN, tenant.id)
    app.dependency_overrides[get_current_user] = lambda: admin

    assert settings.CLOUD_FEATURES_ENABLED is False
    assert settings.FABRIC_ENABLED is False
    assert settings.WIRESHARK_ENABLED is False

    caps = client.get("/api/v1/cloud/capabilities")
    assert caps.status_code == 200
    assert caps.json()["enabled"] is False

    for path, body in [
        ("/api/v1/cloud/aws/discover", {}),
        ("/api/v1/cloud/aws/discover-multi-region", {}),
        ("/api/v1/cloud/aws/import", {}),
        ("/api/v1/cloud/meraki/discover", {"api_token": "t", "network_id": "n"}),
        ("/api/v1/cloud/mist/discover", {"api_token": "t", "site_id": "s"}),
        ("/api/v1/cloud/aws/archive-telemetry", {"category": "flows"}),
        ("/api/v1/cloud/health/poll-batch", {}),
    ]:
        resp = client.post(path, json=body)
        assert resp.status_code == 404, f"{path} returned {resp.status_code} instead of 404"


def test_refresh_cookie_secure_flag_matches_scheme_and_override(monkeypatch):
    from types import SimpleNamespace

    from app.api import auth as auth_api

    http_req = SimpleNamespace(headers={}, url=SimpleNamespace(scheme="http"))
    https_fwd_req = SimpleNamespace(headers={"x-forwarded-proto": "https"}, url=SimpleNamespace(scheme="http"))
    https_req = SimpleNamespace(headers={}, url=SimpleNamespace(scheme="https"))

    monkeypatch.setattr(settings, "COOKIE_SECURE", None)
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    assert auth_api._should_use_secure_cookie(http_req) is False
    assert auth_api._should_use_secure_cookie(https_fwd_req) is True
    assert auth_api._should_use_secure_cookie(https_req) is True

    monkeypatch.setattr(settings, "COOKIE_SECURE", True)
    assert auth_api._should_use_secure_cookie(http_req) is True

    monkeypatch.setattr(settings, "COOKIE_SECURE", False)
    assert auth_api._should_use_secure_cookie(https_req) is False
