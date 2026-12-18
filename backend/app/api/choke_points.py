"""FastAPI router for the Campus Network Choke-Point Monitor."""
from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.deps import get_current_user, get_tenant_scope, require_roles
from app.models.user import User, UserRole
from app.services import choke_point_service

router = APIRouter(prefix="/choke-points", tags=["choke-points"])


@router.get("")
def get_campus_choke_points(
    site: str | None = Query(default=None, description="Filter by campus building/site"),
    device_role: str | None = Query(default=None, description="Filter by device role substring (e.g. core, distribution, access)"),
    tag: str | None = Query(default=None, description="Filter by exact bottleneck identifier tag (e.g. UPLINK_SATURATION_CRITICAL)"),
    severity: str | None = Query(default=None, description="Filter by severity: critical | high | medium | healthy"),
    min_score: int = Query(default=0, ge=0, le=100),
    only_constrained: bool = Query(default=False, description="Omit healthy switches with zero bottleneck tags"),
    limit: int = Query(default=300, ge=1, le=1000),
    lookback_hours: int = Query(default=24, ge=1, le=168),
    refresh: bool = Query(default=False, description="Bypass 15s Redis cache and recompute live"),
    db: Session = Depends(get_db),
    _: User = Depends(get_current_user),
    tenant_id: uuid.UUID | None = Depends(get_tenant_scope),
):
    """Analyze the campus switch fabric in O(1) DB/TSDB round-trips and return
    ranked bottlenecked switches, constrained links, and exact identifier tags.
    """
    return choke_point_service.analyze_campus_choke_points(
        db,
        tenant_id=tenant_id,
        lookback_hours=lookback_hours,
        site=site,
        device_role=device_role,
        tag=tag,
        severity=severity,
        min_score=min_score,
        only_constrained=only_constrained,
        limit=limit,
        refresh=refresh,
    )


@router.get("/tags")
def list_bottleneck_tag_catalog(
    _: User = Depends(get_current_user),
):
    """Return the canonical catalog of exact bottleneck identifier tags,
    thresholds, severities, and recommended remediations.
    """
    return {
        "count": len(choke_point_service.BOTTLENECK_TAG_CATALOG),
        "tags": list(choke_point_service.BOTTLENECK_TAG_CATALOG.values()),
    }


@router.get("/summary")
def get_campus_choke_point_summary(
    lookback_hours: int = Query(default=24, ge=1, le=168),
    refresh: bool = Query(default=False),
    db: Session = Depends(get_db),
    _: User = Depends(get_current_user),
    tenant_id: uuid.UUID | None = Depends(get_tenant_scope),
):
    """Lightweight executive campus choke-point summary for NOC/dashboard cards."""
    report = choke_point_service.analyze_campus_choke_points(
        db,
        tenant_id=tenant_id,
        lookback_hours=lookback_hours,
        limit=10,
        refresh=refresh,
    )
    return {
        "generated_at": report["generated_at"],
        "analysis_ms": report["analysis_ms"],
        "cached": report["cached"],
        "lookback_hours": report["lookback_hours"],
        "summary": report["summary"],
        "top_switches": [s for s in report["switches"] if s["bottleneck_tags"]][:10],
        "top_links": report["choke_links"][:10],
    }


@router.get("/devices/{device_id}")
def get_device_choke_point_detail(
    device_id: uuid.UUID,
    lookback_hours: int = Query(default=24, ge=1, le=168),
    refresh: bool = Query(default=False),
    db: Session = Depends(get_db),
    _: User = Depends(get_current_user),
    tenant_id: uuid.UUID | None = Depends(get_tenant_scope),
):
    """Return detailed choke-point tags, affected ports, and remediations for one switch."""
    detail = choke_point_service.get_device_choke_point_detail(
        db,
        device_id,
        tenant_id=tenant_id,
        lookback_hours=lookback_hours,
        refresh=refresh,
    )
    if detail is None:
        raise HTTPException(status_code=404, detail="Device not found in campus inventory")
    return detail


@router.post("/sync-alerts")
def sync_choke_point_alerts(
    lookback_hours: int = Query(default=24, ge=1, le=168),
    min_score_to_alert: int = Query(default=40, ge=1, le=100),
    db: Session = Depends(get_db),
    _: User = Depends(require_roles(UserRole.NETWORK_ADMIN)),
    tenant_id: uuid.UUID | None = Depends(get_tenant_scope),
):
    """Materialize high/critical campus bottlenecks into NetGuard alerts and
    auto-resolve cleared choke-point alerts.
    """
    return choke_point_service.sync_choke_point_alerts(
        db,
        tenant_id=tenant_id,
        lookback_hours=lookback_hours,
        min_score_to_alert=min_score_to_alert,
    )
