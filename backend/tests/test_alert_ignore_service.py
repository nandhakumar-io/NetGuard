import uuid
from unittest.mock import MagicMock

from sqlalchemy.orm import Session

from app.models.alert_ignore_rule import AlertIgnoreRule
from app.services import alert_ignore_service, alert_service


def _rule(category: str, interface_name: str | None = None) -> AlertIgnoreRule:
    return AlertIgnoreRule(
        id=uuid.uuid4(),
        device_id=uuid.uuid4(),
        category=category,
        interface_name=interface_name,
        reason="Intentional maintenance",
        enabled=True,
        created_by="admin@example.com",
    )


def test_interface_down_ignore_can_target_all_or_one_port():
    all_ports_rule = _rule("Interface Down")
    one_port_rule = _rule("Interface Down", "Gi1/0/24")

    assert alert_ignore_service.matches_category(all_ports_rule, "Interface Down: Gi1/0/24")
    assert alert_ignore_service.matches_category(all_ports_rule, "Interface Down: Gi1/0/25")
    assert alert_ignore_service.matches_category(one_port_rule, "Interface Down: Gi1/0/24")
    assert not alert_ignore_service.matches_category(one_port_rule, "Interface Down: Gi1/0/25")
    assert not alert_ignore_service.matches_category(all_ports_rule, "Interface Down (gNMI)")


def test_non_interface_categories_match_exactly():
    rule = _rule("Power Failure")

    assert alert_ignore_service.matches_category(rule, "Power Failure")
    assert not alert_ignore_service.matches_category(rule, "Fan Failure")


def test_raise_alert_persists_but_does_not_publish_matching_ignored_alert(monkeypatch):
    device_id = uuid.uuid4()
    ignore_rule = _rule("Power Failure")
    ignore_rule.device_id = device_id
    db = MagicMock(spec=Session)
    db.query.return_value.filter.return_value.order_by.return_value.first.return_value = None

    monkeypatch.setattr(alert_service.maintenance_window_service, "find_active_window", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(alert_service.alert_snooze_service, "find_active_snooze", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(alert_service.alert_ignore_service, "find_matching_rule", lambda *_args, **_kwargs: ignore_rule)
    publish = MagicMock()
    notify = MagicMock()
    correlate = MagicMock()
    monkeypatch.setattr(alert_service.event_bus, "publish_event", publish)
    monkeypatch.setattr(alert_service, "_dispatch_notification", notify)
    monkeypatch.setattr(alert_service.alert_correlation_service, "correlate_downstream", correlate)

    alert, is_new = alert_service.raise_alert(
        db,
        device_id=device_id,
        severity="critical",
        source="health_poll",
        category="Power Failure",
        message="Power supply status reported failed",
    )

    assert is_new
    assert alert.ignored_by_rule_id == ignore_rule.id
    db.add.assert_called_once_with(alert)
    publish.assert_not_called()
    notify.assert_not_called()
    correlate.assert_not_called()
