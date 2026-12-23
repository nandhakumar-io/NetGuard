"""Permanent, reversible alert-ignore rules managed by network admins."""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy.orm import Session

from app.models.alert import Alert
from app.models.alert_ignore_rule import AlertIgnoreRule
from app.services import event_bus


def matches_category(rule: AlertIgnoreRule, category: str) -> bool:
    if rule.category == "Interface Down":
        if category != "Interface Down" and not category.startswith("Interface Down:"):
            return False
        if rule.interface_name:
            return category == f"Interface Down: {rule.interface_name}"
        return True
    return rule.category == category


def find_matching_rule(db: Session, device_id: uuid.UUID | None, category: str) -> AlertIgnoreRule | None:
    if device_id is None:
        return None
    rules = (
        db.query(AlertIgnoreRule)
        .filter(AlertIgnoreRule.device_id == device_id, AlertIgnoreRule.enabled.is_(True))
        .all()
    )
    rules.sort(key=lambda rule: rule.interface_name is None)
    return next((rule for rule in rules if matches_category(rule, category)), None)


def _refresh_active_alerts(db: Session, device_id: uuid.UUID) -> None:
    rules = (
        db.query(AlertIgnoreRule)
        .filter(AlertIgnoreRule.device_id == device_id, AlertIgnoreRule.enabled.is_(True))
        .all()
    )
    rules.sort(key=lambda rule: rule.interface_name is None)
    alerts = db.query(Alert).filter(Alert.device_id == device_id, Alert.resolved.is_(False)).all()
    changed_ids = []
    newly_ignored = []
    for alert in alerts:
        match = next((rule for rule in rules if matches_category(rule, alert.category)), None)
        rule_id = match.id if match else None
        if alert.ignored_by_rule_id != rule_id:
            alert.ignored_by_rule_id = rule_id
            changed_ids.append(str(alert.id))
            if rule_id is not None:
                newly_ignored.append(alert)
    db.commit()
    from app.services import alert_correlation_service

    for alert in newly_ignored:
        alert_correlation_service.release_suppressed(db, alert)
    for alert_id in changed_ids:
        event_bus.publish_event(
            "alert_updated",
            alert_id=alert_id,
            channel=event_bus.ALERTS_CHANNEL,
        )


def create_rule(
    db: Session,
    *,
    device_id: uuid.UUID,
    category: str,
    interface_name: str | None,
    reason: str,
    created_by: str,
) -> AlertIgnoreRule:
    active_rules = (
        db.query(AlertIgnoreRule)
        .filter(
            AlertIgnoreRule.device_id == device_id,
            AlertIgnoreRule.category == category,
            AlertIgnoreRule.interface_name == interface_name,
            AlertIgnoreRule.enabled.is_(True),
        )
        .all()
    )
    if active_rules:
        raise ValueError("An active ignore rule already exists for this device and alert scope.")

    rule = AlertIgnoreRule(
        device_id=device_id,
        category=category,
        interface_name=interface_name,
        reason=reason,
        created_by=created_by,
    )
    db.add(rule)
    db.commit()
    db.refresh(rule)
    _refresh_active_alerts(db, device_id)
    _invalidate_dashboard_cache()
    return rule


def disable_rule(db: Session, rule_id: uuid.UUID, *, disabled_by: str) -> AlertIgnoreRule | None:
    rule = db.get(AlertIgnoreRule, rule_id)
    if rule is None:
        return None
    if rule.enabled:
        rule.enabled = False
        rule.disabled_by = disabled_by
        rule.disabled_at = datetime.now(timezone.utc)
        db.commit()
        _refresh_active_alerts(db, rule.device_id)
        _invalidate_dashboard_cache()
    return rule


def _invalidate_dashboard_cache() -> None:
    try:
        from app.services import redis_cache

        redis_cache.invalidate_dashboard_summary_cache()
    except Exception:  # noqa: BLE001
        pass


def load_enabled_rules_by_device(db: Session) -> dict[uuid.UUID, list[AlertIgnoreRule]]:
    """Fetch all enabled ignore rules grouped by device_id in a single query."""
    rules_by_device: dict[uuid.UUID, list[AlertIgnoreRule]] = {}
    rows = db.query(AlertIgnoreRule).filter(AlertIgnoreRule.enabled.is_(True)).all()
    for rule in rows:
        rules_by_device.setdefault(rule.device_id, []).append(rule)
    return rules_by_device


def _matches_interface(rule: AlertIgnoreRule, if_descr: str | None) -> bool:
    if not rule.interface_name:
        return True
    if not if_descr:
        return False
    return rule.interface_name.strip().lower() == if_descr.strip().lower()


def is_interface_down_ignored(rules: list[AlertIgnoreRule], if_descr: str | None) -> bool:
    for rule in rules:
        cat = (rule.category or "").strip().lower()
        if cat in ("interface down", "down port", "degraded", "all") and _matches_interface(rule, if_descr):
            return True
    return False


def is_interface_flapping_ignored(rules: list[AlertIgnoreRule], if_descr: str | None) -> bool:
    for rule in rules:
        cat = (rule.category or "").strip().lower()
        if cat in ("interface flapping", "flapping", "interface down", "degraded", "all") and _matches_interface(rule, if_descr):
            return True
    return False


def is_unstable_ignored(rules: list[AlertIgnoreRule]) -> bool:
    for rule in rules:
        cat = (rule.category or "").strip().lower()
        if cat in ("device unstable", "unstable", "flapping", "degraded", "all") and not rule.interface_name:
            return True
    return False


def list_rules(db: Session, *, device_ids: list[uuid.UUID] | None = None) -> list[AlertIgnoreRule]:
    query = db.query(AlertIgnoreRule)
    if device_ids is not None:
        if not device_ids:
            return []
        query = query.filter(AlertIgnoreRule.device_id.in_(device_ids))
    return query.order_by(AlertIgnoreRule.enabled.desc(), AlertIgnoreRule.created_at.desc()).all()
