"""Alert service — create, acknowledge, resolve, and summarize alerts.

Centralises alert persistence so SNMP threshold breaches, inbound traps,
drift detections, and protocol failures all flow through a single path
that:
  1. Creates/persists the Alert row.
  2. Publishes a lightweight event on the Redis ALERTS_CHANNEL so every
     connected WebSocket (Alert Center, Dashboard) updates instantly.
"""
import uuid
from datetime import datetime, timezone

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models.alert import Alert, AlertSeverity, AlertSource
from app.services import (
    alert_correlation_service,
    alert_ignore_service,
    alert_snooze_service,
    event_bus,
    maintenance_window_service,
)


def _dispatch_notification(alert: Alert) -> None:
    """Fans an alert out to Slack/Teams/DB webhooks/ntfy/Web
    Push/in-app -- the single place that decides "did anything just
    change that a human should be told about", called from every path
    below instead of left to each of the ~10 raise_alert() call sites
    (trap_service, alert_rule_engine, metrics_service, reachability_service,
    drift_service, topology_service, anomaly_service, protocol_manager,
    syslog_service, tasks.py) to remember individually. Before this,
    most of those either never called notification_service.notify() at
    all, or only did on a narrow "severity == critical and is_new" gate
    copied ad hoc from alert_rule_engine -- so a new warning alert, or a
    critical alert that re-escalated from warning on a standing row,
    never published anywhere except the in-app Alert Center.

    Enqueues app.tasks.dispatch_alert_notification_task rather than
    calling notification_service.notify() in-line -- notify() makes
    several sequential blocking HTTP calls (Slack, Teams, SMTP,
    Telegram, every webhook, every push subscription, every syslog
    destination), and running that inline here meant a single slow or
    unreachable endpoint delayed every channel behind it *and* blocked
    whatever poll/request loop raised the alert from moving on to the
    next device -- so "immediately after the alert" could in practice
    be many seconds later. Enqueuing fires delivery the instant the
    alert is committed, off that call stack entirely.

    Deliberately imported locally (not at module level) to avoid an
    alert_service <-> tasks import cycle -- tasks.py already imports
    from app.services (which alert_service is part of).
    """
    from app.tasks import dispatch_alert_notification_task

    try:
        dispatch_alert_notification_task.delay(
            event=alert.category,
            message=alert.message,
            severity=alert.severity.value if hasattr(alert.severity, "value") else alert.severity,
            device_hostname=alert.device.hostname if alert.device_id and alert.device else None,
            tenant_id=str(alert.device.tenant_id) if alert.device_id and alert.device and alert.device.tenant_id else None,
            alert_id=str(alert.id),
        )
    except Exception:  # noqa: BLE001 -- notification delivery must never break alert creation
        pass


# ------------------------------------------------------------------
# Create
# ------------------------------------------------------------------
def create_alert(
    db: Session,
    *,
    device_id: uuid.UUID | None,
    severity: str | AlertSeverity,
    source: str | AlertSource,
    category: str,
    message: str,
) -> Alert:
    """Persist a new alert and publish a realtime event."""
    if isinstance(severity, str):
        severity = AlertSeverity(severity)
    if isinstance(source, str):
        source = AlertSource(source)

    window = maintenance_window_service.find_active_window(db, device_id)
    snooze = alert_snooze_service.find_active_snooze(db, device_id, category)
    ignore_rule = alert_ignore_service.find_matching_rule(db, device_id, category)

    alert = Alert(
        device_id=device_id,
        severity=severity,
        source=source,
        category=category,
        message=message,
        suppressed_by_window_id=window.id if window else None,
        muted_by_snooze_id=snooze.id if snooze else None,
        ignored_by_rule_id=ignore_rule.id if ignore_rule else None,
    )
    db.add(alert)
    db.commit()
    db.refresh(alert)

    # Suppressed, snoozed, and ignored alerts remain persisted for audit
    # history but don't fan out realtime or notification events.
    if window is None and snooze is None and ignore_rule is None:
        event_bus.publish_event(
            "alert_created",
            alert_id=str(alert.id),
            severity=severity.value,
            category=category,
            channel=event_bus.ALERTS_CHANNEL,
        )
        # Also nudge dashboard so the summary stat cards refresh.
        event_bus.publish_event("alert_created", alert_id=str(alert.id))
        _dispatch_notification(alert)

    return alert


# Severity ranks so raise_alert() can escalate (warning -> critical) a
# standing alert without ever silently de-escalating one (a momentarily
# better reading shouldn't hide a still-unresolved critical condition).
_SEVERITY_RANK = {AlertSeverity.INFO: 0, AlertSeverity.WARNING: 1, AlertSeverity.CRITICAL: 2}


# ------------------------------------------------------------------
# Raise (dedup-aware) -- the entry point poll/check/drift-scan code
# should actually call, instead of constructing Alert(...) directly.
# ------------------------------------------------------------------
def raise_alert(
    db: Session,
    *,
    device_id: uuid.UUID | None,
    severity: str | AlertSeverity,
    source: str | AlertSource,
    category: str,
    message: str,
) -> tuple[Alert, bool]:
    """Raises an alert for a device+category, updating a standing one in
    place instead of inserting a duplicate row every time the same
    condition is found again.

    Before this existed, every health poll / protocol failure / drift
    scan that found the same still-active problem (e.g. persistent high
    CPU) constructed a brand-new Alert row unconditionally -- so "Clear
    Alerts" appeared broken: the very next poll cycle would immediately
    recreate a fresh duplicate for a condition that hadn't actually gone
    away, making it look like clearing had no effect.

    Now: looks for an existing *unresolved* alert with the same
    device_id + category.
      - found: bumps `last_seen_at` and `occurrence_count`, refreshes the
        message, and escalates `severity` if the new reading is worse
        (never de-escalates). No new row, no new notification spam.
      - not found (first occurrence, or the previous one was already
        resolved/cleared): inserts a new Alert row, same as create_alert().

    Returns (alert, is_new_or_reopened) so callers can decide whether to
    fan out a Slack/Teams notification only on first occurrence rather
    than every single poll.
    """
    if isinstance(severity, str):
        severity = AlertSeverity(severity)
    if isinstance(source, str):
        source = AlertSource(source)

    now = datetime.now(timezone.utc)
    window = maintenance_window_service.find_active_window(db, device_id, now=now)
    snooze = alert_snooze_service.find_active_snooze(db, device_id, category, now=now)
    ignore_rule = alert_ignore_service.find_matching_rule(db, device_id, category)

    existing = (
        db.query(Alert)
        .filter(
            Alert.device_id == device_id,
            Alert.category == category,
            Alert.resolved == False,
        )
        .order_by(Alert.created_at.desc())
        .first()
    )

    if existing is not None:
        escalated = _SEVERITY_RANK[severity] > _SEVERITY_RANK[existing.severity]
        existing.message = message
        existing.last_seen_at = now
        existing.occurrence_count = (existing.occurrence_count or 1) + 1
        if escalated:
            existing.severity = severity
        # Attribute suppression the moment a window opens over an
        # already-standing alert too (don't require a brand new row to
        # pick it up), and clear it again once the window has passed --
        # so an alert that outlives its maintenance window naturally
        # reappears as active instead of staying silently suppressed.
        existing.suppressed_by_window_id = window.id if window else None
        # Same live-reattribution as the window check above: a snooze
        # created *after* this alert was already standing should mute it
        # immediately, and one that lapses should naturally stop hiding
        # it the next time this alert is touched.
        existing.muted_by_snooze_id = snooze.id if snooze else None
        existing.ignored_by_rule_id = ignore_rule.id if ignore_rule else None
        db.commit()
        db.refresh(existing)

        if window is None and snooze is None and ignore_rule is None:
            event_bus.publish_event(
                "alert_updated",
                alert_id=str(existing.id),
                severity=existing.severity.value,
                category=category,
                channel=event_bus.ALERTS_CHANNEL,
            )
            alert_correlation_service.correlate_downstream(db, existing)
            # A re-occurrence at the *same* severity doesn't re-notify
            # (that's the whole point of dedup -- a still-active problem
            # shouldn't re-page every poll cycle), but an escalation
            # (warning -> critical) is new information a human needs to
            # see even though the row itself isn't new.
            if escalated:
                _dispatch_notification(existing)
        return existing, False

    alert = Alert(
        device_id=device_id,
        severity=severity,
        source=source,
        category=category,
        message=message,
        last_seen_at=now,
        occurrence_count=1,
        suppressed_by_window_id=window.id if window else None,
        muted_by_snooze_id=snooze.id if snooze else None,
        ignored_by_rule_id=ignore_rule.id if ignore_rule else None,
    )
    db.add(alert)
    db.commit()
    db.refresh(alert)

    if window is None and snooze is None and ignore_rule is None:
        event_bus.publish_event(
            "alert_created",
            alert_id=str(alert.id),
            severity=severity.value,
            category=category,
            channel=event_bus.ALERTS_CHANNEL,
        )
        event_bus.publish_event("alert_created", alert_id=str(alert.id))
        _dispatch_notification(alert)

    if ignore_rule is None:
        alert_correlation_service.correlate_downstream(db, alert)

    return alert, True


# ------------------------------------------------------------------
# Auto-resolve (system-clears, not user-clears) -- the counterpart to
# raise_alert() for conditions that recover on their own between polls
# (an interface coming back up, a device answering ping again). Without
# this, a standing alert for a condition that genuinely cleared just sat
# in "Active Alerts" forever until a human clicked Resolve, which is
# misleading on a NOC dashboard that's supposed to reflect current state.
# ------------------------------------------------------------------
def auto_resolve(
    db: Session,
    *,
    device_id: uuid.UUID | None,
    category: str,
    note: str | None = None,
) -> Alert | None:
    """Resolves the standing unresolved alert (if any) for device_id +
    category, attributed to "system" rather than a human user. Returns
    the resolved Alert, or None if there was nothing active to clear.
    """
    existing = (
        db.query(Alert)
        .filter(
            Alert.device_id == device_id,
            Alert.category == category,
            Alert.resolved == False,
        )
        .order_by(Alert.created_at.desc())
        .first()
    )
    if existing is None:
        return None

    existing.resolved = True
    existing.resolved_at = datetime.now(timezone.utc)
    existing.resolved_by = "system"
    if note:
        existing.message = note
    if not existing.acknowledged:
        existing.acknowledged = True
        existing.acknowledged_by = "system"
    db.commit()
    db.refresh(existing)

    event_bus.publish_event(
        "alert_resolved",
        alert_id=str(existing.id),
        channel=event_bus.ALERTS_CHANNEL,
    )
    event_bus.publish_event("alert_resolved", alert_id=str(existing.id))

    alert_correlation_service.release_suppressed(db, existing)

    return existing


# ------------------------------------------------------------------
# Acknowledge
# ------------------------------------------------------------------
def acknowledge_alert(db: Session, alert_id: uuid.UUID, user_email: str) -> Alert:
    alert = db.get(Alert, alert_id)
    if alert is None:
        raise ValueError("Alert not found")
    alert.acknowledged = True
    alert.acknowledged_by = user_email
    db.commit()
    db.refresh(alert)

    event_bus.publish_event(
        "alert_acknowledged",
        alert_id=str(alert.id),
        channel=event_bus.ALERTS_CHANNEL,
    )
    return alert


# ------------------------------------------------------------------
# Escalate
# ------------------------------------------------------------------
def escalate_alert(db: Session, alert_id: uuid.UUID) -> Alert:
    alert = db.get(Alert, alert_id)
    if alert is None:
        raise ValueError("Alert not found")
    alert.escalated = True
    alert.escalation_count += 1
    now = datetime.now(timezone.utc)
    if not alert.escalated_at:
        alert.escalated_at = now
    alert.last_escalated_at = now
    db.commit()
    db.refresh(alert)

    event_bus.publish_event(
        "alert_escalated",
        alert_id=str(alert.id),
        channel=event_bus.ALERTS_CHANNEL,
    )
    return alert


# ------------------------------------------------------------------
# Resolve
# ------------------------------------------------------------------
def resolve_alert(db: Session, alert_id: uuid.UUID, user_email: str) -> Alert:
    alert = db.get(Alert, alert_id)
    if alert is None:
        raise ValueError("Alert not found")
    alert.resolved = True
    alert.resolved_at = datetime.now(timezone.utc)
    alert.resolved_by = user_email
    if not alert.acknowledged:
        alert.acknowledged = True
        alert.acknowledged_by = user_email
    db.commit()
    db.refresh(alert)

    event_bus.publish_event(
        "alert_resolved",
        alert_id=str(alert.id),
        channel=event_bus.ALERTS_CHANNEL,
    )
    event_bus.publish_event("alert_resolved", alert_id=str(alert.id))

    # If this was a root cause other alerts were suppressed under, they're
    # independent conditions again now that it's resolved.
    alert_correlation_service.release_suppressed(db, alert)

    return alert


# ------------------------------------------------------------------
# Purge (hard delete)
# ------------------------------------------------------------------
def purge_alerts(db: Session, *, device_id: uuid.UUID | None = None, only_active: bool = False) -> int:
    """Permanently remove alert rows -- backs the 'Clear Alerts' button when
    the operator wants them gone from the list entirely, not just marked
    resolved. Unlike clear_alerts(), this does not preserve an audit trail
    for the removed rows (they're deleted), so it's a distinct, explicit
    action from acknowledge/resolve.

    Returns the number of alerts deleted.
    """
    q = db.query(Alert)
    if device_id is not None:
        q = q.filter(Alert.device_id == device_id)
    if only_active:
        q = q.filter(Alert.resolved == False)

    alert_ids = [a.id for a in q.all()]
    if not alert_ids:
        return 0

    # Detach anything suppressed under one of the alerts being deleted so
    # it doesn't reference a root_cause_alert_id that no longer exists.
    db.query(Alert).filter(Alert.root_cause_alert_id.in_(alert_ids)).update(
        {"suppressed": False, "root_cause_alert_id": None}, synchronize_session=False
    )
    deleted = q.delete(synchronize_session=False)
    db.commit()

    event_bus.publish_event(
        "alerts_purged",
        count=deleted,
        device_id=str(device_id) if device_id else None,
        channel=event_bus.ALERTS_CHANNEL,
    )
    return deleted


# ------------------------------------------------------------------
# Clear (bulk resolve)
# ------------------------------------------------------------------
def clear_alerts(db: Session, user_email: str, *, device_id: uuid.UUID | None = None) -> int:
    """Resolve every currently-active (unresolved) alert in one shot --
    backs the 'Clear Alerts' button on the Alert Center / device Alerts
    tab. Alerts are resolved rather than hard-deleted so the audit trail
    (who cleared what, when) is preserved, same rationale as
    resolve_alert() above.

    Returns the number of alerts cleared.
    """
    q = db.query(Alert).filter(Alert.resolved == False)
    if device_id is not None:
        q = q.filter(Alert.device_id == device_id)

    now = datetime.now(timezone.utc)
    alert_ids = [a.id for a in q.all()]
    if not alert_ids:
        return 0

    q.update(
        {
            "resolved": True,
            "resolved_at": now,
            "resolved_by": user_email,
            "acknowledged": True,
            "acknowledged_by": func.coalesce(Alert.acknowledged_by, user_email),
        },
        synchronize_session=False,
    )
    db.commit()

    # Release anything suppressed under an alert that just got bulk-resolved.
    db.query(Alert).filter(Alert.root_cause_alert_id.in_(alert_ids)).update(
        {"suppressed": False, "root_cause_alert_id": None}, synchronize_session=False
    )
    db.commit()

    event_bus.publish_event(
        "alerts_cleared",
        count=len(alert_ids),
        device_id=str(device_id) if device_id else None,
        channel=event_bus.ALERTS_CHANNEL,
    )
    event_bus.publish_event("alerts_cleared", count=len(alert_ids))

    return len(alert_ids)


# ------------------------------------------------------------------
# Summary (for dashboard cards)
# ------------------------------------------------------------------
def get_alert_summary(db: Session) -> dict:
    """Returns counts of active (non-resolved) alerts grouped by severity."""
    base = db.query(Alert).filter(Alert.resolved == False, Alert.ignored_by_rule_id.is_(None))
    critical = base.filter(Alert.severity == AlertSeverity.CRITICAL).count()
    warning = base.filter(Alert.severity == AlertSeverity.WARNING).count()
    info = base.filter(Alert.severity == AlertSeverity.INFO).count()
    total_resolved = db.query(Alert).filter(Alert.resolved == True).count()

    return {
        "critical": critical,
        "warning": warning,
        "info": info,
        "active_total": critical + warning + info,
        "resolved": total_resolved,
    }
