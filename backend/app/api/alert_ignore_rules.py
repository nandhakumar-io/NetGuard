import uuid

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.deps import get_current_user, get_tenant_scope, require_roles
from app.models.alert_ignore_rule import AlertIgnoreRule
from app.models.device import Device
from app.models.user import User, UserRole
from app.schemas.alert_ignore_rule import AlertIgnoreRuleCreate, AlertIgnoreRuleRead
from app.services import alert_ignore_service

router = APIRouter(
    prefix="/alert-ignore-rules",
    tags=["alert-ignore-rules"],
    dependencies=[Depends(require_roles(UserRole.NETWORK_ADMIN))],
)


def _to_read(rule: AlertIgnoreRule, device_hostname: str | None) -> AlertIgnoreRuleRead:
    result = AlertIgnoreRuleRead.model_validate(rule)
    result.device_hostname = device_hostname
    return result


@router.get("", response_model=list[AlertIgnoreRuleRead])
def list_ignore_rules(
    db: Session = Depends(get_db),
    tenant_id=Depends(get_tenant_scope),
):
    device_ids = None
    if tenant_id is not None:
        device_ids = [
            row.id for row in db.query(Device.id).filter(Device.tenant_id == tenant_id).all()
        ]
    rules = alert_ignore_service.list_rules(db, device_ids=device_ids)
    hostnames = {
        device.id: device.hostname
        for device in db.query(Device.id, Device.hostname)
        .filter(Device.id.in_({rule.device_id for rule in rules}))
        .all()
    } if rules else {}
    return [_to_read(rule, hostnames.get(rule.device_id)) for rule in rules]


@router.post("", response_model=AlertIgnoreRuleRead)
def create_ignore_rule(
    payload: AlertIgnoreRuleCreate,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
    tenant_id=Depends(get_tenant_scope),
):
    device = db.get(Device, payload.device_id)
    if device is None or (tenant_id is not None and device.tenant_id != tenant_id):
        raise HTTPException(status_code=404, detail="Device not found")
    try:
        rule = alert_ignore_service.create_rule(
            db,
            device_id=payload.device_id,
            category=payload.category,
            interface_name=payload.interface_name,
            reason=payload.reason,
            created_by=user.email,
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return _to_read(rule, device.hostname)


@router.delete("/{rule_id}", response_model=AlertIgnoreRuleRead)
def disable_ignore_rule(
    rule_id: uuid.UUID,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
    tenant_id=Depends(get_tenant_scope),
):
    rule = db.get(AlertIgnoreRule, rule_id)
    if rule is None:
        raise HTTPException(status_code=404, detail="Ignore rule not found")
    device = db.get(Device, rule.device_id)
    if tenant_id is not None and (device is None or device.tenant_id != tenant_id):
        raise HTTPException(status_code=404, detail="Ignore rule not found")
    disabled_rule = alert_ignore_service.disable_rule(db, rule_id, disabled_by=user.email)
    return _to_read(disabled_rule, device.hostname if device else None)
