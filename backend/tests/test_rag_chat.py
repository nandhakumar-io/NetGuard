"""Tests for read-only Infrastructure RAG Chat (retrieval, secret redaction, tenant isolation, LLM fallback)."""
from __future__ import annotations

import uuid
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.config import settings
from app.core.database import Base, get_db
from app.core.deps import get_current_user
from app.main import app
from app.models.alert import Alert, AlertSeverity, AlertSource
from app.models.device import Device, DeviceStatus, DeviceVendor
from app.models.discovered_neighbor import DiscoveredNeighbor
from app.models.snapshot import ConfigSnapshot
from app.models.tenant import Tenant
from app.models.user import User, UserRole
from app.services import rag_chat_service
from app.services.snapshot_service import compute_checksum, encrypt_config


@pytest.fixture()
def rag_env():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine)
    db = Session()

    t1 = Tenant(id=uuid.uuid4(), name="Campus", slug="campus")
    t2 = Tenant(id=uuid.uuid4(), name="OtherTenant", slug="other")
    db.add_all([t1, t2])
    db.flush()

    d1 = Device(
        id=uuid.uuid4(),
        tenant_id=t1.id,
        hostname="nmc-core1",
        ip_address="172.16.100.194",
        vendor=DeviceVendor.JUNIPER,
        model="EX4600",
        status=DeviceStatus.DEGRADED,
        block="Academic",
        data_center="DC1",
        rack="R01",
    )
    d2 = Device(
        id=uuid.uuid4(),
        tenant_id=t2.id,
        hostname="secret-other-core",
        ip_address="10.99.0.1",
        vendor=DeviceVendor.CISCO,
        status=DeviceStatus.OFFLINE,
    )
    db.add_all([d1, d2])
    db.flush()

    db.add(
        Alert(
            device_id=d1.id,
            severity=AlertSeverity.CRITICAL,
            source=AlertSource.HEALTH_POLL,
            category="interface_down",
            message="Interface xe-0/0/1 down on nmc-core1",
            resolved=False,
        )
    )
    db.add(
        Alert(
            device_id=d2.id,
            severity=AlertSeverity.CRITICAL,
            source=AlertSource.HEALTH_POLL,
            category="bgp_down",
            message="Secret tenant B BGP peer down",
            resolved=False,
        )
    )
    db.add(
        DiscoveredNeighbor(
            device_id=d1.id,
            protocol="LLDP",
            local_port="xe-0/0/1",
            neighbor_name="mech-distribution",
            neighbor_port="xe-0/0/2",
        )
    )
    raw_cfg = (
        "system {\n"
        '  root-authentication { encrypted-password "$6$supersecret"; }\n'
        "}\n"
        "snmp {\n"
        '  community "my-secret-comm" authorization read-only;\n'
        "}\n"
        "interfaces {\n"
        "  xe-0/0/1 { description uplink-to-mech; }\n"
        "}\n"
    )
    db.add(
        ConfigSnapshot(
            device_id=d1.id,
            running_config_encrypted=encrypt_config(raw_cfg),
            checksum=compute_checksum(raw_cfg),
            version=1,
            seq=1,
        )
    )
    db.commit()

    def _override_db():
        s = Session()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = _override_db
    try:
        yield TestClient(app), t1, t2
    finally:
        app.dependency_overrides.clear()
        db.close()


def test_secret_redaction_strips_credentials():
    sample = (
        'encrypted-password "$6$abc"\n'
        "snmp-server community TopSecret123 RO\n"
        'community "SuperSecret" authorization read-only\n'
        "username admin secret 5 $1$xyz\n"
        "pre-shared-key ascii-text MyPsk999\n"
    )
    redacted = rag_chat_service.redact_secrets(sample)
    assert "TopSecret123" not in redacted
    assert "SuperSecret" not in redacted
    assert "$6$abc" not in redacted
    assert "$1$xyz" not in redacted
    assert "MyPsk999" not in redacted
    assert "[REDACTED]" in redacted


def test_rag_chat_auth_tenant_isolation_and_retrieval_fallback(rag_env, monkeypatch):
    client, t1, _t2 = rag_env
    monkeypatch.setattr(settings, "RAG_LLM_PROVIDER", "none")

    assert client.get("/api/v1/rag/status").status_code == 401
    assert client.post("/api/v1/rag/chat", json={"question": "What devices are degraded?"}).status_code == 401

    user_t1 = User(
        id=uuid.uuid4(),
        email="noc@campus.test",
        full_name="NOC",
        hashed_password="x",
        role=UserRole.NOC_ENGINEER,
        is_active="true",
        tenant_id=t1.id,
    )
    app.dependency_overrides[get_current_user] = lambda: user_t1

    status_resp = client.get("/api/v1/rag/status")
    assert status_resp.status_code == 200
    assert status_resp.json()["llm_ready"] is False

    chat_resp = client.post(
        "/api/v1/rag/chat",
        json={"question": "What is happening with nmc-core1 and snmp config?"},
    )
    assert chat_resp.status_code == 200
    body = chat_resp.json()
    assert body["llm_used"] is False
    assert body["fleet_summary"]["devices_total"] == 1
    assert "nmc-core1" in body["answer"]
    assert "secret-other-core" not in body["answer"]
    titles = " ".join(s["title"] for s in body["sources"])
    summaries = " ".join(s["summary"] for s in body["sources"])
    assert "nmc-core1" in titles
    assert "secret-other-core" not in summaries
    assert "my-secret-comm" not in summaries
    assert "$6$supersecret" not in summaries


def test_rag_chat_ollama_synthesis_with_redacted_context(rag_env, monkeypatch):
    client, t1, _t2 = rag_env
    monkeypatch.setattr(settings, "RAG_LLM_PROVIDER", "ollama")
    monkeypatch.setattr(settings, "OLLAMA_BASE_URL", "http://ollama:11434")
    monkeypatch.setattr(settings, "OLLAMA_MODEL", "llama3.1")

    user_t1 = User(
        id=uuid.uuid4(),
        email="noc@campus.test",
        full_name="NOC",
        hashed_password="x",
        role=UserRole.NOC_ENGINEER,
        is_active="true",
        tenant_id=t1.id,
    )
    app.dependency_overrides[get_current_user] = lambda: user_t1

    mock_resp = MagicMock()
    mock_resp.raise_for_status.return_value = None
    mock_resp.json.return_value = {
        "message": {"content": "nmc-core1 is degraded due to interface xe-0/0/1 down [Device nmc-core1 (172.16.100.194)]."}
    }

    with patch("app.services.rag_chat_service.httpx.post", return_value=mock_resp) as mock_post:
        resp = client.post(
            "/api/v1/rag/chat",
            json={"question": "Why is nmc-core1 degraded?"},
        )

    assert resp.status_code == 200
    data = resp.json()
    assert data["llm_used"] is True
    assert data["provider"] == "ollama"
    assert "nmc-core1" in data["answer"]
    sent_payload = mock_post.call_args.kwargs["json"]
    joined = str(sent_payload)
    assert "my-secret-comm" not in joined
    assert "$6$supersecret" not in joined
