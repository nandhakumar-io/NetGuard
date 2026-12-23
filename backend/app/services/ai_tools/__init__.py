"""Read-only, tenant-scoped AI Orchestrator tool registry.

Organizes NetGuard's operational data into the four architectural tool modules:
  1. monitoring         - Device health, interfaces, CPU, RAM, latency, packet loss
  2. topology           - Links, paths, dependencies, chokepoints
  3. event_intelligence - Alerts, traps, logs, event correlation
  4. analytics          - Trends, baselines, anomaly detection
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any, Callable

from sqlalchemy.orm import Session

ToolFn = Callable[[Session, dict[str, Any], uuid.UUID | None], "ToolResult"]


@dataclass
class ToolResult:
    tool_name: str
    category: str
    summary: str
    data: dict[str, Any] = field(default_factory=dict)
    sources: list[dict[str, Any]] = field(default_factory=list)
    ok: bool = True
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "tool_name": self.tool_name,
            "category": self.category,
            "summary": self.summary,
            "data": self.data,
            "sources": self.sources,
            "ok": self.ok,
            "error": self.error,
        }


@dataclass(frozen=True)
class ToolSpec:
    name: str
    category: str  # monitoring | topology | event_intelligence | analytics
    description: str
    keywords: tuple[str, ...]
    fn: ToolFn

    def to_metadata(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "category": self.category,
            "description": self.description,
            "keywords": list(self.keywords),
        }


from app.services.ai_tools import (  # noqa: E402
    analytics,
    event_intelligence,
    monitoring,
    topology,
)

TOOL_REGISTRY: dict[str, ToolSpec] = {
    spec.name: spec
    for spec in (
        *monitoring.TOOLS,
        *topology.TOOLS,
        *event_intelligence.TOOLS,
        *analytics.TOOLS,
    )
}

CATEGORIES: tuple[str, ...] = (
    "monitoring",
    "topology",
    "event_intelligence",
    "analytics",
)


def list_tools() -> list[dict[str, Any]]:
    return [spec.to_metadata() for spec in TOOL_REGISTRY.values()]


def get_tools_by_category() -> dict[str, list[dict[str, Any]]]:
    grouped: dict[str, list[dict[str, Any]]] = {cat: [] for cat in CATEGORIES}
    for spec in TOOL_REGISTRY.values():
        grouped.setdefault(spec.category, []).append(spec.to_metadata())
    return grouped


from app.services.ai_tools import safety  # noqa: E402


def execute_tool(
    name: str,
    db: Session,
    params: dict[str, Any],
    tenant_id: uuid.UUID | None = None,
) -> ToolResult:
    spec = TOOL_REGISTRY.get(name)
    if spec is None:
        return ToolResult(
            tool_name=name,
            category="unknown",
            summary=f"Unknown tool '{name}'.",
            ok=False,
            error=f"Tool '{name}' is not registered.",
        )
    ro_db = db if isinstance(db, safety.ReadOnlySession) or db is None else safety.ReadOnlySession(db)
    try:
        res = spec.fn(ro_db, params or {}, tenant_id)  # type: ignore[arg-type]
        return ToolResult(
            tool_name=res.tool_name,
            category=res.category,
            summary=safety.redact_value(res.summary),
            data=safety.redact_payload(res.data or {}),
            sources=[safety.redact_payload(s) for s in (res.sources or [])],
            ok=res.ok,
            error=safety.redact_value(res.error) if res.error else None,
        )
    except safety.ReadOnlyViolationError as exc:
        return ToolResult(
            tool_name=spec.name,
            category=spec.category,
            summary=f"Blocked non-read-only operation in tool '{spec.name}'.",
            ok=False,
            error=str(exc),
        )
    except Exception as exc:  # noqa: BLE001
        return ToolResult(
            tool_name=spec.name,
            category=spec.category,
            summary=f"Tool '{spec.name}' encountered an error: {exc}",
            ok=False,
            error=str(exc),
        )
