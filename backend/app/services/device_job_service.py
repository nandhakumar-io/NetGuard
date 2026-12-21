"""Publishes device-operation jobs to the Device Gateway over NATS and
waits for the result -- this is what API code should call INSTEAD OF
app.services.protocol_manager / netconf_service / deployment_engine
directly, for any code path that talks to a real network device.

Why this exists (Section 3 of the hardening spec): the API process must
not itself hold network-device connectivity or decrypt device
credentials. This module's job is narrow -- build a signed, short-lived,
declarative job envelope and hand it to NATS -- it never opens a socket
to a device and never touches a device credential.

Migration note: `terminal.py`'s interactive SSH/Telnet path has since
been migrated too -- it no longer imports asyncssh/telnetlib3 at all and
instead relays over `terminal.open`/`terminal.session.*` subjects to
app.device_gateway.terminal_executor (see that module and
app.schemas.terminal_job). It doesn't use this module's request/response
`submit_job` helper because a streaming session doesn't fit that shape,
but it follows the same pattern: sign a short-lived envelope, let the
Gateway independently re-validate and be the only process that resolves
a device credential or opens a device-facing socket.

Remaining known call sites that still reach `protocol_manager` /
`netconf_service` / `deployment_engine` directly from API/worker code
(as opposed to via a Gateway job) have not yet been audited as part of
this pass -- see the open item to trace whether they're dead code left
over from before the Gateway existed, or still-live paths that need the
same migration `submit_job` and Terminal both received.
"""
from __future__ import annotations

import asyncio
import json
import logging
import uuid
from datetime import datetime, timedelta, timezone

import nats

from app.core.config import settings
from app.schemas.device_job import (
    DeviceJobRequest,
    DeviceJobResult,
    DeviceOperation,
    sign,
)

logger = logging.getLogger("netguard.device_job_service")

JOBS_REQUEST_SUBJECT = "jobs.request"
JOBS_RESULT_SUBJECT_PREFIX = "jobs.result"  # + "." + job_id, so each waiter only hears its own result

DEFAULT_JOB_TTL_SECONDS = 120


def snmp_job_response_timeout_seconds() -> float:
    """Wait past the Gateway execution deadline before declaring an SNMP job unavailable."""
    return max(30.0, float(settings.DEVICE_GATEWAY_JOB_TIMEOUT_SECONDS) + 20.0)


class DeviceJobTimeoutError(Exception):
    pass


class DeviceJobFailedError(Exception):
    def __init__(self, error: str | None):
        self.error = error
        super().__init__(error or "device job failed")


_REAL_NATS_CONNECT = nats.connect
_LOOP_CLIENTS: dict[int, tuple[object, asyncio.Lock]] = {}


async def _acquire_nats_client(timeout_seconds: float, *, allow_pool: bool):
    """Return `(nc, should_close)` reusing a persistent connection per active
    event loop when possible, while preserving isolated connections for sync
    `asyncio.run()` bridges and mocked test environments.
    """
    if allow_pool and nats.connect is _REAL_NATS_CONNECT:
        loop = asyncio.get_running_loop()
        loop_id = id(loop)
        entry = _LOOP_CLIENTS.get(loop_id)
        if entry is None:
            entry = (None, asyncio.Lock())
            _LOOP_CLIENTS[loop_id] = entry
        nc, lock = entry
        if nc is not None and getattr(nc, "is_connected", False):
            return nc, False
        async with lock:
            nc, _ = _LOOP_CLIENTS.get(loop_id, (None, lock))
            if nc is not None and getattr(nc, "is_connected", False):
                return nc, False
            nc = await asyncio.wait_for(
                nats.connect(
                    servers=[settings.NATS_URL],
                    name="netguard-api-job-publisher",
                    user=settings.NATS_API_USER,
                    password=settings.NATS_API_PASSWORD,
                    connect_timeout=min(float(timeout_seconds), 3.0),
                    allow_reconnect=True,
                ),
                timeout=min(float(timeout_seconds), 4.0),
            )
            _LOOP_CLIENTS[loop_id] = (nc, lock)
            return nc, False

    nc = await asyncio.wait_for(
        nats.connect(
            servers=[settings.NATS_URL],
            name="netguard-api-job-publisher",
            user=settings.NATS_API_USER,
            password=settings.NATS_API_PASSWORD,
            connect_timeout=min(float(timeout_seconds), 3.0),
            allow_reconnect=False,
        ),
        timeout=min(float(timeout_seconds), 4.0),
    )
    return nc, True


async def submit_job(
    *,
    tenant_id: str,
    device_id: str,
    operation: DeviceOperation,
    params: dict,
    requested_by: str,
    change_request_id: str | None = None,
    approval_id: str | None = None,
    jit_elevation_id: str | None = None,
    ttl_seconds: int = DEFAULT_JOB_TTL_SECONDS,
    timeout_seconds: float = 30.0,
    _use_pool: bool = True,
) -> DeviceJobResult:
    """Builds, signs, and publishes a job; waits for the matching result
    on jobs.result.<job_id>. Raises DeviceJobTimeoutError if the Gateway
    never responds (down, network issue, or -- most importantly -- it
    rejected the job during independent validation and simply never ran
    it) and DeviceJobFailedError if the Gateway ran it and it failed.
    """
    job_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc)
    job = DeviceJobRequest(
        job_id=job_id,
        tenant_id=tenant_id,
        device_id=device_id,
        operation=operation,
        params=params,
        requested_by=requested_by,
        change_request_id=change_request_id,
        approval_id=approval_id,
        jit_elevation_id=jit_elevation_id,
        issued_at=now.isoformat(),
        expires_at=(now + timedelta(seconds=ttl_seconds)).isoformat(),
    )
    job = sign(job, settings.DEVICE_JOB_SIGNING_KEY)

    try:
        nc, should_close = await _acquire_nats_client(timeout_seconds, allow_pool=_use_pool)
    except Exception as exc:
        raise DeviceJobTimeoutError(
            f"Unable to connect to NATS broker for job {job_id} ({exc})"
        ) from exc
    try:
        result_subject = f"{JOBS_RESULT_SUBJECT_PREFIX}.{job_id}"
        sub = await nc.subscribe(result_subject)
        try:
            await nc.publish(JOBS_REQUEST_SUBJECT, job.model_dump_json().encode("utf-8"))
            try:
                msg = await sub.next_msg(timeout=timeout_seconds)
            except asyncio.TimeoutError as exc:
                raise DeviceJobTimeoutError(
                    f"Device Gateway did not respond to job {job_id} within {timeout_seconds}s "
                    "(job may have been rejected during independent validation, or the Gateway "
                    "is unavailable)"
                ) from exc
            result = DeviceJobResult(**json.loads(msg.data.decode("utf-8")))
        finally:
            with __import__("contextlib").suppress(Exception):
                await sub.unsubscribe()
    finally:
        if should_close:
            with __import__("contextlib").suppress(Exception):
                await nc.close()

    if not result.success:
        raise DeviceJobFailedError(result.error)
    return result


def submit_job_sync(**kwargs) -> DeviceJobResult:
    """Sync-context bridge to submit_job() for plain synchronous Celery tasks."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        pass  # good -- no loop running, safe to drive our own
    else:
        raise RuntimeError(
            "submit_job_sync() was called from inside a running event loop; "
            "await submit_job() directly instead of using the sync wrapper"
        )
    if submit_job is _REAL_SUBMIT_JOB:
        kwargs = {**kwargs, "_use_pool": False}
    return asyncio.run(submit_job(**kwargs))


_REAL_SUBMIT_JOB = submit_job
