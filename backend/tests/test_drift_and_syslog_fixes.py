"""Regression tests for clean-scan drift filtering and remote syslog destination CRUD."""
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.api.syslog import create_syslog_destination, list_syslog_destinations, update_syslog_destination
from app.core.database import Base
from app.models.config_drift import ConfigDrift, DriftBaseline, DriftSeverity, DriftStatus
from app.models.device import Device, DeviceVendor
from app.models.user import User, UserRole
from app.schemas.syslog_destination import (
    SyslogDestinationCreate,
    SyslogDestinationRead,
    SyslogDestinationUpdate,
)
from app.services import drift_service


@pytest.fixture()
def db_session():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine)
    session = Session()
    yield session
    session.close()


def test_clean_zero_change_scans_do_not_inflate_drift_counts_or_trends(db_session):
    for i in range(3):
        dev = Device(
            hostname=f"clean-sw-{i}",
            ip_address=f"10.0.1.{i + 1}",
            vendor=DeviceVendor.JUNIPER,
        )
        db_session.add(dev)
        db_session.flush()
        # Simulate historical clean-scan rows saved with status=OPEN
        db_session.add(
            ConfigDrift(
                device_id=dev.id,
                baseline=DriftBaseline.PREVIOUS_BACKUP,
                diff_text="",
                added_lines=0,
                removed_lines=0,
                modified_lines=0,
                risk_score=0,
                compliance_score=100,
                severity=DriftSeverity.LOW,
                status=DriftStatus.OPEN,
            )
        )
    db_session.commit()

    summary = drift_service.fleet_summary(db_session)
    assert summary["total_open_drifts"] == 0
    assert summary["devices_drifted"] == 0
    assert summary["average_compliance_score"] == 100
    assert summary["rollback_recommended_count"] == 0

    assert drift_service.list_drifts(db_session) == []
    clean_history = drift_service.list_drifts(db_session, include_clean=True)
    assert len(clean_history) == 3
    assert all(drift.added_lines == 0 and drift.removed_lines == 0 for drift in clean_history)
    assert sum(p["total"] for p in drift_service.drift_trend(db_session)) == 0
    assert drift_service.flapping_devices(db_session, min_events=1) == []


def test_syslog_destination_crud_and_schema_serialization(db_session):
    admin = User(email="noc@netguard.ai", full_name="NOC Admin", hashed_password="x", role=UserRole.NETWORK_ADMIN)
    db_session.add(admin)
    db_session.commit()
    db_session.refresh(admin)

    created = create_syslog_destination(
        SyslogDestinationCreate(
            name="Splunk Prod",
            host="10.10.10.50",
            port=514,
            protocol="udp",
            facility=16,
            min_severity="warning",
            use_rfc5424=True,
            enabled=True,
        ),
        db=db_session,
        user=admin,
    )
    read_model = SyslogDestinationRead.model_validate(created)
    assert read_model.id == created.id
    assert read_model.protocol == "udp"
    assert read_model.host == "10.10.10.50"

    listed = list_syslog_destinations(db=db_session, _=admin)
    assert len(listed) == 1

    updated = update_syslog_destination(
        created.id,
        SyslogDestinationUpdate(protocol="tcp", enabled=False),
        db=db_session,
        _=admin,
    )
    updated_read = SyslogDestinationRead.model_validate(updated)
    assert updated_read.protocol == "tcp"
    assert updated_read.enabled is False
