import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.database import Base
from app.models.device import Device, DeviceStatus, DeviceVendor
from app.models.maintenance_window import MaintenanceScope, MaintenanceWindow
from app.models.tenant import Tenant
from app.services import backup_service, maintenance_schedule_service, topology_service


@pytest.fixture
def db_session():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    session = sessionmaker(bind=engine)()
    session.add(Tenant(name="Test", slug=f"test-{uuid.uuid4().hex}"))
    session.commit()
    yield session
    session.close()


def _device(hostname: str, *, status: DeviceStatus = DeviceStatus.UNKNOWN, site: str | None = None) -> Device:
    return Device(
        id=uuid.uuid4(),
        hostname=hostname,
        ip_address="192.0.2.10",
        vendor=DeviceVendor.CISCO,
        status=status,
        site=site,
    )


def test_scheduled_fleet_backup_skips_offline_devices_and_alerts(db_session, monkeypatch):
    offline = _device("offline-switch", status=DeviceStatus.OFFLINE)
    online = _device("online-switch", status=DeviceStatus.ONLINE)
    db_session.add_all([offline, online])
    db_session.commit()
    backed_up = []
    alerts = []

    def fake_backup(_db, device, *_args, **_kwargs):
        backed_up.append(device.hostname)
        return object()

    monkeypatch.setattr(backup_service, "run_device_config_backup", fake_backup)
    monkeypatch.setattr(backup_service.audit_service, "record_event", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        "app.services.alert_service.raise_alert",
        lambda _db, **kwargs: alerts.append(kwargs),
    )
    monkeypatch.setattr("app.services.alert_service.auto_resolve", lambda *_args, **_kwargs: None)

    result = backup_service.run_fleet_config_backup(db_session, "scheduler", skip_unreachable=True)

    assert backed_up == ["online-switch"]
    assert result["succeeded"] == ["online-switch"]
    assert result["failed"] == {}
    assert "offline-switch" in result["skipped"]
    assert len(alerts) == 1
    assert alerts[0]["device_id"] == offline.id
    assert alerts[0]["category"] == "Scheduled Configuration Backup Skipped"


def test_scheduled_drift_task_skips_offline_device_and_alerts(db_session, monkeypatch):
    import app.tasks as tasks

    offline = _device("offline-router", status=DeviceStatus.OFFLINE)
    db_session.add(offline)
    db_session.commit()
    alerts = []
    monkeypatch.setattr(tasks, "SessionLocal", lambda: db_session)
    monkeypatch.setattr(tasks.audit_service, "record_event", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        "app.services.alert_service.raise_alert",
        lambda _db, **kwargs: alerts.append(kwargs),
    )

    result = tasks.drift_detection_task.run(str(offline.id))

    assert result == "device_unreachable"
    assert len(alerts) == 1
    assert alerts[0]["device_id"] == offline.id
    assert alerts[0]["category"] == "Scheduled Drift Scan Skipped"


def test_topology_marks_active_maintenance_scopes_and_decodes_tags(db_session):
    direct = _device("direct-window")
    site = _device("site-window", site="west")
    outside = _device("outside-window", site="east")
    db_session.add_all([direct, site, outside])
    db_session.flush()
    now = datetime.now(timezone.utc)
    db_session.add_all(
        [
            MaintenanceWindow(
                name="Device maintenance",
                scope=MaintenanceScope.DEVICE,
                device_id=direct.id,
                starts_at=now - timedelta(minutes=5),
                ends_at=now + timedelta(minutes=5),
                created_by="test",
            ),
            MaintenanceWindow(
                name="Site maintenance",
                scope=MaintenanceScope.SITE,
                site="west",
                starts_at=now - timedelta(minutes=5),
                ends_at=now + timedelta(minutes=5),
                created_by="test",
            ),
        ]
    )
    db_session.commit()

    marked = topology_service._active_maintenance_device_ids(db_session, [direct, site, outside])

    assert marked == {str(direct.id), str(site.id)}
    assert topology_service._device_tags('["core", "west"]') == ["core", "west"]
    assert topology_service._device_tags("invalid") == []


def test_backup_schedule_claims_due_run_once_and_advances(tmp_path, monkeypatch):
    monkeypatch.setattr(maintenance_schedule_service, "_SCHEDULE_PATH", tmp_path / "schedules.json")
    data = maintenance_schedule_service._defaults()
    data["backups"].update(
        frequency="daily",
        hour_utc=3,
        _next_run_at="2026-01-01T03:00:00+00:00",
    )
    maintenance_schedule_service._save_all(data)
    now = datetime(2026, 1, 1, 3, 1, tzinfo=timezone.utc)

    claimed = maintenance_schedule_service.claim_due_schedule("backups", now=now)

    assert claimed is not None
    assert claimed["last_run_at"] == now.isoformat()
    assert "_next_run_at" not in claimed
    assert maintenance_schedule_service.claim_due_schedule(
        "backups", now=now + timedelta(minutes=1)
    ) is None


def test_scheduled_backup_sweep_dispatches_saved_database_options(monkeypatch):
    import app.tasks as tasks

    dispatched = []
    monkeypatch.setattr(
        maintenance_schedule_service,
        "claim_due_schedule",
        lambda _section: {"include_database": True, "include_metrics": True, "retention_days": 14},
    )
    monkeypatch.setattr(
        tasks.run_scheduled_config_backup_task,
        "delay",
        lambda **kwargs: dispatched.append(kwargs),
    )

    assert tasks.run_scheduled_backup_sweep_task.run() == "queued"
    assert dispatched == [{"include_database": True, "include_metrics": True, "retention_days": 14}]


def test_scheduled_config_backup_skips_offline_and_honors_database_option(db_session, monkeypatch):
    import app.tasks as tasks

    calls = {}
    monkeypatch.setattr(tasks, "SessionLocal", lambda: db_session)
    monkeypatch.setattr(
        backup_service,
        "run_fleet_config_backup",
        lambda _db, actor, **kwargs: calls.update(actor=actor, **kwargs) or {"skipped": {}},
    )
    monkeypatch.setattr(
        backup_service,
        "run_database_backup",
        lambda _db, **kwargs: calls.update(database=kwargs) or type("Job", (), {"status": "completed"})(),
    )

    result = tasks.run_scheduled_config_backup_task.run(
        include_database=True, include_metrics=True, retention_days=14
    )

    assert calls["skip_unreachable"] is True
    assert calls["database"] == {
        "triggered_by_email": "system:scheduled-backup",
        "retention_days": 14,
        "include_metrics": True,
    }
    assert result["database_backup_status"] == "completed"
