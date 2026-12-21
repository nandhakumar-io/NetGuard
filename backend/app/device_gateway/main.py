"""Device Gateway entrypoint: subscribes to `jobs.request` on NATS,
independently validates each job, executes it, publishes the result to
`jobs.result.<job_id>`, and writes an audit record for every outcome —
accepted or rejected. This is the only NetGuard process meant to run
with network-management connectivity and OpenBao device-credential
access (see docker-compose.yaml's `device-gateway` service and
`netguard-secrets` / `netguard-execution` networks).

Deliberately a plain asyncio consume loop, not a Celery worker: job
handling here must be a tight validate -> execute -> respond path with
no shared task queue/broker in common with the rest of the app (that
separation is part of the trust boundary, not just a style choice).
"""
from __future__ import annotations

import asyncio
import logging
import signal
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import nats

from app.core.config import settings
from app.core.database import SessionLocal
from app.device_gateway import executor, terminal_executor, validator
from app.models.device_gateway_settings import (
    MAX_CONFIGURABLE_POLL_CONCURRENCY,
    SETTINGS_ROW_ID,
    DeviceGatewaySettings,
)
from app.schemas.device_job import DeviceJobRequest, DeviceJobResult, DeviceOperation
from app.schemas.terminal_job import (
    TERMINAL_OPEN_SUBJECT,
    TERMINAL_RESULT_SUBJECT_PREFIX,
    TerminalOpenRequest,
    TerminalOpenResult,
)
from app.services import audit_service

logger = logging.getLogger("netguard.device_gateway.main")

JOBS_REQUEST_SUBJECT = "jobs.request"
JOBS_RESULT_SUBJECT_PREFIX = "jobs.result"

# Terminal sessions run for a long time (up to terminal_executor's own
# idle timeout) and are user-interactive, so they are NOT put through the
# job semaphores.
MAX_CONCURRENT_TERMINALS = 20

# Backward-compatible module constants derived from settings defaults;
# polls and config/deploy executions get separate semaphores so a 300-switch
# SNMP sweep never stalls urgent deploys/rollbacks (and vice versa).
MAX_CONCURRENT_POLL_JOBS = max(1, int(getattr(settings, "DEVICE_GATEWAY_MAX_CONCURRENT_POLLS", 32)))
MAX_CONCURRENT_JOBS = max(1, int(getattr(settings, "DEVICE_GATEWAY_MAX_CONCURRENT_EXEC_JOBS", 16)))
POLL_CONCURRENCY_REFRESH_SECONDS = 5


class AdjustableSemaphore:
    def __init__(self, limit: int):
        self._limit = max(1, int(limit))
        self._active = 0
        self._condition = asyncio.Condition()

    async def __aenter__(self):
        async with self._condition:
            await self._condition.wait_for(lambda: self._active < self._limit)
            self._active += 1
        return self

    async def __aexit__(self, exc_type, exc_value, traceback):
        async with self._condition:
            self._active -= 1
            self._condition.notify_all()

    async def set_limit(self, limit: int) -> None:
        async with self._condition:
            self._limit = max(1, min(int(limit), MAX_CONFIGURABLE_POLL_CONCURRENCY))
            self._condition.notify_all()


def _read_poll_concurrency_limit() -> int | None:
    db = SessionLocal()
    try:
        row = db.get(DeviceGatewaySettings, SETTINGS_ROW_ID)
        configured_limit = row.max_concurrent_polls if row else MAX_CONCURRENT_POLL_JOBS
        return max(
            1,
            min(configured_limit, MAX_CONCURRENT_POLL_JOBS, MAX_CONFIGURABLE_POLL_CONCURRENCY),
        )
    except Exception:
        logger.exception("device_gateway: unable to read poll concurrency setting")
        return None
    finally:
        db.close()


async def _refresh_poll_concurrency(poll_semaphore: AdjustableSemaphore, stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), timeout=POLL_CONCURRENCY_REFRESH_SECONDS)
            return
        except asyncio.TimeoutError:
            pass

        limit = _read_poll_concurrency_limit()
        if limit is not None:
            await poll_semaphore.set_limit(limit)


async def _handle_message(
    msg,
    poll_semaphore: AdjustableSemaphore,
    exec_semaphore: asyncio.Semaphore,
    job_pool: ThreadPoolExecutor,
    nc,
) -> None:
    try:
        job = DeviceJobRequest.model_validate_json(msg.data)
    except Exception as exc:  # noqa: BLE001 - malformed input, never crash the loop
        logger.warning("device_gateway: dropped unparseable job message: %s", exc)
        return

    sem = poll_semaphore if job.operation == DeviceOperation.SNMP_POLL else exec_semaphore
    async with sem:
        db = SessionLocal()
        try:
            try:
                device = validator.validate(job, db, settings.DEVICE_JOB_SIGNING_KEY)
            except validator.JobRejected as exc:
                logger.warning("device_gateway: rejected job %s: %s", job.job_id, exc)
                try:
                    audit_service.record_event(
                        db,
                        actor=f"user:{job.requested_by}",
                        action=f"device_job.{job.operation.value}",
                        result="rejected",
                        device_hostname=job.device_id,
                        change_request_id=job.change_request_id,
                        detail=str(exc),
                        tenant_id=job.tenant_id,
                    )
                except Exception:  # noqa: BLE001
                    logger.exception("device_gateway: audit log failed on rejection for %s", job.job_id)
                result = DeviceJobResult(
                    job_id=job.job_id,
                    success=False,
                    error=f"rejected: {exc}",
                    executed_at=datetime.now(timezone.utc).isoformat(),
                )
                await nc.publish(
                    f"{JOBS_RESULT_SUBJECT_PREFIX}.{job.job_id}",
                    result.model_dump_json().encode("utf-8"),
                )
                return

            job_timeout = max(5.0, float(getattr(settings, "DEVICE_GATEWAY_JOB_TIMEOUT_SECONDS", 110.0)))
            loop = asyncio.get_running_loop()
            try:
                result = await asyncio.wait_for(
                    loop.run_in_executor(job_pool, executor.execute, job, device, db),
                    timeout=job_timeout,
                )
            except asyncio.TimeoutError:
                logger.warning(
                    "device_gateway: job %s (%s on %s) exceeded %.1fs timeout",
                    job.job_id, job.operation.value, device.hostname, job_timeout,
                )
                result = DeviceJobResult(
                    job_id=job.job_id,
                    success=False,
                    error=f"execution timed out after {job_timeout:.0f}s",
                    executed_at=datetime.now(timezone.utc).isoformat(),
                )
            except Exception as exc:  # noqa: BLE001
                logger.exception("device_gateway: unexpected error executing job %s", job.job_id)
                result = DeviceJobResult(
                    job_id=job.job_id,
                    success=False,
                    error=f"execution error: {exc}",
                    executed_at=datetime.now(timezone.utc).isoformat(),
                )

            should_audit = (
                job.operation != DeviceOperation.SNMP_POLL
                or not result.success
                or bool(getattr(settings, "DEVICE_GATEWAY_AUDIT_POLL_SUCCESS", False))
            )
            if should_audit:
                try:
                    audit_service.record_event(
                        db,
                        actor=f"user:{job.requested_by}",
                        action=f"device_job.{job.operation.value}",
                        result="success" if result.success else "failure",
                        device_hostname=device.hostname,
                        change_request_id=job.change_request_id,
                        detail=result.error or "",
                        tenant_id=job.tenant_id,
                    )
                except Exception:  # noqa: BLE001
                    logger.exception("device_gateway: audit log failed for job %s", job.job_id)

            await nc.publish(
                f"{JOBS_RESULT_SUBJECT_PREFIX}.{job.job_id}",
                result.model_dump_json().encode("utf-8"),
            )
        finally:
            db.close()


async def _handle_terminal_open(msg, terminal_semaphore: asyncio.Semaphore, nc) -> None:
    try:
        req = TerminalOpenRequest.model_validate_json(msg.data)
    except Exception as exc:  # noqa: BLE001 - malformed input, never crash the loop
        logger.warning("device_gateway: dropped unparseable terminal-open message: %s", exc)
        return

    db = SessionLocal()
    try:
        try:
            device, user = validator.validate_terminal_open(req, db, settings.DEVICE_JOB_SIGNING_KEY)
        except validator.JobRejected as exc:
            logger.warning("device_gateway: rejected terminal open %s: %s", req.session_id, exc)
            audit_service.record_event(
                db, actor=f"user:{req.requested_by}", action="terminal.open", result="rejected",
                device_hostname=req.device_id, detail=str(exc), tenant_id=req.tenant_id,
            )
            result = TerminalOpenResult(session_id=req.session_id, accepted=False, error=f"rejected: {exc}")
            await nc.publish(
                f"{TERMINAL_RESULT_SUBJECT_PREFIX}.{req.session_id}", result.model_dump_json().encode("utf-8")
            )
            return

        audit_service.record_event(
            db, actor=user.email, action="terminal.open", result="accepted",
            device_hostname=device.hostname, tenant_id=req.tenant_id,
        )
        result = TerminalOpenResult(session_id=req.session_id, accepted=True)
        await nc.publish(
            f"{TERMINAL_RESULT_SUBJECT_PREFIX}.{req.session_id}",
            result.model_dump_json().encode("utf-8"),
        )
        username = device.ssh_username or "admin"
        hostname, requested_by = device.hostname, req.requested_by
        user_email = user.email
    finally:
        db.close()  # run_session opens its own DB session internally (long-lived)

    async with terminal_semaphore:
        try:
            await terminal_executor.run_session(
                nc, req.session_id, device, username, requested_by,
                jit_elevation_id=req.jit_elevation_id,
            )
        finally:
            audit_db = SessionLocal()
            try:
                audit_service.record_event(
                    audit_db, actor=user_email, action="terminal.closed", result="success",
                    device_hostname=hostname, tenant_id=req.tenant_id,
                )
            finally:
                audit_db.close()


async def run() -> None:
    settings.validate_production_secrets() if hasattr(settings, "validate_production_secrets") else None

    nc = await nats.connect(servers=[settings.NATS_URL], name="netguard-device-gateway")
    initial_poll_limit = _read_poll_concurrency_limit()
    poll_semaphore = AdjustableSemaphore(initial_poll_limit or MAX_CONCURRENT_POLL_JOBS)
    exec_semaphore = asyncio.Semaphore(MAX_CONCURRENT_JOBS)
    terminal_semaphore = asyncio.Semaphore(MAX_CONCURRENT_TERMINALS)
    job_pool = ThreadPoolExecutor(
        max_workers=MAX_CONCURRENT_POLL_JOBS + MAX_CONCURRENT_JOBS,
        thread_name_prefix="gw-exec",
    )

    async def _cb(msg):
        # Fire-and-forget per message onto the bounded worker thread pool so
        # one slow device call never blocks the NATS event loop, terminal
        # WebSockets, or concurrent jobs across other devices.
        asyncio.create_task(_handle_message(msg, poll_semaphore, exec_semaphore, job_pool, nc))

    async def _terminal_cb(msg):
        asyncio.create_task(_handle_terminal_open(msg, terminal_semaphore, nc))

    sub = await nc.subscribe(JOBS_REQUEST_SUBJECT, queue="netguard-device-gateway", cb=_cb)
    terminal_sub = await nc.subscribe(
        TERMINAL_OPEN_SUBJECT, queue="netguard-device-gateway-terminal", cb=_terminal_cb
    )
    logger.info(
        "device_gateway: subscribed to %s and %s (polls=%d, exec=%d), awaiting jobs",
        JOBS_REQUEST_SUBJECT, TERMINAL_OPEN_SUBJECT, MAX_CONCURRENT_POLL_JOBS, MAX_CONCURRENT_JOBS,
    )

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)

    poll_settings_task = asyncio.create_task(_refresh_poll_concurrency(poll_semaphore, stop))
    gnmi_started = False
    try:
        if settings.GNMI_INPROCESS_STREAMING_ENABLED:
            from app.services.gnmi_service import start_gnmi_supervisor

            await start_gnmi_supervisor()
            gnmi_started = True
        await stop.wait()
    finally:
        logger.info("device_gateway: shutting down")
        if gnmi_started:
            from app.services.gnmi_service import stop_gnmi_supervisor

            await stop_gnmi_supervisor()
        poll_settings_task.cancel()
        try:
            await poll_settings_task
        except asyncio.CancelledError:
            pass
        await sub.unsubscribe()
        await terminal_sub.unsubscribe()
        await nc.drain()
        job_pool.shutdown(wait=False, cancel_futures=True)


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    asyncio.run(run())


if __name__ == "__main__":
    main()
