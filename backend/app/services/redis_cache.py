"""Low-latency Redis cache & session state store for NetGuard.

Backs:
  1. Active / revoked session state (`netguard:session:<sid>`) so every
     authenticated API/WebSocket request validates session status in < 1 ms
     without hitting PostgreSQL `RefreshToken` on the hot path.
  2. Hot latest-metric snapshots (`netguard:vm:latest:<device_id>`) mirrored
     on VictoriaMetrics writes so `latest_device_metrics()` serves UI health
     checks without a PromQL `last_over_time(...[45d])` scan.
  3. Short-TTL read caches (`netguard:dashboard:summary`,
     `netguard:wireless:summary:<controller_id>`) invalidated on poll/mutation.

Fail-open with a 10s reconnect cooldown if Redis is unreachable so unit tests
and dev environments without Redis running suffer zero TCP connect stalls.
"""
from __future__ import annotations

import datetime
import json
import logging
import threading
import time
import uuid
from typing import Any

import redis

from app.core.config import settings

logger = logging.getLogger("netguard.redis_cache")

_SESSION_PREFIX = "netguard:session:"
_VM_LATEST_PREFIX = "netguard:vm:latest:"
_WIRELESS_SUMMARY_PREFIX = "netguard:wireless:summary:"
_DASHBOARD_SUMMARY_KEY = "netguard:dashboard:summary"
_CHOKE_POINT_PREFIX = "netguard:chokepoints:"

_COOLDOWN_SECONDS = 10.0
_LOCK = threading.Lock()
_POOL: redis.ConnectionPool | None = None
_CLIENT: redis.Redis | None = None
_DOWN_UNTIL: float = 0.0


def _get_client() -> redis.Redis | None:
    """Return a pooled Redis client, or None if Redis recently failed (cooldown)."""
    global _POOL, _CLIENT, _DOWN_UNTIL
    now = time.monotonic()
    if now < _DOWN_UNTIL:
        return None
    if _CLIENT is not None:
        return _CLIENT
    with _LOCK:
        if _CLIENT is None:
            _POOL = redis.ConnectionPool.from_url(
                settings.REDIS_URL,
                max_connections=32,
                decode_responses=True,
                socket_connect_timeout=0.5,
                socket_timeout=0.5,
            )
            _CLIENT = redis.Redis(connection_pool=_POOL)
        return _CLIENT


def _trip_cooldown(exc: Exception) -> None:
    global _DOWN_UNTIL
    _DOWN_UNTIL = time.monotonic() + _COOLDOWN_SECONDS
    logger.debug("redis_cache: Redis unavailable (%s); failing open for %.0fs", exc, _COOLDOWN_SECONDS)


def reset_client_state() -> None:
    """Clear pooled client and cooldown (used in tests)."""
    global _POOL, _CLIENT, _DOWN_UNTIL
    with _LOCK:
        _POOL = None
        _CLIENT = None
        _DOWN_UNTIL = 0.0


def get_json(key: str) -> Any | None:
    client = _get_client()
    if client is None:
        return None
    try:
        raw = client.get(key)
        if not raw:
            return None
        return json.loads(raw)
    except Exception as exc:  # noqa: BLE001
        _trip_cooldown(exc)
        return None


def set_json(key: str, value: Any, ttl_seconds: int) -> bool:
    if ttl_seconds <= 0:
        return False
    client = _get_client()
    if client is None:
        return False
    try:
        client.setex(key, ttl_seconds, json.dumps(value, default=str))
        return True
    except Exception as exc:  # noqa: BLE001
        _trip_cooldown(exc)
        return False


def delete(*keys: str) -> None:
    if not keys:
        return
    client = _get_client()
    if client is None:
        return
    try:
        client.delete(*keys)
    except Exception as exc:  # noqa: BLE001
        _trip_cooldown(exc)


def delete_prefix(prefix: str) -> None:
    client = _get_client()
    if client is None:
        return
    try:
        keys = list(client.scan_iter(f"{prefix}*", count=100))
        if keys:
            client.delete(*keys)
    except Exception as exc:  # noqa: BLE001
        _trip_cooldown(exc)


# ---------------------------------------------------------------------------
# 1. Low-Latency Session State Store (`netguard:session:<sid>`)
# ---------------------------------------------------------------------------

def mark_session_active(session_id: str, user_id: str, ttl_seconds: int | None = None) -> None:
    ttl = ttl_seconds or max(60, int(settings.ACCESS_TOKEN_EXPIRE_MINUTES) * 60)
    set_json(f"{_SESSION_PREFIX}{session_id}", {"status": "active", "user_id": user_id}, ttl)


def mark_session_revoked(session_id: str, ttl_seconds: int | None = None) -> None:
    ttl = ttl_seconds or max(60, int(settings.ACCESS_TOKEN_EXPIRE_MINUTES) * 60)
    set_json(f"{_SESSION_PREFIX}{session_id}", {"status": "revoked"}, ttl)


def is_session_active(session_id: str) -> bool | None:
    """Return True if cached active, False if cached revoked, None on miss/unavailable."""
    data = get_json(f"{_SESSION_PREFIX}{session_id}")
    if not isinstance(data, dict):
        return None
    status = data.get("status")
    if status == "active":
        return True
    if status == "revoked":
        return False
    return None


# ---------------------------------------------------------------------------
# 2. Latest Device Metric Snapshot Cache (`netguard:vm:latest:<device_id>`)
# ---------------------------------------------------------------------------

def cache_latest_device_metric(device_id: uuid.UUID | str, row: dict[str, Any], ttl_seconds: int = 300) -> None:
    payload = dict(row)
    payload["device_id"] = str(device_id)
    if isinstance(payload.get("id"), uuid.UUID):
        payload["id"] = str(payload["id"])
    polled_at = payload.get("polled_at")
    if isinstance(polled_at, datetime.datetime):
        if polled_at.tzinfo is None:
            polled_at = polled_at.replace(tzinfo=datetime.timezone.utc)
        payload["polled_at"] = polled_at.isoformat()
    set_json(f"{_VM_LATEST_PREFIX}{device_id}", payload, ttl_seconds)


def get_cached_device_metric(device_id: uuid.UUID | str) -> dict[str, Any] | None:
    data = get_json(f"{_VM_LATEST_PREFIX}{device_id}")
    if not isinstance(data, dict):
        return None
    try:
        out = dict(data)
        out["device_id"] = uuid.UUID(str(out.get("device_id") or device_id))
        if out.get("id"):
            out["id"] = uuid.UUID(str(out["id"]))
        if isinstance(out.get("polled_at"), str):
            dt = datetime.datetime.fromisoformat(out["polled_at"])
            out["polled_at"] = dt if dt.tzinfo else dt.replace(tzinfo=datetime.timezone.utc)
        return out
    except (ValueError, TypeError):
        return None


def invalidate_device_metric(device_id: uuid.UUID | str) -> None:
    delete(f"{_VM_LATEST_PREFIX}{device_id}")


# ---------------------------------------------------------------------------
# 3. Dashboard & Wireless Summary Short-TTL Caches
# ---------------------------------------------------------------------------

def get_wireless_summary_cache(controller_id: uuid.UUID | str) -> dict[str, Any] | None:
    data = get_json(f"{_WIRELESS_SUMMARY_PREFIX}{controller_id}")
    if not isinstance(data, dict):
        return None
    out = dict(data)
    if isinstance(out.get("polled_at"), str):
        try:
            dt = datetime.datetime.fromisoformat(out["polled_at"])
            out["polled_at"] = dt if dt.tzinfo else dt.replace(tzinfo=datetime.timezone.utc)
        except ValueError:
            pass
    return out


def set_wireless_summary_cache(controller_id: uuid.UUID | str, summary: dict[str, Any], ttl_seconds: int = 15) -> None:
    payload = dict(summary)
    if isinstance(payload.get("polled_at"), datetime.datetime):
        payload["polled_at"] = payload["polled_at"].isoformat()
    set_json(f"{_WIRELESS_SUMMARY_PREFIX}{controller_id}", payload, ttl_seconds)


def invalidate_wireless_summary_cache(controller_id: uuid.UUID | str) -> None:
    delete(f"{_WIRELESS_SUMMARY_PREFIX}{controller_id}")


def get_dashboard_summary_cache() -> dict[str, Any] | None:
    data = get_json(_DASHBOARD_SUMMARY_KEY)
    return data if isinstance(data, dict) else None


def set_dashboard_summary_cache(summary: dict[str, Any], ttl_seconds: int = 10) -> None:
    set_json(_DASHBOARD_SUMMARY_KEY, summary, ttl_seconds)


def invalidate_dashboard_summary_cache() -> None:
    delete(_DASHBOARD_SUMMARY_KEY)


def get_chokepoint_cache(cache_key: str) -> dict[str, Any] | None:
    data = get_json(f"{_CHOKE_POINT_PREFIX}{cache_key}")
    return data if isinstance(data, dict) else None


def set_chokepoint_cache(cache_key: str, payload: dict[str, Any], ttl_seconds: int = 15) -> None:
    set_json(f"{_CHOKE_POINT_PREFIX}{cache_key}", payload, ttl_seconds)


def invalidate_chokepoint_cache(cache_key: str | None = None) -> None:
    if cache_key is None:
        delete_prefix(_CHOKE_POINT_PREFIX)
    else:
        delete(f"{_CHOKE_POINT_PREFIX}{cache_key}")


def acquire_inflight_lock(lock_name: str, ttl_seconds: int = 60) -> bool:
    """Acquire a short-lived distributed dedup lock (NX + EX) so overlapping
    beat sweeps never queue duplicate poll/monitor tasks for the same device.

    Fail-open: if Redis is unreachable/disabled, returns True so scheduling
    falls back gracefully instead of stalling fleet polling.
    """
    client = _get_client()
    if client is None:
        return True
    try:
        acquired = client.set(
            f"netguard:lock:{lock_name}",
            "1",
            nx=True,
            ex=max(1, int(ttl_seconds)),
        )
        return bool(acquired)
    except Exception as exc:  # noqa: BLE001
        _trip_cooldown(exc)
        return True


def release_inflight_lock(lock_name: str) -> None:
    """Release an in-flight dedup lock early when the task completes."""
    delete(f"netguard:lock:{lock_name}")


