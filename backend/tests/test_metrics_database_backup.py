import gzip
import json
import tarfile
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core import vm_client
from app.core.database import Base
from app.services import backup_service


@pytest.fixture
def db_session():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()


def test_database_backup_can_bundle_retained_victoriametrics_data(
    db_session, monkeypatch, tmp_path
):
    monkeypatch.setattr(
        backup_service.settings,
        "DATABASE_URL",
        "postgresql+psycopg2://backup-user:backup-pass@postgres:5432/netguard",
    )
    monkeypatch.setattr(backup_service.settings, "BACKUP_STORAGE_DIR", str(tmp_path))
    monkeypatch.setattr(backup_service.settings, "BACKUP_PGDUMP_TIMEOUT_SECONDS", 10)
    monkeypatch.setattr(backup_service.settings, "BACKUP_RETENTION_COUNT", 14)
    monkeypatch.setattr(backup_service.settings, "VM_RETENTION_PERIOD", "30d")
    monkeypatch.setattr(
        backup_service.subprocess,
        "run",
        lambda *_args, **_kwargs: SimpleNamespace(stdout=b"CREATE TABLE devices (id integer);\n"),
    )
    export_calls = []

    def export_range(start, end, sink):
        export_calls.append((start, end))
        sink.write(b'{"metric":{"__name__":"netguard_device_cpu"},"values":[1],"timestamps":[1]}\n')
        return 1, 1, 80

    monkeypatch.setattr(vm_client, "export_range", export_range)
    monkeypatch.setattr(backup_service.audit_service, "record_event", lambda *_args, **_kwargs: None)

    job = backup_service.run_database_backup(
        db_session,
        triggered_by_email="admin@example.com",
        include_metrics=True,
    )

    assert job.status == "completed"
    assert job.includes_metrics is True
    assert job.file_path and job.file_path.endswith(".tar.gz")
    assert job.size_bytes > 0
    assert len(export_calls) == 1
    start, end = export_calls[0]
    assert (end - start).days == 30
    with tarfile.open(job.file_path, "r:gz") as archive:
        assert set(archive.getnames()) == {
            "postgres/database.sql.gz",
            "victoriametrics/metrics.jsonl.gz",
            "manifest.json",
        }
        database_payload = gzip.decompress(archive.extractfile("postgres/database.sql.gz").read())
        metrics_payload = gzip.decompress(
            archive.extractfile("victoriametrics/metrics.jsonl.gz").read()
        )
        manifest = json.load(archive.extractfile("manifest.json"))

    assert b"CREATE TABLE devices" in database_payload
    assert b"netguard_device_cpu" in metrics_payload
    assert manifest["victoriametrics"]["samples"] == 1
    assert manifest["victoriametrics"]["window_start"] == start.isoformat()
    assert manifest["victoriametrics"]["window_end"] == end.isoformat()


def test_metrics_export_failure_does_not_leave_a_partial_backup(
    db_session, monkeypatch, tmp_path
):
    monkeypatch.setattr(
        backup_service.settings,
        "DATABASE_URL",
        "postgresql+psycopg2://backup-user:backup-pass@postgres:5432/netguard",
    )
    monkeypatch.setattr(backup_service.settings, "BACKUP_STORAGE_DIR", str(tmp_path))
    monkeypatch.setattr(backup_service.settings, "BACKUP_PGDUMP_TIMEOUT_SECONDS", 10)
    monkeypatch.setattr(
        backup_service.subprocess,
        "run",
        lambda *_args, **_kwargs: SimpleNamespace(stdout=b"SQL dump"),
    )
    monkeypatch.setattr(
        vm_client,
        "export_range",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(vm_client.VMExportError("metrics unavailable")),
    )
    monkeypatch.setattr(backup_service.audit_service, "record_event", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(backup_service.notification_service, "notify", lambda **_kwargs: None)

    job = backup_service.run_database_backup(
        db_session,
        triggered_by_email="admin@example.com",
        include_metrics=True,
    )

    assert job.status == "failed"
    assert job.includes_metrics is True
    assert job.file_path is None
    assert job.error_message == "metrics unavailable"
    assert list(tmp_path.iterdir()) == []
