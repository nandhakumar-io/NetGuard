"""Tests for retention & archival: compression helpers, schedule maths,
device-metrics export runs, terminal-recording compress/bundle/purge, the
VictoriaMetrics export call, and the /retention API."""
from __future__ import annotations

import datetime as dt
import gzip
import io
import json
import tarfile
import uuid
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core import vm_client
from app.core.config import settings
from app.core.database import Base
from app.models.archive_job import ArchiveJob
from app.models.audit_log import AuditLog
from app.models.backup_destination import BackupDestination
from app.models.device import Device, DeviceVendor
from app.models.terminal_session_recording import TerminalSessionRecording
from app.services import (
    backup_destination_service,
    retention_archive_service as svc,
    session_recording_service,
)

UTC = dt.timezone.utc


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------
@pytest.fixture()
def db():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(bind=engine)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()


@pytest.fixture(autouse=True)
def _dirs_and_notifier(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "ARCHIVE_STORAGE_DIR", str(tmp_path / "archives"))
    monkeypatch.setattr(settings, "TERMINAL_RECORDING_DIR", str(tmp_path / "recordings"))
    monkeypatch.setattr(settings, "VM_RETENTION_PERIOD", "30d")
    notify = MagicMock()
    monkeypatch.setattr(svc.notification_service, "notify", notify)
    return notify


@pytest.fixture()
def notify(_dirs_and_notifier):
    return _dirs_and_notifier


def _destination(db, name="Prod S3", enabled=True) -> BackupDestination:
    dest = BackupDestination(id=uuid.uuid4(), name=name, type="s3", enabled=enabled, config_encrypted="x")
    db.add(dest)
    db.commit()
    return dest


@pytest.fixture()
def uploads(monkeypatch):
    """Records every off-site upload; behaviour is switchable per test."""
    state = SimpleNamespace(calls=[], fail=False)

    def fake_upload(type_, config, local_path, remote_filename):
        if state.fail:
            raise backup_destination_service.DestinationError("bucket unreachable")
        state.calls.append((type_, Path(local_path).exists(), remote_filename))

    monkeypatch.setattr(backup_destination_service, "upload_to_destination", fake_upload)
    monkeypatch.setattr(backup_destination_service, "decrypt_config", lambda _c: {})
    return state


def _device(db) -> Device:
    dev = Device(hostname="sw-1", ip_address="10.0.0.1", vendor=DeviceVendor.JUNIPER)
    db.add(dev)
    db.commit()
    return dev


def _recording(db, device, *, days_old, ended=True, text='{"t":0.1,"dir":"out","data":"hi"}\n', name=None):
    started = svc._now() - dt.timedelta(days=days_old)
    rec_id = uuid.uuid4()
    path = Path(settings.TERMINAL_RECORDING_DIR) / (name or f"{rec_id}.jsonl")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    row = TerminalSessionRecording(
        id=rec_id, device_id=device.id, device_hostname=device.hostname, actor_email="op@example.com",
        protocol="ssh", file_path=str(path), byte_count=len(text), started_at=started,
        ended_at=started + dt.timedelta(minutes=5) if ended else None,
    )
    db.add(row)
    db.commit()
    return row


# ---------------------------------------------------------------------------
# Compression helpers
# ---------------------------------------------------------------------------
def test_compressed_writer_gzip_roundtrip(tmp_path):
    dest = tmp_path / "a.jsonl.gz"
    with svc.compressed_writer(dest, "gzip", "a.jsonl") as fh:
        fh.write(b"hello\n" * 1000)
    assert gzip.decompress(dest.read_bytes()) == b"hello\n" * 1000
    assert dest.stat().st_size < 6000
    assert not list(tmp_path.glob("*.part"))


def test_compressed_writer_zip_roundtrip(tmp_path):
    dest = tmp_path / "a.zip"
    with svc.compressed_writer(dest, "zip", "a.jsonl") as fh:
        fh.write(b"hello\n" * 1000)
    with zipfile.ZipFile(dest) as zf:
        assert zf.namelist() == ["a.jsonl"]
        assert zf.read("a.jsonl") == b"hello\n" * 1000


def test_compressed_writer_failure_leaves_nothing(tmp_path):
    dest = tmp_path / "a.jsonl.gz"
    with pytest.raises(RuntimeError):
        with svc.compressed_writer(dest, "gzip", "a.jsonl") as fh:
            fh.write(b"partial")
            raise RuntimeError("boom")
    assert not dest.exists()
    assert not list(tmp_path.glob("*.part"))


def test_compressed_writer_rejects_unknown_format(tmp_path):
    with pytest.raises(ValueError):
        with svc.compressed_writer(tmp_path / "x", "rar", "x"):
            pass


@pytest.mark.parametrize("fmt", ["gzip", "zip"])
def test_build_bundle_contains_members_and_manifest(tmp_path, fmt):
    f1 = tmp_path / "one.jsonl"
    f1.write_text("1\n")
    dest = tmp_path / ("b.tar.gz" if fmt == "gzip" else "b.zip")
    payload = svc.build_bundle(dest, fmt, [("recordings/one.jsonl", f1)], {"manifest.json": b'{"ok": true}'})
    assert payload == 2
    if fmt == "gzip":
        with tarfile.open(dest, "r:gz") as tar:
            assert sorted(tar.getnames()) == ["manifest.json", "recordings/one.jsonl"]
            assert tar.extractfile("manifest.json").read() == b'{"ok": true}'
    else:
        with zipfile.ZipFile(dest) as zf:
            assert sorted(zf.namelist()) == ["manifest.json", "recordings/one.jsonl"]
    assert not list(tmp_path.glob("*.part"))


# ---------------------------------------------------------------------------
# Policy + schedule
# ---------------------------------------------------------------------------
def test_defaults_are_opt_in_and_non_destructive(db):
    for kind in svc.KINDS:
        p = svc.get_policy(db, kind)
        assert p.enabled is False
        assert p.purge_enabled is False
        assert p.archive_enabled is False
        assert p.require_archive_before_purge is True
    assert svc.get_policy(db, svc.KIND_TERMINAL_RECORDINGS).retention_days == settings.TERMINAL_RECORDING_RETENTION_DAYS
    assert svc.get_policy(db, svc.KIND_DEVICE_METRICS) is svc.get_policy(db, svc.KIND_DEVICE_METRICS)


def test_update_policy_validates(db):
    svc.update_policy(db, "device_metrics", {"retention_days": 14, "compression": "zip", "enabled": True}, "a@x")
    p = svc.get_policy(db, "device_metrics")
    assert (p.retention_days, p.compression, p.enabled, p.updated_by) == (14, "zip", True, "a@x")

    for bad in ({"compression": "rar"}, {"retention_days": 0}, {"hour_utc": 24}, {"frequency": "hourly"}, {"enabled": "yes"}):
        with pytest.raises(ValueError):
            svc.update_policy(db, "device_metrics", bad, "a@x")
    with pytest.raises(ValueError):
        svc.update_policy(db, "nope", {}, "a@x")


def test_update_policy_cannot_forge_run_state(db):
    svc.update_policy(db, "device_metrics", {"last_exported_until": "2020-01-01", "last_run_status": "completed"}, "a@x")
    p = svc.get_policy(db, "device_metrics")
    assert p.last_exported_until is None and p.last_run_status is None


def test_destination_ids_normalised(db):
    d = _destination(db)
    svc.update_policy(db, "device_metrics", {"destination_ids": [str(d.id), str(d.id)]}, "a@x")
    assert svc.policy_destination_ids(svc.get_policy(db, "device_metrics")) == [str(d.id)]
    svc.update_policy(db, "device_metrics", {"destination_ids": []}, "a@x")
    assert svc.policy_destination_ids(svc.get_policy(db, "device_metrics")) is None
    with pytest.raises(ValueError):
        svc.update_policy(db, "device_metrics", {"destination_ids": ["not-a-uuid"]}, "a@x")


def _policy(**kw):
    base = dict(
        enabled=True, frequency="daily", hour_utc=2, interval_hours=24, day_of_week=0, last_run_at=None,
        kind="device_metrics",
    )
    base.update(kw)
    return SimpleNamespace(**base)


def test_is_due_disabled_and_first_run():
    now = dt.datetime(2026, 12, 21, 10, 0, tzinfo=UTC)  # a Monday
    assert svc.is_due(_policy(enabled=False), now) is False
    assert svc.is_due(_policy(), now) is True  # never run -> due


def test_is_due_daily():
    now = dt.datetime(2026, 12, 21, 10, 0, tzinfo=UTC)
    assert svc.is_due(_policy(last_run_at=dt.datetime(2026, 12, 21, 2, 5, tzinfo=UTC)), now) is False  # ran after today's slot
    assert svc.is_due(_policy(last_run_at=dt.datetime(2026, 12, 20, 2, 5, tzinfo=UTC)), now) is True   # missed today's slot
    early = dt.datetime(2026, 12, 21, 1, 0, tzinfo=UTC)  # today's slot hasn't happened yet
    assert svc.is_due(_policy(last_run_at=dt.datetime(2026, 12, 20, 2, 5, tzinfo=UTC)), early) is False


def test_is_due_weekly_and_interval():
    monday_10 = dt.datetime(2026, 12, 21, 10, 0, tzinfo=UTC)
    assert svc.is_due(_policy(frequency="weekly", day_of_week=0, last_run_at=dt.datetime(2026, 12, 14, 2, 5, tzinfo=UTC)), monday_10) is True
    assert svc.is_due(_policy(frequency="weekly", day_of_week=0, last_run_at=dt.datetime(2026, 12, 21, 2, 5, tzinfo=UTC)), monday_10) is False
    # Tuesday-scheduled policy on a Monday: last Tuesday's slot already served
    assert svc.is_due(_policy(frequency="weekly", day_of_week=1, last_run_at=dt.datetime(2026, 12, 15, 2, 5, tzinfo=UTC)), monday_10) is False
    iv = _policy(frequency="interval", interval_hours=6, last_run_at=monday_10 - dt.timedelta(hours=5))
    assert svc.is_due(iv, monday_10) is False
    assert svc.is_due(_policy(frequency="interval", interval_hours=6, last_run_at=monday_10 - dt.timedelta(hours=6)), monday_10) is True


def test_next_run_at():
    now = dt.datetime(2026, 12, 21, 10, 0, tzinfo=UTC)
    assert svc.next_run_at(_policy(enabled=False), now) is None
    done_today = _policy(last_run_at=dt.datetime(2026, 12, 21, 2, 5, tzinfo=UTC))
    assert svc.next_run_at(done_today, now) == dt.datetime(2026, 12, 22, 2, 0, tzinfo=UTC)
    weekly = _policy(frequency="weekly", day_of_week=0, last_run_at=dt.datetime(2026, 12, 21, 2, 5, tzinfo=UTC))
    assert svc.next_run_at(weekly, now) == dt.datetime(2026, 12, 28, 2, 0, tzinfo=UTC)
    iv = _policy(frequency="interval", interval_hours=6, last_run_at=now - dt.timedelta(hours=2))
    assert svc.next_run_at(iv, now) == now + dt.timedelta(hours=4)


def test_naive_datetimes_from_sqlite_are_handled():
    now = dt.datetime(2026, 12, 21, 10, 0, tzinfo=UTC)
    assert svc.is_due(_policy(last_run_at=dt.datetime(2026, 12, 21, 2, 5)), now) is False  # naive == UTC


# ---------------------------------------------------------------------------
# VictoriaMetrics export call
# ---------------------------------------------------------------------------
def _mock_vm(monkeypatch, handler):
    monkeypatch.setattr(
        vm_client, "_get_client", lambda: httpx.Client(base_url="http://vm", transport=httpx.MockTransport(handler))
    )


def test_export_range_slices_and_counts(monkeypatch):
    calls = []
    line = b'{"metric":{"__name__":"netguard_device_cpu_utilization_pct"},"values":[1,2,3],"timestamps":[1,2,3]}\n'

    def handler(request):
        calls.append(dict(request.url.params))
        return httpx.Response(200, content=line)

    _mock_vm(monkeypatch, handler)
    start = dt.datetime(2026, 12, 1, 0, 0, tzinfo=UTC)
    sink = io.BytesIO()
    series, samples, raw = vm_client.export_range(start, start + dt.timedelta(hours=12), sink, slice_hours=6)
    assert len(calls) == 2
    assert (series, samples, raw) == (2, 6, 2 * len(line))
    assert sink.getvalue() == line * 2
    assert calls[0]["match[]"] == vm_client.EXPORT_SELECTOR
    # slices abut without overlapping: slice 1 ends 1ms before slice 2 starts
    assert float(calls[1]["start"]) - float(calls[0]["end"]) == pytest.approx(0.001, abs=1e-6)


def test_export_range_http_error_raises(monkeypatch):
    _mock_vm(monkeypatch, lambda request: httpx.Response(500, content=b"boom"))
    with pytest.raises(vm_client.VMExportError, match="HTTP 500"):
        vm_client.export_range(dt.datetime(2026, 12, 1, tzinfo=UTC), dt.datetime(2026, 12, 2, tzinfo=UTC), io.BytesIO())


def test_export_range_connection_error_raises(monkeypatch):
    def handler(request):
        raise httpx.ConnectError("down")

    _mock_vm(monkeypatch, handler)
    with pytest.raises(vm_client.VMExportError):
        vm_client.export_range(dt.datetime(2026, 12, 1, tzinfo=UTC), dt.datetime(2026, 12, 2, tzinfo=UTC), io.BytesIO())


def test_export_range_malformed_line_raises(monkeypatch):
    _mock_vm(monkeypatch, lambda request: httpx.Response(200, content=b"not json\n"))
    with pytest.raises(vm_client.VMExportError, match="malformed"):
        vm_client.export_range(dt.datetime(2026, 12, 1, tzinfo=UTC), dt.datetime(2026, 12, 2, tzinfo=UTC), io.BytesIO())


def test_parse_retention_period_days():
    p = vm_client.parse_retention_period_days
    assert (p("30d"), p("2w"), p("1y"), p("48h"), p("1"), p(None), p("junk")) == (30, 14, 365, 2, 31, None, None)


# ---------------------------------------------------------------------------
# device_metrics runs
# ---------------------------------------------------------------------------
LINE = b'{"metric":{"__name__":"netguard_device_health_score"},"values":[90,91],"timestamps":[1,2]}\n'


@pytest.fixture()
def fake_export(monkeypatch):
    state = SimpleNamespace(windows=[], samples=2, error=None)

    def export_range(start, end, sink, **_kw):
        state.windows.append((start, end))
        if state.error:
            raise vm_client.VMExportError(state.error)
        if state.samples:
            sink.write(LINE)
        return 1, state.samples, len(LINE) if state.samples else 0

    monkeypatch.setattr(vm_client, "export_range", export_range)
    return state


def test_metrics_run_creates_compressed_local_archive(db, fake_export):
    svc.update_policy(db, "device_metrics", {"compression": "gzip"}, "a@x")
    job = svc.run_policy_now(db, "device_metrics", "op@example.com")

    assert job.status == "completed"
    assert job.item_count == 2 and job.raw_bytes == len(LINE)
    assert job.file_path.endswith(".jsonl.gz") and Path(job.file_path).exists()
    assert gzip.decompress(Path(job.file_path).read_bytes()) == LINE
    assert job.size_bytes == Path(job.file_path).stat().st_size
    policy = svc.get_policy(db, "device_metrics")
    assert svc._aware(policy.last_exported_until) == svc._aware(job.window_end)
    assert policy.last_run_status == "completed"
    assert db.query(AuditLog).filter(AuditLog.action == "Device Metrics Archive Run").count() == 1


def test_metrics_run_zip_format(db, fake_export):
    svc.update_policy(db, "device_metrics", {"compression": "zip"}, "a@x")
    job = svc.run_policy_now(db, "device_metrics", "system")
    assert job.file_path.endswith(".zip")
    with zipfile.ZipFile(job.file_path) as zf:
        assert zf.read(zf.namelist()[0]) == LINE


def test_metrics_first_window_starts_at_tsdb_floor_and_is_capped(db, fake_export, monkeypatch):
    monkeypatch.setattr(settings, "ARCHIVE_MAX_WINDOW_DAYS", 7)
    before = svc._now()
    svc.run_policy_now(db, "device_metrics", "system")
    start, end = fake_export.windows[0]
    assert dt.timedelta(days=29, hours=23) < before - start < dt.timedelta(days=30, minutes=5)  # ~ now - 30d
    assert end - start == dt.timedelta(days=7)


def test_metrics_second_run_continues_from_watermark(db, fake_export):
    first = svc.run_policy_now(db, "device_metrics", "system")
    svc.run_policy_now(db, "device_metrics", "system")
    assert svc._aware(fake_export.windows[1][0]) == svc._aware(first.window_end)


def test_metrics_empty_window_keeps_no_file_but_advances(db, fake_export):
    fake_export.samples = 0
    job = svc.run_policy_now(db, "device_metrics", "system")
    assert job.status == "completed" and job.item_count == 0 and job.file_path is None
    assert not list(Path(settings.ARCHIVE_STORAGE_DIR).glob("*"))
    assert svc.get_policy(db, "device_metrics").last_exported_until is not None


def test_metrics_vm_failure_fails_job_and_does_not_advance(db, fake_export, notify):
    fake_export.error = "VictoriaMetrics export failed: down"
    job = svc.run_policy_now(db, "device_metrics", "system")
    assert job.status == "failed" and "down" in job.error_message
    assert svc.get_policy(db, "device_metrics").last_exported_until is None
    assert not list(Path(settings.ARCHIVE_STORAGE_DIR).glob("*"))  # no truncated file left
    assert notify.called and notify.call_args.kwargs["severity"] == "critical"


def test_metrics_pushes_to_destinations_and_records_results(db, fake_export, uploads):
    d = _destination(db)
    svc.update_policy(db, "device_metrics", {"archive_enabled": True}, "a@x")
    job = svc.run_policy_now(db, "device_metrics", "system")
    assert uploads.calls == [("s3", True, Path(job.file_path).name)]
    results = json.loads(job.offsite_results)
    assert results[0]["status"] == "success" and results[0]["destination_id"] == str(d.id)
    db.refresh(d)
    assert d.last_run_status == "success"


def test_metrics_destination_subset_is_respected(db, fake_export, uploads):
    a, b = _destination(db, "A"), _destination(db, "B")
    svc.update_policy(db, "device_metrics", {"archive_enabled": True, "destination_ids": [str(b.id)]}, "a@x")
    job = svc.run_policy_now(db, "device_metrics", "system")
    assert [r["name"] for r in json.loads(job.offsite_results)] == ["B"]
    assert len(uploads.calls) == 1


def test_metrics_disabled_destination_not_used(db, fake_export, uploads):
    _destination(db, enabled=False)
    svc.update_policy(db, "device_metrics", {"archive_enabled": True}, "a@x")
    job = svc.run_policy_now(db, "device_metrics", "system")
    result = json.loads(job.offsite_results)[0]
    assert result["status"] == "failed" and "No enabled" in result["error"]
    assert job.status == "completed"  # local archive still fine


def test_metrics_upload_failure_keeps_local_job_completed_and_retries_next_run(db, fake_export, uploads, notify):
    _destination(db)
    svc.update_policy(db, "device_metrics", {"archive_enabled": True}, "a@x")
    uploads.fail = True
    first = svc.run_policy_now(db, "device_metrics", "system")
    assert first.status == "completed"
    assert json.loads(first.offsite_results)[0]["status"] == "failed"
    assert svc.get_policy(db, "device_metrics").last_exported_until is not None  # data is safe locally
    assert notify.called

    uploads.fail = False
    fake_export.samples = 0  # next window empty -- only the retry should upload
    svc.run_policy_now(db, "device_metrics", "system")
    db.refresh(first)
    assert json.loads(first.offsite_results)[0]["status"] == "success"
    assert uploads.calls and uploads.calls[0][2] == Path(first.file_path).name


def test_metrics_never_attempted_archives_are_not_pushed_retroactively(db, fake_export, uploads):
    first = svc.run_policy_now(db, "device_metrics", "system")  # archive_enabled off
    assert first.offsite_results is None
    _destination(db)
    svc.update_policy(db, "device_metrics", {"archive_enabled": True}, "a@x")
    fake_export.samples = 0
    svc.run_policy_now(db, "device_metrics", "system")
    assert uploads.calls == []


def _old_job(db, days_old, *, path: Path | None, offsite=None, status="completed"):
    started = svc._now() - dt.timedelta(days=days_old)
    if path is not None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")
    job = ArchiveJob(
        id=uuid.uuid4(), kind="device_metrics", status=status, started_at=started, completed_at=started,
        file_path=str(path) if path else None, offsite_results=json.dumps(offsite) if offsite else None,
    )
    db.add(job)
    db.commit()
    return job


def test_metrics_purge_off_by_default(db, fake_export, tmp_path):
    old = _old_job(db, 400, path=tmp_path / "old.gz")
    svc.run_policy_now(db, "device_metrics", "system")
    assert Path(old.file_path).exists() and db.get(ArchiveJob, old.id) is not None


def test_metrics_purge_deletes_old_local_archives_only(db, fake_export, tmp_path):
    svc.update_policy(db, "device_metrics", {"purge_enabled": True, "retention_days": 30}, "a@x")
    old = _old_job(db, 40, path=tmp_path / "old.gz")
    recent = _old_job(db, 5, path=tmp_path / "recent.gz")
    job = svc.run_policy_now(db, "device_metrics", "system")
    assert not Path(old.file_path).exists() and db.get(ArchiveJob, old.id) is None
    assert Path(recent.file_path).exists() and db.get(ArchiveJob, recent.id) is not None
    assert job.purged_count == 1
    assert Path(job.file_path).exists()  # this run's own archive is never purged by itself


def test_metrics_purge_keeps_archives_without_offsite_copy_when_guarded(db, fake_export, tmp_path, uploads):
    _destination(db)
    svc.update_policy(db, "device_metrics", {"purge_enabled": True, "retention_days": 30, "archive_enabled": True}, "a@x")
    unshipped = _old_job(db, 40, path=tmp_path / "a.gz", offsite=[{"status": "failed"}])
    shipped = _old_job(db, 40, path=tmp_path / "b.gz", offsite=[{"status": "success"}])
    svc.run_policy_now(db, "device_metrics", "system")
    assert Path(unshipped.file_path).exists()
    assert not Path(shipped.file_path).exists()

    svc.update_policy(db, "device_metrics", {"require_archive_before_purge": False}, "a@x")
    svc.run_policy_now(db, "device_metrics", "system")
    assert not Path(unshipped.file_path).exists()


def test_second_run_blocked_while_one_is_running(db, fake_export):
    svc.create_job(db, "device_metrics", "a")
    with pytest.raises(svc.JobAlreadyRunningError):
        svc.create_job(db, "device_metrics", "b")
    # ...but the other kind is independent
    svc.create_job(db, "terminal_recordings", "b")


def test_stuck_running_job_is_reconciled(db):
    job = svc.create_job(db, "device_metrics", "a")
    job.started_at = svc._now() - dt.timedelta(hours=5)
    db.commit()
    svc.reconcile_stuck_jobs(db)
    db.refresh(job)
    assert job.status == "failed" and "did not finish" in job.error_message
    svc.create_job(db, "device_metrics", "b")  # no longer blocked


def test_unexpected_error_resolves_job_to_failed(db, monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("kaboom")

    monkeypatch.setattr(svc, "_run_device_metrics", boom)
    job = svc.run_policy_now(db, "device_metrics", "system")
    assert job.status == "failed" and "kaboom" in job.error_message


# ---------------------------------------------------------------------------
# Sweep
# ---------------------------------------------------------------------------
def test_sweep_runs_only_enabled_due_policies(db, fake_export):
    assert svc.run_due_policies(db) == {}  # nothing enabled by default
    svc.update_policy(db, "device_metrics", {"enabled": True}, "a@x")
    assert svc.run_due_policies(db) == {"device_metrics": "completed"}
    assert svc.run_due_policies(db) == {}  # already ran this period


# ---------------------------------------------------------------------------
# terminal_recordings
# ---------------------------------------------------------------------------
def test_compress_recordings_gzip_in_place(db):
    dev = _device(db)
    old = _recording(db, dev, days_old=10, text='{"t":0.1,"dir":"out","data":"show version"}\n' * 200)
    fresh = _recording(db, dev, days_old=1)
    original = Path(old.file_path)
    raw_size = original.stat().st_size
    policy = svc.get_policy(db, "terminal_recordings")

    assert svc.compress_recordings(db, policy) == 1
    db.refresh(old)
    db.refresh(fresh)
    assert old.compressed and old.file_path.endswith(".jsonl.gz") and not original.exists()
    assert old.compressed_bytes < raw_size / 5
    assert old.byte_count == raw_size  # original size preserved
    assert not fresh.compressed and Path(fresh.file_path).exists()  # younger than compress_after_days
    # playback and download still see the original content
    assert len(session_recording_service.read_transcript(old)) == 200
    assert b"".join(session_recording_service.iter_raw_bytes(old)).decode().count("show version") == 200


def test_compress_recordings_zip(db):
    dev = _device(db)
    old = _recording(db, dev, days_old=10)
    svc.update_policy(db, "terminal_recordings", {"compression": "zip"}, "a@x")
    assert svc.compress_recordings(db, svc.get_policy(db, "terminal_recordings")) == 1
    db.refresh(old)
    assert old.file_path.endswith(".zip") and old.compressed
    assert session_recording_service.read_transcript(old) == [{"t": 0.1, "dir": "out", "data": "hi"}]
    assert b"".join(session_recording_service.iter_raw_bytes(old)) == b'{"t":0.1,"dir":"out","data":"hi"}\n'


def test_compress_skips_live_sessions_but_handles_orphans(db):
    dev = _device(db)
    live = _recording(db, dev, days_old=10, ended=False)  # started 10d ago, never ended
    live.started_at = svc._now() - dt.timedelta(hours=1)
    db.commit()
    orphan = _recording(db, dev, days_old=10, ended=False)  # crashed session from 10 days ago
    policy = svc.get_policy(db, "terminal_recordings")
    policy.compress_after_days = 0
    db.commit()
    assert svc.compress_recordings(db, policy) == 1
    db.refresh(live)
    db.refresh(orphan)
    assert not live.compressed and orphan.compressed


def test_compress_is_idempotent_and_survives_missing_file(db):
    dev = _device(db)
    gone = _recording(db, dev, days_old=10)
    Path(gone.file_path).unlink()
    ok = _recording(db, dev, days_old=10)
    policy = svc.get_policy(db, "terminal_recordings")
    assert svc.compress_recordings(db, policy) == 1
    assert svc.compress_recordings(db, policy) == 0
    db.refresh(gone)
    db.refresh(ok)
    assert not gone.compressed and ok.compressed


def test_compress_recovers_from_interrupted_run(db):
    """Compressed file written + original gone but row not updated (crash)."""
    dev = _device(db)
    row = _recording(db, dev, days_old=10)
    original = Path(row.file_path)
    svc.compress_file(original, original.with_name(original.name + ".gz"), "gzip")
    original.unlink()
    row.file_path = str(original)  # still points at the vanished .jsonl
    db.commit()
    # resolver can't find the original -> row is left alone rather than corrupted
    assert svc.compress_recordings(db, svc.get_policy(db, "terminal_recordings")) == 0


def test_recordings_run_compresses_bundles_and_marks_archived(db, uploads, monkeypatch):
    _destination(db)
    dev = _device(db)
    a = _recording(db, dev, days_old=10)
    b = _recording(db, dev, days_old=2)
    svc.update_policy(db, "terminal_recordings", {"archive_enabled": True, "compression": "gzip"}, "a@x")

    job = svc.run_policy_now(db, "terminal_recordings", "system")
    assert job.status == "completed"
    assert job.compressed_count == 1 and job.item_count == 2
    assert uploads.calls and uploads.calls[0][2].startswith("netguard-terminal-recordings_") and uploads.calls[0][2].endswith(".tar.gz")
    db.refresh(a)
    db.refresh(b)
    assert a.archived_at is not None and b.archived_at is not None
    assert not list(Path(settings.ARCHIVE_STORAGE_DIR).glob("*"))  # bundle removed after shipping
    assert job.file_path is None and job.size_bytes > 0

    # nothing new -> nothing re-uploaded
    uploads.calls.clear()
    job2 = svc.run_policy_now(db, "terminal_recordings", "system")
    assert job2.item_count == 0 and uploads.calls == []


def test_recordings_bundle_manifest_identifies_each_file(db, monkeypatch):
    _destination(db)
    captured = {}

    def fake_upload(type_, config, local_path, remote_filename):
        with tarfile.open(local_path, "r:gz") as tar:
            captured["names"] = tar.getnames()
            captured["manifest"] = json.loads(tar.extractfile("manifest.json").read())

    monkeypatch.setattr(backup_destination_service, "upload_to_destination", fake_upload)
    monkeypatch.setattr(backup_destination_service, "decrypt_config", lambda _c: {})
    dev = _device(db)
    row = _recording(db, dev, days_old=2)
    svc.update_policy(db, "terminal_recordings", {"archive_enabled": True, "compress_local": False}, "a@x")
    svc.run_policy_now(db, "terminal_recordings", "system")

    entry = captured["manifest"]["recordings"][0]
    assert entry["recording_id"] == str(row.id) and entry["device_hostname"] == "sw-1"
    assert entry["actor_email"] == "op@example.com" and entry["file"] in captured["names"]


def test_recordings_upload_failure_leaves_them_unarchived_for_retry(db, uploads, notify):
    _destination(db)
    dev = _device(db)
    row = _recording(db, dev, days_old=2)
    svc.update_policy(db, "terminal_recordings", {"archive_enabled": True}, "a@x")
    uploads.fail = True
    job = svc.run_policy_now(db, "terminal_recordings", "system")
    db.refresh(row)
    assert job.status == "completed" and row.archived_at is None
    assert json.loads(job.offsite_results)[0]["status"] == "failed"
    assert Path(row.file_path).exists()  # the evidence itself is untouched

    uploads.fail = False
    svc.run_policy_now(db, "terminal_recordings", "system")
    db.refresh(row)
    assert row.archived_at is not None


def test_recordings_archive_off_means_no_upload(db, uploads):
    _destination(db)
    dev = _device(db)
    _recording(db, dev, days_old=2)
    job = svc.run_policy_now(db, "terminal_recordings", "system")
    assert uploads.calls == [] and job.item_count == 0 and job.offsite_results is None


def test_purge_off_by_default(db):
    dev = _device(db)
    row = _recording(db, dev, days_old=900)
    svc.run_policy_now(db, "terminal_recordings", "system")
    assert db.get(TerminalSessionRecording, row.id) is not None


def test_purge_deletes_expired_rows_and_files_and_audits(db):
    dev = _device(db)
    old = _recording(db, dev, days_old=40)
    keep = _recording(db, dev, days_old=5)
    svc.update_policy(db, "terminal_recordings", {"purge_enabled": True, "retention_days": 30, "compress_local": False}, "a@x")
    old_path, old_id = Path(old.file_path), old.id

    job = svc.run_policy_now(db, "terminal_recordings", "system")
    assert job.purged_count == 1
    assert db.get(TerminalSessionRecording, old_id) is None and not old_path.exists()
    assert db.get(TerminalSessionRecording, keep.id) is not None
    audit = db.query(AuditLog).filter(AuditLog.action == "Terminal Recordings Purged by Retention Policy").one()
    assert str(old_id) in audit.detail and "count=1" in audit.detail


def test_purge_never_touches_live_session(db):
    dev = _device(db)
    live = _recording(db, dev, days_old=40, ended=False)
    live.started_at = svc._now() - dt.timedelta(hours=1)
    db.commit()
    policy = svc.update_policy(db, "terminal_recordings", {"purge_enabled": True, "retention_days": 1}, "a@x")
    assert svc.purge_recordings(db, policy, "system") == 0


def test_purge_guard_keeps_unarchived_recordings_while_archiving_is_on(db, uploads):
    _destination(db)
    dev = _device(db)
    unarchived = _recording(db, dev, days_old=40)
    archived = _recording(db, dev, days_old=40)
    archived.archived_at = svc._now()
    db.commit()
    policy = svc.update_policy(
        db, "terminal_recordings", {"purge_enabled": True, "retention_days": 30, "archive_enabled": True}, "a@x"
    )
    assert svc.purge_recordings(db, policy, "system") == 1
    assert db.get(TerminalSessionRecording, unarchived.id) is not None
    assert db.get(TerminalSessionRecording, archived.id) is None
    audit = db.query(AuditLog).filter(AuditLog.action == "Terminal Recordings Purged by Retention Policy").one()
    assert "skipped_without_offsite_copy=1" in audit.detail


def test_purge_guard_ignores_rows_whose_file_is_already_gone(db):
    dev = _device(db)
    row = _recording(db, dev, days_old=40)
    Path(row.file_path).unlink()
    policy = svc.update_policy(
        db, "terminal_recordings", {"purge_enabled": True, "retention_days": 30, "archive_enabled": True}, "a@x"
    )
    assert svc.purge_recordings(db, policy, "system") == 1


def test_purge_removes_compressed_files_too(db):
    dev = _device(db)
    row = _recording(db, dev, days_old=40)
    svc.compress_recordings(db, svc.get_policy(db, "terminal_recordings"))
    db.refresh(row)
    gz = Path(row.file_path)
    assert gz.exists()
    policy = svc.update_policy(db, "terminal_recordings", {"purge_enabled": True, "retention_days": 30}, "a@x")
    assert svc.purge_recordings(db, policy, "system") == 1 and not gz.exists()


def test_usage_stats(db, fake_export):
    dev = _device(db)
    _recording(db, dev, days_old=10, text="x" * 4000)
    _recording(db, dev, days_old=1, text="y" * 100)
    svc.compress_recordings(db, svc.get_policy(db, "terminal_recordings"))
    u = svc.usage(db, "terminal_recordings")
    assert u["recordings"] == 2 and u["compressed"] == 1 and u["raw_bytes"] == 4100
    assert u["stored_bytes"] < 4100
    svc.run_policy_now(db, "device_metrics", "system")
    assert svc.usage(db, "device_metrics")["archive_files"] == 1


def test_policy_warnings(db):
    svc.update_policy(db, "device_metrics", {"enabled": True, "frequency": "interval", "interval_hours": 720}, "a@x")
    warnings = svc.policy_warnings(svc.get_policy(db, "device_metrics"))
    assert warnings and "expire before they are archived" in warnings[0]
    svc.update_policy(db, "device_metrics", {"frequency": "daily"}, "a@x")
    assert svc.policy_warnings(svc.get_policy(db, "device_metrics")) == []


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------
@pytest.fixture()
def client(db, monkeypatch):
    from fastapi.testclient import TestClient

    from app.api import retention as retention_api
    from app.core.database import get_db
    from app.main import app

    admin = SimpleNamespace(email="admin@msp.example", tenant_id=None, is_msp_staff=True)

    def _db():
        yield db

    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[retention_api._msp_admin_only] = lambda: admin
    queued = []
    import app.tasks as tasks

    monkeypatch.setattr(tasks.run_retention_job_task, "delay", lambda job_id: queued.append(job_id))
    c = TestClient(app)
    c.queued = queued
    try:
        yield c
    finally:
        app.dependency_overrides.clear()


def test_api_list_and_update_policy(client, db):
    resp = client.get("/api/v1/retention/policies")
    assert resp.status_code == 200
    kinds = {p["kind"]: p for p in resp.json()["policies"]}
    assert set(kinds) == {"device_metrics", "terminal_recordings"}
    assert kinds["device_metrics"]["live_retention"] == {"period": "30d", "days": 30}
    assert kinds["device_metrics"]["enabled"] is False and kinds["device_metrics"]["next_run_at"] is None

    dest = _destination(db)
    put = client.put(
        "/api/v1/retention/policies/device_metrics",
        json={"enabled": True, "compression": "zip", "archive_enabled": True, "destination_ids": [str(dest.id)], "retention_days": 45},
    )
    assert put.status_code == 200, put.text
    body = put.json()
    assert (body["enabled"], body["compression"], body["retention_days"]) == (True, "zip", 45)
    assert body["destination_ids"] == [str(dest.id)] and body["next_run_at"] is not None
    assert db.query(AuditLog).filter(AuditLog.action == "Retention Policy Updated").count() == 1


def test_api_update_policy_validation(client):
    assert client.put("/api/v1/retention/policies/device_metrics", json={"compression": "rar"}).status_code == 422
    assert client.put("/api/v1/retention/policies/device_metrics", json={"retention_days": 0}).status_code == 422
    assert client.put("/api/v1/retention/policies/bogus", json={}).status_code == 422
    assert client.put("/api/v1/retention/policies/device_metrics", json={"destination_ids": [str(uuid.uuid4())]}).status_code == 404
    assert client.put("/api/v1/retention/policies/device_metrics", json={"destination_ids": ["nope"]}).status_code == 422


def test_api_run_queues_job_and_blocks_duplicates(client, db):
    resp = client.post("/api/v1/retention/policies/device_metrics/run")
    assert resp.status_code == 202, resp.text
    assert resp.json()["status"] == "running" and client.queued == [resp.json()["id"]]
    assert client.post("/api/v1/retention/policies/device_metrics/run").status_code == 409


def test_api_run_reports_unreachable_broker(client, db, monkeypatch):
    import app.tasks as tasks

    def down(_job_id):
        raise ConnectionError("redis down")

    monkeypatch.setattr(tasks.run_retention_job_task, "delay", down)
    assert client.post("/api/v1/retention/policies/terminal_recordings/run").status_code == 503
    job = db.query(ArchiveJob).one()
    assert job.status == "failed" and "Could not queue" in job.error_message


def test_api_jobs_download_and_delete(client, db, fake_export):
    job = svc.run_policy_now(db, "device_metrics", "system")
    listing = client.get("/api/v1/retention/jobs", params={"kind": "device_metrics"}).json()
    assert len(listing) == 1 and listing[0]["downloadable"] is True and listing[0]["file_name"].endswith(".jsonl.gz")

    dl = client.get(f"/api/v1/retention/jobs/{job.id}/download")
    assert dl.status_code == 200 and dl.headers["content-type"] == "application/gzip"
    assert gzip.decompress(dl.content) == LINE

    assert client.delete(f"/api/v1/retention/jobs/{job.id}").status_code == 204
    assert not Path(job.file_path).exists()
    assert client.get(f"/api/v1/retention/jobs/{job.id}/download").status_code == 404
    assert client.delete(f"/api/v1/retention/jobs/{job.id}").status_code == 404


def test_api_cannot_delete_running_job(client, db):
    job = svc.create_job(db, "device_metrics", "x")
    assert client.delete(f"/api/v1/retention/jobs/{job.id}").status_code == 409


def test_api_requires_msp_admin(db):
    from fastapi.testclient import TestClient

    from app.api import retention as retention_api
    from app.core.database import get_db
    from app.core.deps import get_current_user
    from app.main import app

    tenant_admin = SimpleNamespace(email="t@x", tenant_id=uuid.uuid4(), is_msp_staff=False)
    # Let the real _msp_admin_only run, with only its inner role gate satisfied.
    app.dependency_overrides[get_db] = lambda: (yield db)  # pragma: no cover - replaced below
    def _db():
        yield db

    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[retention_api._admin_only] = lambda: tenant_admin
    app.dependency_overrides[get_current_user] = lambda: tenant_admin
    try:
        resp = TestClient(app).get("/api/v1/retention/policies")
        assert resp.status_code == 403
    finally:
        app.dependency_overrides.clear()


def test_terminal_recording_download_of_compressed_file(db, client):
    from app.api import terminal_recordings as rec_api
    from app.main import app

    dev = _device(db)
    row = _recording(db, dev, days_old=10, text='{"t":0,"dir":"out","data":"x"}\n' * 50)
    svc.compress_recordings(db, svc.get_policy(db, "terminal_recordings"))
    app.dependency_overrides[rec_api._reviewer_only] = lambda: SimpleNamespace(email="r@x", is_msp_staff=True)

    meta = client.get(f"/api/v1/terminal-recordings/{row.id}").json()
    assert meta["compressed"] is True and meta["compressed_bytes"] < meta["byte_count"]
    dl = client.get(f"/api/v1/terminal-recordings/{row.id}/download")
    assert dl.status_code == 200
    assert dl.content == ('{"t":0,"dir":"out","data":"x"}\n' * 50).encode()
    assert f"terminal-session-{row.id}.jsonl" in dl.headers["content-disposition"]
    assert len(client.get(f"/api/v1/terminal-recordings/{row.id}/transcript").json()["records"]) == 50
