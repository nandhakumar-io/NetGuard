"""Read-only Security Hygiene API: Config Compliance Rules + Offline CVE/EoL."""
from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.deps import get_current_user, get_tenant_scope
from app.models.device import Device
from app.models.user import User
from app.services import compliance_rules_service, cve_service

router = APIRouter(prefix="/security-hygiene", tags=["security-hygiene"])


@router.get("/compliance/summary")
def get_compliance_summary(
    db: Session = Depends(get_db),
    _: User = Depends(get_current_user),
    tenant_id=Depends(get_tenant_scope),
):
    return compliance_rules_service.get_fleet_compliance_summary(db, tenant_id=tenant_id)


@router.get("/compliance/device/{device_id}")
def get_device_compliance(
    device_id: uuid.UUID,
    db: Session = Depends(get_db),
    _: User = Depends(get_current_user),
):
    device = db.get(Device, device_id)
    if device is None:
        raise HTTPException(status_code=404, detail="Device not found.")
    return compliance_rules_service.evaluate_device_compliance(db, device)


@router.get("/cve-eol/summary")
def get_cve_eol_summary(
    db: Session = Depends(get_db),
    _: User = Depends(get_current_user),
    tenant_id=Depends(get_tenant_scope),
):
    return cve_service.get_fleet_exposure_summary(db, tenant_id=tenant_id)


@router.get("/cve-eol/device/{device_id}")
def get_device_cve_eol(
    device_id: uuid.UUID,
    db: Session = Depends(get_db),
    _: User = Depends(get_current_user),
):
    device = db.get(Device, device_id)
    if device is None:
        raise HTTPException(status_code=404, detail="Device not found.")
    return cve_service.check_device_exposure(device)
