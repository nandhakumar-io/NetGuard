"""NetGuard AI Gateway: authentication handoff, request routing, rate limiting, and bounded queue."""
from __future__ import annotations

import threading
import time
import uuid
from collections import defaultdict, deque
from contextlib import contextmanager
from typing import Any, Generator

from sqlalchemy.orm import Session

from app.core.config import settings
from app.services import ai_orchestrator
from app.services.ai_tools import get_tools_by_category, list_tools
from app.services.ai_tools.safety import (
    PromptInjectionBlockedError,
    sanitize_history,
    sanitize_user_prompt,
)


class RateLimitExceededError(Exception):
    def __init__(self, retry_after_seconds: int, limit_per_min: int):
        super().__init__(f"Rate limit exceeded ({limit_per_min} requests/minute). Retry in {retry_after_seconds}s.")
        self.retry_after_seconds = retry_after_seconds
        self.limit_per_min = limit_per_min


class QueueFullError(Exception):
    def __init__(self, max_queue_size: int):
        super().__init__(f"AI Gateway queue is full (max {max_queue_size} queued requests). Please retry shortly.")
        self.max_queue_size = max_queue_size


class QueueTimeoutError(Exception):
    def __init__(self, timeout_seconds: float):
        super().__init__(f"Timed out waiting in the AI Gateway queue after {timeout_seconds:.1f}s.")
        self.timeout_seconds = timeout_seconds


class _SlidingWindowRateLimiter:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._buckets: dict[str, deque[float]] = defaultdict(deque)

    def check_and_record(self, key: str, limit_per_min: int) -> None:
        now = time.monotonic()
        window = 60.0
        with self._lock:
            dq = self._buckets[key]
            while dq and now - dq[0] >= window:
                dq.popleft()
            if len(dq) >= limit_per_min:
                retry_after = max(1, int(window - (now - dq[0])) + 1)
                raise RateLimitExceededError(retry_after_seconds=retry_after, limit_per_min=limit_per_min)
            dq.append(now)

    def reset(self) -> None:
        with self._lock:
            self._buckets.clear()


class _BoundedRequestQueue:
    """Thread-safe bounded concurrency + waiting queue for LLM orchestration."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._in_flight = 0
        self._queued = 0
        self._completed = 0
        self._failed = 0
        self._rejected_queue_full = 0
        self._rejected_timeout = 0
        self._rejected_rate_limit = 0
        self._total_latency_ms = 0.0

    @contextmanager
    def slot(self, *, max_concurrency: int, max_queue_size: int, timeout_seconds: float) -> Generator[float, None, None]:
        t_enter = time.monotonic()
        with self._cond:
            if self._in_flight >= max_concurrency:
                if self._queued >= max_queue_size:
                    self._rejected_queue_full += 1
                    raise QueueFullError(max_queue_size)
                self._queued += 1
                deadline = t_enter + timeout_seconds
                try:
                    while self._in_flight >= max_concurrency:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            self._rejected_timeout += 1
                            raise QueueTimeoutError(timeout_seconds)
                        self._cond.wait(timeout=remaining)
                finally:
                    self._queued -= 1
            self._in_flight += 1

        wait_ms = round((time.monotonic() - t_enter) * 1000, 1)
        t_exec = time.monotonic()
        try:
            yield wait_ms
        except Exception:
            with self._cond:
                self._failed += 1
            raise
        else:
            with self._cond:
                self._completed += 1
                self._total_latency_ms += (time.monotonic() - t_exec) * 1000
        finally:
            with self._cond:
                self._in_flight -= 1
                self._cond.notify()

    def record_rate_limit_rejection(self) -> None:
        with self._lock:
            self._rejected_rate_limit += 1

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            avg_latency = (
                round(self._total_latency_ms / self._completed, 1) if self._completed > 0 else 0.0
            )
            return {
                "in_flight": self._in_flight,
                "queued": self._queued,
                "completed": self._completed,
                "failed": self._failed,
                "rejected_rate_limit": self._rejected_rate_limit,
                "rejected_queue_full": self._rejected_queue_full,
                "rejected_timeout": self._rejected_timeout,
                "avg_latency_ms": avg_latency,
            }

    def reset(self) -> None:
        with self._lock:
            self._completed = 0
            self._failed = 0
            self._rejected_queue_full = 0
            self._rejected_timeout = 0
            self._rejected_rate_limit = 0
            self._total_latency_ms = 0.0


_rate_limiter = _SlidingWindowRateLimiter()
_queue = _BoundedRequestQueue()


def reset_gateway_state() -> None:
    """Reset in-memory rate limiter and queue counters (primarily for tests)."""
    _rate_limiter.reset()
    _queue.reset()


def get_gateway_metrics() -> dict[str, Any]:
    return {
        "enabled": bool(settings.AI_GATEWAY_ENABLED),
        "rate_limit_per_min": int(settings.AI_GATEWAY_RATE_LIMIT_PER_MIN),
        "max_concurrency": int(settings.AI_GATEWAY_MAX_CONCURRENCY),
        "max_queue_size": int(settings.AI_GATEWAY_MAX_QUEUE_SIZE),
        "queue_timeout_seconds": float(settings.AI_GATEWAY_QUEUE_TIMEOUT_SECONDS),
        "queue": _queue.snapshot(),
    }


def get_gateway_status() -> dict[str, Any]:
    orchestrator = ai_orchestrator.get_orchestrator_info()
    return {
        "enabled": bool(settings.AI_GATEWAY_ENABLED),
        "llm_ready": True,
        "provider": orchestrator["active_provider"],
        "model": orchestrator["active_model"],
        "base_url": orchestrator["active_base_url"],
        "note": (
            f"AI Gateway active → {orchestrator['engine']} orchestrator "
            f"({orchestrator['active_model']} via {orchestrator['runtime']})"
        ),
        "gateway": get_gateway_metrics(),
        "orchestrator": orchestrator,
        "tool_categories": {cat: len(items) for cat, items in get_tools_by_category().items()},
    }


def get_tool_catalog() -> dict[str, Any]:
    return {
        "tools": list_tools(),
        "by_category": get_tools_by_category(),
    }


def route_chat_request(
    db: Session,
    *,
    user_key: str,
    question: str,
    history: list[dict[str, str]] | None = None,
    tenant_id: uuid.UUID | None = None,
    device_id: uuid.UUID | None = None,
    max_sources: int | None = None,
) -> dict[str, Any]:
    limit = max(1, int(settings.AI_GATEWAY_RATE_LIMIT_PER_MIN or 30))
    try:
        _rate_limiter.check_and_record(user_key, limit)
    except RateLimitExceededError:
        _queue.record_rate_limit_rejection()
        raise

    safe_question = sanitize_user_prompt(question)
    safe_history = sanitize_history(history)

    max_conc = max(1, int(settings.AI_GATEWAY_MAX_CONCURRENCY or 4))
    max_q = max(0, int(settings.AI_GATEWAY_MAX_QUEUE_SIZE or 16))
    timeout = max(1.0, float(settings.AI_GATEWAY_QUEUE_TIMEOUT_SECONDS or 30.0))

    with _queue.slot(max_concurrency=max_conc, max_queue_size=max_q, timeout_seconds=timeout) as wait_ms:
        result = ai_orchestrator.orchestrate_query(
            db,
            safe_question,
            history=safe_history,
            tenant_id=tenant_id,
            device_id=device_id,
            max_sources=max_sources,
        )

    result["gateway"] = {
        "queue_wait_ms": wait_ms,
        "rate_limit_per_min": limit,
        "max_concurrency": max_conc,
    }
    return result
