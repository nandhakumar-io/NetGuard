from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api import audit as audit_api
from app.api import device_groups as groups_api
from app.core.database import Base
from app.models.audit_log import AuditLog
from app.models.device import Device, DeviceStatus, DeviceVendor
from app.models.device_group import DeviceGroup
from app.models.tenant import Tenant


@pytest.fixture()
def db():
    engine = create_engine(
        "sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(bind=engine)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()


def test_group_list_includes_direct_device_status_counts(db):
    group = DeviceGroup(id=uuid.uuid4(), name="Core", group_type="static")
    db.add(group)
    db.flush()
    db.add_all(
        [
            Device(
                hostname=f"core-{index}",
                ip_address=f"10.0.0.{index}",
                vendor=DeviceVendor.CISCO,
                status=status,
                group_id=group.id,
            )
            for index, status in enumerate(
                [
                    DeviceStatus.ONLINE,
                    DeviceStatus.ONLINE,
                    DeviceStatus.OFFLINE,
                    DeviceStatus.DEGRADED,
                    DeviceStatus.UNKNOWN,
                ],
                start=1,
            )
        ]
    )
    db.commit()

    result = groups_api.list_groups(db=db, _=None)

    assert result[0].device_count == 5
    assert result[0].online_count == 2
    assert result[0].offline_count == 1
    assert result[0].degraded_count == 1
    assert result[0].unknown_count == 1


def test_audit_search_filters_pages_and_keeps_tenant_scope(db):
    tenant = Tenant(id=uuid.uuid4(), name="Tenant A", slug="tenant-a")
    other_tenant = Tenant(id=uuid.uuid4(), name="Tenant B", slug="tenant-b")
    db.add_all([tenant, other_tenant])
    db.flush()
    now = datetime.now(timezone.utc)
    db.add_all(
        [
            AuditLog(
                actor="alice@example.test",
                action="Device updated",
                device_hostname="core-1",
                result="Success",
                detail="Changed interface setting",
                tenant_id=tenant.id,
                created_at=now - timedelta(minutes=2),
            ),
            AuditLog(
                actor="alice@example.test",
                action="Device updated",
                device_hostname="core-2",
                result="Failed",
                detail="Credential rejected",
                tenant_id=tenant.id,
                created_at=now - timedelta(minutes=1),
            ),
            AuditLog(
                actor="alice@example.test",
                action="Device updated",
                device_hostname="core-3",
                result="Success",
                detail="Other tenant event",
                tenant_id=other_tenant.id,
                created_at=now,
            ),
        ]
    )
    db.commit()

    result = audit_api.search_audit_logs(
        search="device updated",
        actor=None,
        action=None,
        result=None,
        device=None,
        start_at=None,
        end_at=None,
        limit=1,
        offset=0,
        tenant_id=None,
        db=db,
        _=None,
        scope=tenant.id,
    )

    assert result["total"] == 2
    assert len(result["items"]) == 1
    assert result["items"][0]["device"] == "core-2"
    assert result["items"][0]["detail"] == "Credential rejected"

    next_page = audit_api.search_audit_logs(
        search="device updated",
        actor=None,
        action=None,
        result=None,
        device=None,
        start_at=None,
        end_at=None,
        limit=1,
        offset=1,
        tenant_id=None,
        db=db,
        _=None,
        scope=tenant.id,
    )
    assert next_page["total"] == 2
    assert next_page["items"][0]["device"] == "core-1"


def test_audit_search_rejects_reversed_time_range(db):
    with pytest.raises(HTTPException) as exc:
        audit_api.search_audit_logs(
            search=None,
            actor=None,
            action=None,
            result=None,
            device=None,
            start_at=datetime(2025, 1, 2, tzinfo=timezone.utc),
            end_at=datetime(2025, 1, 1, tzinfo=timezone.utc),
            limit=50,
            offset=0,
            tenant_id=None,
            db=db,
            _=None,
            scope=None,
        )
    assert exc.value.status_code == 422
