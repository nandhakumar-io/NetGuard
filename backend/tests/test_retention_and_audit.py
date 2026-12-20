"""Regression tests for unified 30-day log retention and SNMP poll audit suppression."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import tasks
from app.core.config import settings
from app.core.database import Base
from app.device_gateway import main as gw_main
from app.models.device import Device, DeviceStatus, DeviceVendor
from app.models.device_status_history import DeviceStatusHistory
from app.models.flow_record import FlowProtocolVersion, FlowRecord
from app.models.interface_status import InterfaceOperStatus, InterfaceStatus
from app.models.protocol_operation import ProtocolName, ProtocolOperation
from app.models.syslog_message import SyslogMessage, SyslogSeverity
from app.schemas.device_job import DeviceJobRequest, DeviceJobResult, DeviceOperation


@pytest.fixture()
def db_session_factory():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    yield sessionmaker(bind=engine)


def test_default_retention_policy_is_30_days():
    assert settings.SYSLOG_RETENTION_DAYS == 30
    assert settings.FLOW_RETENTION_DAYS == 30
    assert settings.TELEMETRY_RETENTION_DAYS == 30
    assert settings.PROTOCOL_OP_RETENTION_DAYS == 30
    assert settings.AUDIT_LOG_RETENTION_DAYS == 30
    assert settings.DEVICE_GATEWAY_AUDIT_POLL_SUCCESS is False


def test_retention_cleanup_prunes_all_30d_tables_and_keeps_recent(db_session_factory, monkeypatch):
    monkeypatch.setattr(settings, "TELEMETRY_RETENTION_DAYS", 30)
    monkeypatch.setattr(settings, "SYSLOG_RETENTION_DAYS", 30)
    monkeypatch.setattr(settings, "PROTOCOL_OP_RETENTION_DAYS", 30)
    monkeypatch.setattr(settings, "FLOW_RETENTION_DAYS", 30)

    seed = db_session_factory()
    dev = Device(
        hostname="sw-retention-1",
        ip_address="10.0.0.10",
        vendor=DeviceVendor.JUNIPER,
    )
    seed.add(dev)
    seed.flush()

    now = datetime.now(timezone.utc)
    expired = now - timedelta(days=31)
    recent = now - timedelta(days=5)

    seed.add_all(
        [
            InterfaceStatus(
                device_id=dev.id,
                if_index="1",
                if_descr="xe-0/0/1",
                status=InterfaceOperStatus.UP,
                changed_at=expired,
            ),
            InterfaceStatus(
                device_id=dev.id,
                if_index="1",
                if_descr="xe-0/0/1",
                status=InterfaceOperStatus.DOWN,
                changed_at=recent,
            ),
            DeviceStatusHistory(
                device_id=dev.id,
                status=DeviceStatus.OFFLINE,
                changed_at=expired,
            ),
            DeviceStatusHistory(
                device_id=dev.id,
                status=DeviceStatus.ONLINE,
                changed_at=recent,
            ),
            SyslogMessage(
                device_id=dev.id,
                source_ip="10.0.0.10",
                severity=SyslogSeverity.WARNING,
                message="old syslog",
                raw="old syslog",
                received_at=expired,
            ),
            SyslogMessage(
                device_id=dev.id,
                source_ip="10.0.0.10",
                severity=SyslogSeverity.WARNING,
                message="recent syslog",
                raw="recent syslog",
                received_at=recent,
            ),
            ProtocolOperation(
                device_id=dev.id,
                protocol=ProtocolName.NETCONF,
                operation="get-config",
                operator="system",
                success=True,
                created_at=expired,
            ),
            ProtocolOperation(
                device_id=dev.id,
                protocol=ProtocolName.NETCONF,
                operation="get-config",
                operator="system",
                success=True,
                created_at=recent,
            ),
            FlowRecord(
                device_id=dev.id,
                exporter_ip="10.0.0.10",
                flow_version=FlowProtocolVersion.NETFLOW_V5,
                sampling_rate=1,
                src_ip="10.1.0.1",
                dst_ip="10.2.0.1",
                ip_protocol=6,
                bytes=100,
                packets=1,
                received_at=expired,
            ),
            FlowRecord(
                device_id=dev.id,
                exporter_ip="10.0.0.10",
                flow_version=FlowProtocolVersion.NETFLOW_V5,
                sampling_rate=1,
                src_ip="10.1.0.2",
                dst_ip="10.2.0.2",
                ip_protocol=6,
                bytes=200,
                packets=2,
                received_at=recent,
            ),
        ]
    )
    seed.commit()
    seed.close()

    with (
        patch.object(tasks, "SessionLocal", db_session_factory),
        patch("app.services.capture_service.prune_expired_captures", return_value=2),
    ):
        result = tasks.run_telemetry_retention_cleanup_task.run()

    assert result == {
        "interface_status_deleted": 1,
        "device_status_deleted": 1,
        "syslog_deleted": 1,
        "protocol_operations_deleted": 1,
        "flows_deleted": 1,
        "captures_deleted": 2,
    }

    check = db_session_factory()
    try:
        assert check.query(InterfaceStatus).count() == 1
        assert check.query(DeviceStatusHistory).count() == 1
        assert check.query(SyslogMessage).count() == 1
        assert check.query(ProtocolOperation).count() == 1
        assert check.query(FlowRecord).count() == 1
    finally:
        check.close()


def _make_job(operation: DeviceOperation) -> DeviceJobRequest:
    now = datetime.now(timezone.utc)
    return DeviceJobRequest(
        job_id="job-1",
        tenant_id="tenant-1",
        device_id="dev-1",
        operation=operation,
        requested_by="user-1",
        issued_at=now.isoformat(),
        expires_at=(now + timedelta(minutes=2)).isoformat(),
        signature="sig",
    )


@pytest.mark.parametrize(
    ("operation", "success", "audit_poll_flag", "expect_audit"),
    [
        (DeviceOperation.SNMP_POLL, True, False, False),
        (DeviceOperation.SNMP_POLL, True, True, True),
        (DeviceOperation.SNMP_POLL, False, False, True),
        (DeviceOperation.GET_FACTS, True, False, True),
    ],
)
def test_device_gateway_audit_policy_for_snmp_polls(
    monkeypatch, operation: DeviceOperation, success: bool, audit_poll_flag: bool, expect_audit: bool
):
    monkeypatch.setattr(gw_main.settings, "DEVICE_GATEWAY_AUDIT_POLL_SUCCESS", audit_poll_flag)
    monkeypatch.setattr(gw_main.settings, "DEVICE_JOB_SIGNING_KEY", "test-key")

    job = _make_job(operation)
    msg = SimpleNamespace(data=job.model_dump_json().encode("utf-8"))
    nc = SimpleNamespace(publish=AsyncMock())
    device = SimpleNamespace(hostname="sw-core-1")
    job_result = DeviceJobResult(
        job_id=job.job_id,
        success=success,
        error=None if success else "timeout",
        executed_at=datetime.now(timezone.utc).isoformat(),
    )
    mock_db = MagicMock()
    mock_audit = MagicMock()

    async def _run():
        with (
            patch.object(gw_main, "SessionLocal", return_value=mock_db),
            patch.object(gw_main.validator, "validate", return_value=device),
            patch.object(gw_main.executor, "execute", return_value=job_result),
            patch.object(gw_main.audit_service, "record_event", mock_audit),
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            await gw_main._handle_message(
                msg,
                asyncio.Semaphore(1),
                asyncio.Semaphore(1),
                pool,
                nc,
            )

    asyncio.run(_run())

    assert mock_audit.called is expect_audit
    nc.publish.assert_awaited_once()
    mock_db.close.assert_called_once()
