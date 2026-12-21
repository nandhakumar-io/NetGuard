"""Install-wide Device Gateway runtime settings."""

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import get_db
from app.core.deps import require_msp_staff
from app.models.device_gateway_settings import (
    MAX_CONFIGURABLE_POLL_CONCURRENCY,
    SETTINGS_ROW_ID,
    DeviceGatewaySettings,
)
from app.models.user import User
from app.schemas.device_gateway_settings import (
    SnmpPollingSettingsRead,
    SnmpPollingSettingsUpdate,
)
from app.services import audit_service

router = APIRouter(prefix="/device-gateway-settings", tags=["device-gateway-settings"])
_settings_admin = require_msp_staff


def _default_concurrency() -> int:
    return min(
        MAX_CONFIGURABLE_POLL_CONCURRENCY,
        max(1, int(settings.DEVICE_GATEWAY_MAX_CONCURRENT_POLLS)),
    )


def _get_or_create(db: Session) -> DeviceGatewaySettings:
    row = db.get(DeviceGatewaySettings, SETTINGS_ROW_ID)
    if row is None:
        row = DeviceGatewaySettings(id=SETTINGS_ROW_ID, max_concurrent_polls=_default_concurrency())
        db.add(row)
        db.commit()
        db.refresh(row)
    return row


def _to_read(row: DeviceGatewaySettings | None) -> SnmpPollingSettingsRead:
    configured_gateway_limit = max(1, int(settings.DEVICE_GATEWAY_MAX_CONCURRENT_POLLS))
    requested_limit = row.max_concurrent_polls if row else _default_concurrency()
    return SnmpPollingSettingsRead(
        max_concurrent_polls=requested_limit,
        effective_max_concurrent_polls=min(requested_limit, configured_gateway_limit),
        updated_by=row.updated_by if row else None,
        updated_at=row.updated_at if row else None,
    )


@router.get("/snmp-polling", response_model=SnmpPollingSettingsRead)
def get_snmp_polling_settings(
    db: Session = Depends(get_db),
    _: User = Depends(_settings_admin),
):
    return _to_read(db.get(DeviceGatewaySettings, SETTINGS_ROW_ID))


@router.put("/snmp-polling", response_model=SnmpPollingSettingsRead)
def update_snmp_polling_settings(
    body: SnmpPollingSettingsUpdate,
    db: Session = Depends(get_db),
    user: User = Depends(_settings_admin),
):
    row = _get_or_create(db)
    previous = row.max_concurrent_polls
    row.max_concurrent_polls = body.max_concurrent_polls
    row.updated_by = user.email
    db.commit()
    db.refresh(row)
    audit_service.record_event(
        db,
        actor=user.email,
        action="SNMP Poll Concurrency Updated",
        result="Success",
        detail=f"Maximum concurrent Gateway polls changed from {previous} to {row.max_concurrent_polls}.",
    )
    return _to_read(row)
