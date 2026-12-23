"""Alert API endpoints + realtime WebSocket.

REST:
  GET    /alerts           — filtered list (severity, source, status, device_id)
  GET    /alerts/summary   — counts by severity for dashboard stat cards
  GET    /alerts/{id}      — single alert
  PATCH  /alerts/{id}/acknowledge
  PATCH  /alerts/{id}/resolve
  POST   /alerts/clear      — bulk-resolve (kept for audit trail)
  DELETE /alerts/clear      — bulk hard-delete (removes rows entirely)

WebSocket:
  WS     /alerts/ws        — pushes every alert event in realtime
"""
import asyncio
import contextlib
import uuid

from fastapi import (
    APIRouter,
    Depends,
    Header,
    HTTPException,
    Query,
    WebSocket,
    WebSocketDisconnect,
)
from sqlalchemy import desc
from sqlalchemy.orm import Session

from app.core.database import SessionLocal, get_db
from app.core.deps import (
    get_current_user,
    get_current_user_ws,
    get_push_action_user,
    get_tenant_scope,
)
from app.models.alert import Alert, AlertSeverity, AlertSource
from app.models.device import Device
from app.models.tenant import Tenant
from app.models.user import User
from app.schemas.alert import AlertRead, AlertSummary
from app.schemas.alert_runbook import RunbookRef
from app.services import alert_runbook, alert_service, alert_snooze_service, event_bus

router = APIRouter(prefix="/alerts", tags=["alerts"])

HEARTBEAT_INTERVAL_SECONDS = 30


# ------------------------------------------------------------------
# REST
# ------------------------------------------------------------------
@router.get("", response_model=list[AlertRead])
def list_alerts(
    severity: str | None = None,
    source: str | None = None,
    status: str | None = Query(None, description="active | acknowledged | resolved"),
    device_id: uuid.UUID | None = None,
    suppressed: bool | None = Query(
        None, description="Filter by topology-correlation suppression: true=only impacted, false=only root-cause/standalone"
    ),
    in_maintenance: bool | None = Query(
        None,
        description="Filter by maintenance-window suppression: true=only alerts raised during a maintenance window, "
        "false=only alerts not covered by one. Omit to include both.",
    ),
    muted: bool | None = Query(
        None,
        description="Filter by an active (non-expired) snooze: true=only currently-muted alerts, "
        "false=only alerts with no active mute. Omit to include both.",
    ),
    ignored: bool | None = Query(
        None,
        description="Filter by permanent admin ignore rules: true=ignored alerts, false=alerts not ignored.",
    ),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    _: User = Depends(get_current_user),
    tenant_id=Depends(get_tenant_scope),
):
    q = db.query(Alert)
    # Alert has no tenant_id of its own -- scoped via its device, same as
    # the tenant-board rollup (app.api.tenant_board). None (MSP staff)
    # means unfiltered, matching get_tenant_scope's contract.
    if tenant_id is not None:
        q = q.join(Device, Device.id == Alert.device_id).filter(Device.tenant_id == tenant_id)
    if severity:
        q = q.filter(Alert.severity == AlertSeverity(severity))
    if source:
        q = q.filter(Alert.source == AlertSource(source))
    if suppressed is not None:
        q = q.filter(Alert.suppressed == suppressed)
    if in_maintenance is not None:
        if in_maintenance:
            q = q.filter(Alert.suppressed_by_window_id.isnot(None))
        else:
            q = q.filter(Alert.suppressed_by_window_id.is_(None))
    if status == "active":
        q = q.filter(Alert.resolved == False)
    elif status == "acknowledged":
        q = q.filter(Alert.acknowledged == True, Alert.resolved == False)
    elif status == "resolved":
        q = q.filter(Alert.resolved == True)
    if device_id:
        q = q.filter(Alert.device_id == device_id)
    if ignored is not None:
        q = q.filter(Alert.ignored_by_rule_id.isnot(None) if ignored else Alert.ignored_by_rule_id.is_(None))
    from sqlalchemy import case

    category_priority = case(
        (Alert.category.in_(("Device Unreachable", "Device Down", "Power Failure")), 0),
        (Alert.category.ilike("%Backup Failed%"), 1),
        (Alert.category.ilike("%Drift%"), 2),
        else_=3,
    )
    severity_priority = case(
        (Alert.severity == AlertSeverity.CRITICAL, 0),
        (Alert.severity == AlertSeverity.WARNING, 1),
        else_=2,
    )
    results = (
        q.order_by(category_priority, severity_priority, desc(Alert.created_at))
        .offset(offset)
        .limit(limit)
        .all()
    )

    # muted_until is computed (not trusted straight off the possibly-
    # stale muted_by_snooze_id FK -- see AlertRead.muted_until's
    # docstring), so it's attached here rather than left to the ORM ->
    # Pydantic conversion, and the `muted` filter (which needs the same
    # "is this snooze still actually active" check) is applied after.
    mute_map = alert_snooze_service.active_mute_map(db, results)
    runbook_map = alert_runbook.resolve_runbook_map(db, results)

    tenant_name_map = {}
    if not tenant_id and results:
        dev_ids = {a.device_id for a in results if a.device_id}
        devs = db.query(Device.id, Device.tenant_id).filter(Device.id.in_(dev_ids)).all() if dev_ids else []
        tenant_names = {t.id: t.name for t in db.query(Tenant).all()}
        device_tenant_map = {d.id: tenant_names.get(d.tenant_id) for d in devs}
        tenant_name_map = {a.id: device_tenant_map.get(a.device_id) for a in results}

    read_results = []
    for alert in results:
        obj = AlertRead.model_validate(alert)
        obj.muted_until = mute_map.get(alert.id)
        if runbook := runbook_map.get(alert.id):
            obj.runbook = RunbookRef(title=runbook.title, url=runbook.url)
        obj.tenant_name = tenant_name_map.get(alert.id)
        if muted is not None and (obj.muted_until is not None) != muted:
            continue
        read_results.append(obj)
    return read_results


@router.get("/summary", response_model=AlertSummary)
def get_summary(db: Session = Depends(get_db), _: User = Depends(get_current_user)):
    return alert_service.get_alert_summary(db)


@router.get("/correlated-groups")
def list_correlated_groups(db: Session = Depends(get_db), _: User = Depends(get_current_user)):
    """Alert Correlation UI: groups every active root-cause alert
    (app.services.alert_correlation_service) with the alerts it has
    suppressed, so the frontend can render "these 12 alerts are one root
    cause" instead of listing every suppressed alert as an independent,
    equally-urgent row. Only returns groups with at least one currently
    -suppressed (still-active) dependent -- a root cause alert with no
    live dependents left (all resolved) isn't a "storm" anymore.
    """
    suppressed = (
        db.query(Alert)
        .filter(
            Alert.suppressed == True,
            Alert.resolved == False,
            Alert.root_cause_alert_id.isnot(None),
            Alert.ignored_by_rule_id.is_(None),
        )
        .all()
    )
    if not suppressed:
        return []

    root_ids = {a.root_cause_alert_id for a in suppressed}
    roots = {r.id: r for r in db.query(Alert).filter(Alert.id.in_(root_ids)).all()}

    grouped: dict[uuid.UUID, list[Alert]] = {}
    for alert in suppressed:
        grouped.setdefault(alert.root_cause_alert_id, []).append(alert)

    groups = []
    for root_id, dependents in grouped.items():
        root = roots.get(root_id)
        if not root:
            continue
        groups.append(
            {
                "root_cause_alert": AlertRead.model_validate(root),
                "suppressed_alerts": [AlertRead.model_validate(a) for a in dependents],
                "total_alert_count": len(dependents) + 1,
            }
        )
    groups.sort(key=lambda g: g["total_alert_count"], reverse=True)
    return groups


@router.get("/{alert_id}", response_model=AlertRead)
def get_alert(alert_id: uuid.UUID, db: Session = Depends(get_db), _: User = Depends(get_current_user)):
    alert = db.get(Alert, alert_id)
    if not alert:
        raise HTTPException(status_code=404, detail="Alert not found")
    obj = AlertRead.model_validate(alert)
    obj.muted_until = alert_snooze_service.active_mute_map(db, [alert]).get(alert.id)
    if runbook := alert_runbook.resolve_runbook_map(db, [alert]).get(alert.id):
        obj.runbook = RunbookRef(title=runbook.title, url=runbook.url)
    return obj


@router.patch("/{alert_id}/acknowledge", response_model=AlertRead)
def acknowledge(alert_id: uuid.UUID, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    try:
        return alert_service.acknowledge_alert(db, alert_id, user.email)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.patch("/{alert_id}/escalate", response_model=AlertRead)
def escalate(alert_id: uuid.UUID, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    try:
        return alert_service.escalate_alert(db, alert_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.patch("/{alert_id}/resolve", response_model=AlertRead)
def resolve(alert_id: uuid.UUID, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    try:
        return alert_service.resolve_alert(db, alert_id, user.email)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.post("/{alert_id}/actions/{action}", response_model=AlertRead, summary="Execute an alert action via a scoped push-notification token")
def execute_push_action(
    alert_id: uuid.UUID,
    action: str,
    authorization: str | None = Header(None),
    db: Session = Depends(get_db),
):
    """Called directly by a tap on a mobile push notification's action
    button (ntfy `http` action, see push_service._ntfy_actions_header) --
    NOT by the web UI, which keeps using the authenticated
    /acknowledge, /escalate, /resolve endpoints above via a real login
    session.

    Auth here is a short-lived push_action bearer token minted per
    button per alert (see security.create_push_action_token), not a
    normal login token -- so tapping "Acknowledge" on a phone's lock
    screen resolves and applies the action in one HTTP call with no
    app to open and no session to hold, while the token itself can
    never do anything beyond that one action on that one alert.
    """
    if action not in ("acknowledge", "escalate", "resolve"):
        raise HTTPException(status_code=404, detail="Unknown action")
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Missing bearer token", headers={"WWW-Authenticate": "Bearer"})
    token = authorization.split(" ", 1)[1].strip()
    user = get_push_action_user(alert_id, action, token, db)
    try:
        if action == "acknowledge":
            return alert_service.acknowledge_alert(db, alert_id, user.email)
        if action == "escalate":
            return alert_service.escalate_alert(db, alert_id)
        return alert_service.resolve_alert(db, alert_id, user.email)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.post("/clear")
def clear_alerts(
    device_id: uuid.UUID | None = Query(None, description="Only clear alerts for this device; omit to clear everything"),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Resolve every currently-active alert in one call (the 'Clear
    Alerts' button on the Alert Center / device Alerts tab). Alerts are
    resolved, not deleted, so they still show up under the 'resolved'
    filter and in the audit trail.
    """
    cleared = alert_service.clear_alerts(db, user.email, device_id=device_id)
    return {"cleared": cleared}


@router.delete("/clear")
def purge_alerts(
    device_id: uuid.UUID | None = Query(None, description="Only delete alerts for this device; omit to delete everything"),
    only_active: bool = Query(
        False, description="If true, only delete unresolved alerts; if false (default), delete every matching alert including resolved history"
    ),
    db: Session = Depends(get_db),
    _user: User = Depends(get_current_user),
):
    """Permanently remove alerts (the 'Clear Alerts' button on the Alert
    Center / device Alerts tab) instead of just marking them resolved.
    Rows are deleted outright, so cleared alerts no longer appear anywhere
    -- including the 'resolved' filter -- unlike POST /alerts/clear.
    """
    purged = alert_service.purge_alerts(db, device_id=device_id, only_active=only_active)
    return {"purged": purged}


# ------------------------------------------------------------------
# WebSocket — realtime alert event stream
# ------------------------------------------------------------------
def _serialize_recent(db: Session, n: int = 10) -> list[dict]:
    """Return the N most recent alerts as dicts for the initial WS push."""
    rows = (
        db.query(Alert)
        .filter(Alert.ignored_by_rule_id.is_(None))
        .order_by(desc(Alert.created_at))
        .limit(n)
        .all()
    )
    result = []
    for a in rows:
        result.append({
            "id": str(a.id),
            "device_id": str(a.device_id) if a.device_id else None,
            "severity": a.severity.value if a.severity else "info",
            "source": a.source.value if a.source else "health_poll",
            "category": a.category,
            "message": a.message,
            "acknowledged": a.acknowledged,
            "acknowledged_by": a.acknowledged_by,
            "resolved": a.resolved,
            "resolved_at": a.resolved_at.isoformat() if a.resolved_at else None,
            "resolved_by": a.resolved_by,
            "last_seen_at": a.last_seen_at.isoformat() if a.last_seen_at else None,
            "occurrence_count": a.occurrence_count,
            "root_cause_alert_id": str(a.root_cause_alert_id) if a.root_cause_alert_id else None,
            "suppressed": a.suppressed,
            "created_at": a.created_at.isoformat() if a.created_at else None,
        })
    return result


async def _heartbeat_loop(websocket: WebSocket):
    while True:
        await asyncio.sleep(HEARTBEAT_INTERVAL_SECONDS)
        try:
            await websocket.send_json({"type": "heartbeat"})
        except Exception:
            break


@router.websocket("/ws")
async def alerts_ws(websocket: WebSocket, token: str = Query("")):
    # Was accepting every connection unauthenticated -- see
    # app.api.dashboard.dashboard_ws for the same fix and why.
    db = SessionLocal()
    try:
        user = get_current_user_ws(token, db)
    finally:
        db.close()
    if not user:
        await websocket.close(code=1008)  # Policy Violation
        return

    await websocket.accept()

    # Initial snapshot of recent alerts
    db = SessionLocal()
    try:
        recent = _serialize_recent(db)
        await websocket.send_json({"type": "initial", "alerts": recent})
    finally:
        db.close()

    redis_client = event_bus.get_async_client()
    pubsub = redis_client.pubsub()
    await pubsub.subscribe(event_bus.ALERTS_CHANNEL)

    heartbeat_task = asyncio.create_task(_heartbeat_loop(websocket))

    try:
        while True:
            message = await pubsub.get_message(ignore_subscribe_messages=True, timeout=None)
            if message is None:
                continue
            # On any alert event, push refreshed recent alerts
            db = SessionLocal()
            try:
                recent = _serialize_recent(db)
                await websocket.send_json({"type": "update", "alerts": recent})
            finally:
                db.close()
    except WebSocketDisconnect:
        pass
    finally:
        heartbeat_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat_task
        await pubsub.unsubscribe(event_bus.ALERTS_CHANNEL)
        await pubsub.close()
        await redis_client.close()
