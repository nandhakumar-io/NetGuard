"""Production-grade concurrency, timeout, and non-stalling verification tests.

Verifies:
1. Device Gateway executes blocking jobs via ThreadPoolExecutor so slow/parallel
   devices never stall the asyncio NATS event loop, separates SNMP poll and
   deploy semaphores, enforces per-job deadlines, and always closes DB sessions.
2. Polling sweeps exclude DECOMMISSIONED devices and honor Redis in-flight
   locks (plus guaranteed lock release in finally).
3. VictoriaMetrics client trips a fast fail-open cooldown on ConnectError /
   TimeoutException so hundreds of poll workers don't stall behind a downed TSDB.
4. SNMP table walks break out of duplicate-OID loops and enforce bounded
   asyncio deadlines.
5. Reachability TCP probes check ports concurrently (1x timeout, not 4x).
6. device_job_service fails fast with DeviceJobTimeoutError when NATS stalls.
"""
from __future__ import annotations

import asyncio
import datetime
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import tasks
from app.core import vm_client
from app.core.config import settings
from app.core.database import Base
from app.device_gateway import main as gw_main
from app.models.device import Device, DeviceLifecycleState, DeviceVendor
from app.schemas.device_job import DeviceJobRequest, DeviceJobResult, DeviceOperation
from app.services import (
    device_job_service,
    reachability_service,
    redis_cache,
    snmp_service,
)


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


def test_device_gateway_runs_simultaneous_jobs_nonblocking_and_enforces_timeout():
    async def _scenario():
        poll_sem = asyncio.Semaphore(8)
        exec_sem = asyncio.Semaphore(4)
        pool = ThreadPoolExecutor(max_workers=12)
        published: list[tuple[str, bytes]] = []

        class _FakeNC:
            async def publish(self, subject: str, payload: bytes) -> None:
                published.append((subject, payload))

        fake_nc = _FakeNC()
        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
        exp_iso = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=60)).isoformat()

        def _make_msg(op: DeviceOperation, idx: int):
            req = DeviceJobRequest(
                job_id=f"job-{idx}",
                tenant_id=str(uuid.uuid4()),
                device_id=str(uuid.uuid4()),
                operation=op,
                params={},
                requested_by="ops@campus.local",
                issued_at=now_iso,
                expires_at=exp_iso,
                signature="sig",
            )
            return SimpleNamespace(data=req.model_dump_json().encode("utf-8"))

        closed_dbs: list[int] = []

        class _FakeDB:
            def close(self) -> None:
                closed_dbs.append(1)

        def _slow_execute(job, device, db):
            time.sleep(0.25)
            return DeviceJobResult(
                job_id=job.job_id,
                success=True,
                output="ok",
                error=None,
                executed_at=now_iso,
            )

        msgs = [
            _make_msg(DeviceOperation.SNMP_POLL, i) if i < 4 else _make_msg(DeviceOperation.DEPLOY_CONFIG, i)
            for i in range(6)
        ]

        with (
            patch.object(gw_main, "SessionLocal", side_effect=lambda: _FakeDB()),
            patch.object(gw_main.validator, "validate", return_value=SimpleNamespace(hostname="sw-01")),
            patch.object(gw_main.executor, "execute", side_effect=_slow_execute),
            patch.object(gw_main.audit_service, "record_event"),
        ):
            t0 = time.perf_counter()
            await asyncio.gather(
                *(gw_main._handle_message(m, poll_sem, exec_sem, pool, fake_nc) for m in msgs)
            )
            elapsed = time.perf_counter() - t0

        assert len(published) == 6
        assert len(closed_dbs) == 6
        # Sequential blocking execution of 6 x 0.25s would take >= 1.50s;
        # concurrent thread-pool execution finishes in ~0.25-0.45s.
        assert elapsed < 0.85

        # Now test timeout handling + guaranteed db.close()
        published.clear()
        closed_dbs.clear()

        def _hung_execute(job, device, db):
            time.sleep(0.4)
            return DeviceJobResult(job_id=job.job_id, success=True, output="late", executed_at=now_iso)

        with (
            patch.object(gw_main, "SessionLocal", side_effect=lambda: _FakeDB()),
            patch.object(gw_main.validator, "validate", return_value=SimpleNamespace(hostname="hung-sw")),
            patch.object(gw_main.executor, "execute", side_effect=_hung_execute),
            patch.object(gw_main.audit_service, "record_event"),
            patch.object(settings, "DEVICE_GATEWAY_JOB_TIMEOUT_SECONDS", 0.05),
            patch.object(gw_main.asyncio, "wait_for", side_effect=asyncio.TimeoutError()),
        ):
            await gw_main._handle_message(msgs[0], poll_sem, exec_sem, pool, fake_nc)

        assert len(published) == 1
        res = DeviceJobResult.model_validate_json(published[0][1].decode("utf-8"))
        assert res.success is False
        assert "timed out" in (res.error or "").lower()
        assert len(closed_dbs) == 1
        pool.shutdown(wait=True)

    asyncio.run(_scenario())


def test_polling_sweeps_dedup_inflight_and_skip_decommissioned(db_session):
    active_sw = Device(
        hostname="sw-active",
        ip_address="10.0.1.1",
        vendor=DeviceVendor.CISCO,
        supports_snmp=True,
        lifecycle_state=DeviceLifecycleState.PRODUCTION,
    )
    retired_sw = Device(
        hostname="sw-retired",
        ip_address="10.0.1.2",
        vendor=DeviceVendor.CISCO,
        supports_snmp=True,
        lifecycle_state=DeviceLifecycleState.DECOMMISSIONED,
    )
    db_session.add_all([active_sw, retired_sw])
    db_session.commit()

    lock_state: set[str] = set()

    def _fake_acquire(name: str, ttl_seconds: int = 60) -> bool:
        if name in lock_state:
            return False
        lock_state.add(name)
        return True

    def _fake_release(name: str) -> None:
        lock_state.discard(name)

    with (
        patch("app.tasks.SessionLocal", return_value=db_session),
        patch.object(db_session, "close", lambda: None),
        patch.object(redis_cache, "acquire_inflight_lock", side_effect=_fake_acquire),
        patch.object(redis_cache, "release_inflight_lock", side_effect=_fake_release),
        patch("app.tasks.snmp_poll_task.apply_async") as mock_snmp_apply,
        patch("app.tasks.reachability_task.apply_async") as mock_reach_apply,
    ):
        assert tasks.run_snmp_poll_sweep_task() == 1
        assert mock_snmp_apply.call_count == 1
        assert mock_snmp_apply.call_args.kwargs["args"] == [str(active_sw.id)]

        # Second overlapping tick before active_sw finishes must skip duplicate enqueue!
        assert tasks.run_snmp_poll_sweep_task() == 0
        assert mock_snmp_apply.call_count == 1

        # Reachability sweep also skips retired switch and deduplicates on overlap
        assert tasks.run_reachability_sweep_task() == 1
        assert tasks.run_reachability_sweep_task() == 0
        assert mock_reach_apply.call_count == 1

        # Running snmp_poll_task releases the lock in finally even when job fails
        with (
            patch.object(settings, "DEVICE_GATEWAY_ENABLED", False),
            patch("app.services.metrics_service.poll_device", side_effect=RuntimeError("boom")),
        ):
            with pytest.raises(RuntimeError):
                tasks.snmp_poll_task(str(active_sw.id))

        # Now that lock is released, next sweep can enqueue active_sw again!
        assert tasks.run_snmp_poll_sweep_task() == 1


def test_vm_client_trips_fast_cooldown_on_connect_error():
    vm_client.reset_client_state()
    mock_http = MagicMock()
    mock_http.get.side_effect = httpx.ConnectError("connection refused")
    try:
        with patch.object(vm_client, "_get_client", return_value=mock_http):
            assert vm_client.fleet_latest_metrics() == {}
            # First failure trips cooldown -> next calls short-circuit without hitting httpx
            assert vm_client.fleet_latest_interface_metrics() == {}
            assert vm_client.fleet_metric_history_hourly(
                "cpu_utilization_pct",
                datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=1),
                datetime.datetime.now(datetime.timezone.utc),
            ) == []
            assert mock_http.get.call_count == 1
    finally:
        vm_client.reset_client_state()


def test_snmp_walk_breaks_oid_loop_and_bounds_deadline():
    # Confirm _walk_deadline scales cleanly from config
    with patch.object(settings, "SNMP_WALK_DEADLINE_SECONDS", 12.0):
        assert snmp_service._walk_deadline(2.0) == 12.0
        assert snmp_service._walk_deadline(5.0) == 20.0

    # Verify duplicate-OID guard terminates runaway SNMP agent loop cleanly
    looping_oid = "1.3.6.1.2.1.2.2.1.2.1"
    calls = 0

    async def _fake_next_cmd(*args, **kwargs):
        nonlocal calls
        calls += 1
        return (None, 0, 0, [(looping_oid, "Gi1/0/1")])

    fake_asyncio = SimpleNamespace(
        SnmpEngine=MagicMock,
        CommunityData=MagicMock,
        UdpTransportTarget=MagicMock,
        ContextData=MagicMock,
        ObjectType=lambda x: x,
        ObjectIdentity=lambda x: x,
        nextCmd=_fake_next_cmd,
    )
    fake_hlapi = SimpleNamespace(asyncio=fake_asyncio)
    fake_pysnmp = SimpleNamespace(hlapi=fake_hlapi)

    with patch.dict(
        "sys.modules",
        {
            "pysnmp": fake_pysnmp,
            "pysnmp.hlapi": fake_hlapi,
            "pysnmp.hlapi.v1arch": None,
            "pysnmp.hlapi.v1arch.asyncio": None,
            "pysnmp.hlapi.asyncio": fake_asyncio,
        },
    ):
        out = snmp_service._walk_via_pysnmp("10.0.0.1", "public", "1.3.6.1.2.1.2.2.1.2", "v2c", 1.0)
        assert out == {"1": "Gi1/0/1"}
        assert calls == 2

        # Also verify walk deadline caps slow agents and returns partial rows collected
        idx = 0

        async def _slow_next_cmd(*args, **kwargs):
            nonlocal idx
            idx += 1
            if idx == 2:
                await asyncio.sleep(0.5)
            return (None, 0, 0, [(f"1.3.6.1.2.1.2.2.1.2.{idx}", f"Gi1/0/{idx}")])

        fake_asyncio.nextCmd = _slow_next_cmd
        with patch.object(snmp_service, "_walk_deadline", return_value=0.05):
            partial = snmp_service._walk_via_pysnmp(
                "10.0.0.1", "public", "1.3.6.1.2.1.2.2.1.2", "v2c", 1.0
            )
        assert partial == {"1": "Gi1/0/1"}


def test_concurrent_tcp_probe_does_not_stack_sequential_timeouts():
    def _fake_conn(addr, timeout=1.0):
        _, port = addr
        if port == 443:
            sock = MagicMock()
            sock.__enter__ = MagicMock(return_value=sock)
            sock.__exit__ = MagicMock(return_value=False)
            return sock
        time.sleep(0.25)
        raise OSError("timeout")

    with patch("socket.create_connection", side_effect=_fake_conn):
        t0 = time.perf_counter()
        assert reachability_service._tcp_probe("10.0.0.99", timeout=0.25) is True
        elapsed = time.perf_counter() - t0
    assert elapsed < 0.15


def test_device_job_service_fails_fast_when_nats_unreachable():
    async def _fake_connect(*args, **kwargs):
        raise TimeoutError("nats connect timed out")

    with patch("nats.connect", new=AsyncMock(side_effect=_fake_connect)):
        with pytest.raises(device_job_service.DeviceJobTimeoutError, match="Unable to connect to NATS"):
            device_job_service.submit_job_sync(
                tenant_id=str(uuid.uuid4()),
                device_id=str(uuid.uuid4()),
                operation=DeviceOperation.SNMP_POLL,
                params={},
                requested_by="system",
                timeout_seconds=1.0,
            )


def test_snmp_poll_waits_past_gateway_deadline(db_session):
    device = Device(
        hostname="slow-snmp",
        ip_address="10.0.0.10",
        vendor=DeviceVendor.CISCO,
        supports_snmp=True,
    )
    db_session.add(device)
    db_session.commit()
    captured: dict = {}

    def _fake_submit(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(output='{"health_color":"green"}')

    with (
        patch("app.tasks.SessionLocal", return_value=db_session),
        patch.object(db_session, "close", lambda: None),
        patch.object(settings, "DEVICE_GATEWAY_ENABLED", True),
        patch.object(settings, "DEVICE_GATEWAY_JOB_TIMEOUT_SECONDS", 75.0),
        patch.object(device_job_service, "submit_job_sync", side_effect=_fake_submit),
        patch.object(redis_cache, "release_inflight_lock"),
    ):
        assert tasks.snmp_poll_task(str(device.id)) == "green"

    assert captured["timeout_seconds"] == 95.0
    assert captured["ttl_seconds"] == 155


def test_snmp_walk_respects_custom_high_max_rows_for_institutional_wlcs():
    row_counter = 0

    async def _many_rows_next_cmd(*args, **kwargs):
        nonlocal row_counter
        row_counter += 1
        return (None, 0, 0, [(f"1.3.6.1.4.1.14179.2.2.1.1.3.{row_counter}", f"AP-{row_counter}")])

    fake_asyncio = SimpleNamespace(
        SnmpEngine=MagicMock,
        CommunityData=MagicMock,
        UdpTransportTarget=MagicMock,
        ContextData=MagicMock,
        ObjectType=lambda x: x,
        ObjectIdentity=lambda x: x,
        nextCmd=_many_rows_next_cmd,
    )
    fake_hlapi = SimpleNamespace(asyncio=fake_asyncio)
    fake_pysnmp = SimpleNamespace(hlapi=fake_hlapi)

    with patch.dict(
        "sys.modules",
        {
            "pysnmp": fake_pysnmp,
            "pysnmp.hlapi": fake_hlapi,
            "pysnmp.hlapi.v1arch": None,
            "pysnmp.hlapi.v1arch.asyncio": None,
            "pysnmp.hlapi.asyncio": fake_asyncio,
        },
    ):
        auth = snmp_service.SnmpAuthConfig(version="v2c", community="public")
        rows = snmp_service._walk(
            "10.0.0.10", auth, "1.3.6.1.4.1.14179.2.2.1.1.3", 1.0, max_rows=320
        )
    assert len(rows) == 320


def test_deployment_engine_passes_bounded_ssh_timeouts():
    from app.services import deployment_engine

    captured: dict = {}

    class _FakeConn:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def send_config_set(self, cmds):
            return "ok"

        def save_config(self):
            return None

    def _fake_connect(**kwargs):
        captured.update(kwargs)
        return _FakeConn()

    with patch("netmiko.ConnectHandler", side_effect=_fake_connect):
        res = deployment_engine.deploy_config(
            hostname="l3-core-01",
            ip_address="10.0.0.1",
            device_type="cisco_ios",
            username="netops",
            password="secret",
            config_commands=["interface Gi1/0/1", "description uplink"],
            max_attempts=1,
        )
    assert res.success is True
    assert captured["conn_timeout"] == 10
    assert captured["auth_timeout"] == 10
    assert captured["banner_timeout"] == 15
    assert captured["read_timeout_override"] == 30


def test_device_gateway_subscribes_with_nats_queue_groups():
    subscriptions: list[tuple[str, str | None]] = []

    class _FakeSub:
        async def unsubscribe(self) -> None:
            return None

    class _FakeNC:
        async def subscribe(self, subject: str, queue: str | None = None, cb=None):
            subscriptions.append((subject, queue))
            return _FakeSub()

        async def drain(self) -> None:
            return None

    async def _run_and_stop():
        with (
            patch.object(gw_main.nats, "connect", new=AsyncMock(return_value=_FakeNC())),
            patch.object(type(gw_main.settings), "validate_production_secrets"),
            patch.object(gw_main.asyncio.Event, "wait", new=AsyncMock(return_value=True)),
        ):
            await gw_main.run()

    asyncio.run(_run_and_stop())
    assert (gw_main.JOBS_REQUEST_SUBJECT, "netguard-device-gateway") in subscriptions
    assert (gw_main.TERMINAL_OPEN_SUBJECT, "netguard-device-gateway-terminal") in subscriptions


def test_gateway_poll_semaphore_applies_runtime_limit_changes():
    async def _scenario():
        limiter = gw_main.AdjustableSemaphore(2)
        await limiter.__aenter__()
        await limiter.__aenter__()
        await limiter.set_limit(1)

        waiting_job = asyncio.create_task(limiter.__aenter__())
        await asyncio.sleep(0)
        assert not waiting_job.done()

        await limiter.__aexit__(None, None, None)
        await asyncio.sleep(0)
        assert not waiting_job.done()

        await limiter.__aexit__(None, None, None)
        await asyncio.wait_for(waiting_job, timeout=1)
        await limiter.__aexit__(None, None, None)

    asyncio.run(_scenario())


def test_snmp_getbulk_batches_multiple_rows_and_falls_back_cleanly():
    bulk_calls = 0
    next_calls = 0

    async def _fake_bulk_cmd(*args, **kwargs):
        nonlocal bulk_calls
        bulk_calls += 1
        rows = [[(f"1.3.6.1.2.1.2.2.1.2.{i}", f"Gi1/0/{i}")] for i in range(1, 26)]
        return (None, 0, 0, rows)

    async def _fake_next_cmd(*args, **kwargs):
        nonlocal next_calls
        next_calls += 1
        if next_calls == 1:
            return (None, 0, 0, [("1.3.6.1.2.1.2.2.1.2.1", "Gi1/0/1")])
        return (None, 0, 0, [("1.3.6.1.2.1.9.9.9.1", "end")])

    fake_asyncio = SimpleNamespace(
        SnmpEngine=MagicMock,
        CommunityData=MagicMock,
        UdpTransportTarget=MagicMock,
        ContextData=MagicMock,
        ObjectType=lambda x: x,
        ObjectIdentity=lambda x: x,
        bulkCmd=_fake_bulk_cmd,
        nextCmd=_fake_next_cmd,
    )
    fake_hlapi = SimpleNamespace(asyncio=fake_asyncio)
    fake_pysnmp = SimpleNamespace(hlapi=fake_hlapi)

    with patch.dict(
        "sys.modules",
        {
            "pysnmp": fake_pysnmp,
            "pysnmp.hlapi": fake_hlapi,
            "pysnmp.hlapi.v1arch": None,
            "pysnmp.hlapi.v1arch.asyncio": None,
            "pysnmp.hlapi.asyncio": fake_asyncio,
        },
    ):
        auth = snmp_service.SnmpAuthConfig(version="v2c", community="public")
        rows = snmp_service._walk(
            "10.0.0.1", auth, "1.3.6.1.2.1.2.2.1.2", 1.0, max_rows=25
        )
        assert len(rows) == 25
        assert bulk_calls == 1
        assert next_calls == 0

        # If GETBULK fails with an agent error on first attempt, seamlessly falls back to nextCmd
        async def _failing_bulk(*args, **kwargs):
            return ("genErr", 1, 0, [])

        fake_asyncio.bulkCmd = _failing_bulk
        rows_fallback = snmp_service._walk(
            "10.0.0.1", auth, "1.3.6.1.2.1.2.2.1.2", 1.0, max_rows=10
        )
        assert rows_fallback == {"1": "Gi1/0/1"}
        assert next_calls == 2


def test_executor_per_device_control_lock_blocks_overlap_and_releases(db_session):
    from app.device_gateway import executor

    dev = Device(
        hostname="core-l3-01",
        ip_address="10.0.0.1",
        vendor=DeviceVendor.CISCO,
        supports_snmp=True,
    )
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    exp_iso = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=60)).isoformat()
    job = DeviceJobRequest(
        job_id="ctrl-1",
        tenant_id=str(uuid.uuid4()),
        device_id=str(dev.id or uuid.uuid4()),
        operation=DeviceOperation.DEPLOY_CONFIG,
        params={"config_text": "ntp server 10.0.0.5"},
        requested_by="netops@campus.local",
        issued_at=now_iso,
        expires_at=exp_iso,
        signature="sig",
    )

    with (
        patch.object(executor, "_acquire_device_exec_lock", return_value=False),
    ):
        busy_res = executor.execute(job, dev, db_session)
    assert busy_res.success is False
    assert "busy executing another control operation" in (busy_res.error or "")

    # Verify lock is always released in finally even if protocol_manager raises
    released: list[str] = []
    with (
        patch.object(executor, "_acquire_device_exec_lock", return_value=True),
        patch.object(executor.redis_cache, "release_inflight_lock", side_effect=released.append),
        patch.object(executor.protocol_manager, "ProtocolManager", side_effect=RuntimeError("ssh error")),
    ):
        err_res = executor.execute(job, dev, db_session)
    assert err_res.success is False
    assert len(released) == 1


def test_device_job_service_reuses_persistent_nats_client_on_live_loop():
    connect_calls = 0

    class _FakeSub:
        async def next_msg(self, timeout=1.0):
            res = DeviceJobResult(
                job_id=self._job_id,
                success=True,
                output="ok",
                executed_at=datetime.datetime.now(datetime.timezone.utc).isoformat(),
            )
            return SimpleNamespace(data=res.model_dump_json().encode("utf-8"))

        async def unsubscribe(self) -> None:
            return None

    class _FakeNC:
        def __init__(self):
            self.is_connected = True
            self.closed = False
            self._last_sub = None

        async def subscribe(self, subject: str):
            sub = _FakeSub()
            sub._job_id = subject.rsplit(".", 1)[-1]
            self._last_sub = sub
            return sub

        async def publish(self, subject: str, payload: bytes) -> None:
            return None

        async def close(self) -> None:
            self.closed = True
            self.is_connected = False

    fake_nc = _FakeNC()

    async def _fake_connect(*args, **kwargs):
        nonlocal connect_calls
        connect_calls += 1
        return fake_nc

    async def _run():
        device_job_service._LOOP_CLIENTS.clear()
        with (
            patch.object(device_job_service, "_REAL_NATS_CONNECT", _fake_connect),
            patch.object(device_job_service.nats, "connect", _fake_connect),
        ):
            for _ in range(3):
                r = await device_job_service.submit_job(
                    tenant_id=str(uuid.uuid4()),
                    device_id=str(uuid.uuid4()),
                    operation=DeviceOperation.GET_FACTS,
                    params={},
                    requested_by="api@campus.local",
                    timeout_seconds=2.0,
                )
                assert r.success is True
        device_job_service._LOOP_CLIENTS.clear()

    asyncio.run(_run())
    assert connect_calls == 1
    assert fake_nc.closed is False


def test_telemetry_retention_cleanup_prunes_only_expired_rows(db_session):
    from app.models.device_status_history import DeviceStatusHistory
    from app.models.interface_status import InterfaceOperStatus, InterfaceStatus
    from app.models.syslog_message import SyslogMessage, SyslogSeverity

    now = datetime.datetime.now(datetime.timezone.utc)
    old_ts = now - datetime.timedelta(days=45)
    fresh_ts = now - datetime.timedelta(days=2)

    dev = Device(hostname="ret-sw", ip_address="10.0.9.1", vendor=DeviceVendor.CISCO)
    db_session.add(dev)
    db_session.flush()

    db_session.add_all(
        [
            InterfaceStatus(
                device_id=dev.id, if_index="1", if_descr="Gi1/0/1",
                status=InterfaceOperStatus.DOWN, changed_at=old_ts,
            ),
            InterfaceStatus(
                device_id=dev.id, if_index="1", if_descr="Gi1/0/1",
                status=InterfaceOperStatus.UP, changed_at=fresh_ts,
            ),
            DeviceStatusHistory(device_id=dev.id, status=dev.status, changed_at=old_ts),
            DeviceStatusHistory(device_id=dev.id, status=dev.status, changed_at=fresh_ts),
            SyslogMessage(
                device_id=dev.id, source_ip="10.0.9.1", severity=SyslogSeverity.WARNING,
                message="old", raw="old", received_at=old_ts,
            ),
            SyslogMessage(
                device_id=dev.id, source_ip="10.0.9.1", severity=SyslogSeverity.WARNING,
                message="fresh", raw="fresh", received_at=fresh_ts,
            ),
        ]
    )
    db_session.commit()

    with (
        patch("app.tasks.SessionLocal", return_value=db_session),
        patch.object(db_session, "close", lambda: None),
        patch.object(settings, "TELEMETRY_RETENTION_DAYS", 30),
    ):
        res = tasks.run_telemetry_retention_cleanup_task()

    assert res == {"interface_status_deleted": 1, "device_status_deleted": 1, "syslog_deleted": 1}
    assert db_session.query(InterfaceStatus).count() == 1
    assert db_session.query(DeviceStatusHistory).count() == 1
    assert db_session.query(SyslogMessage).count() == 1


