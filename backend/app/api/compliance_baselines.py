import uuid

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.deps import get_current_user, require_roles
from app.models.compliance_baseline import ComplianceBaseline
from app.models.device import Device
from app.models.user import User, UserRole
from app.schemas.compliance_baseline import (
    ComplianceBaselineRead,
    ComplianceBaselineSet,
    ComplianceBaselineSummary,
)
from app.services import audit_service, config_format_service, snapshot_service

router = APIRouter(prefix="/compliance-baselines", tags=["compliance-baselines"])

# Same authority level as Golden Config (app.api.config_management): setting
# a baseline other devices get judged against is a governance action, not a
# routine read.
BASELINE_WRITE_ROLES = require_roles(UserRole.NETWORK_ADMIN)


def _device_counts_by_role(db: Session) -> dict[str, int]:
    rows = (
        db.query(Device.device_role, func.count(Device.id))
        .filter(Device.device_role.isnot(None))
        .group_by(Device.device_role)
        .all()
    )
    return {role: count for role, count in rows}


def _to_read(baseline: ComplianceBaseline, device_count: int) -> ComplianceBaselineRead:
    config_text = snapshot_service.decrypt_config(baseline.config_encrypted)
    is_xml = config_format_service.looks_like_xml(config_text)
    return ComplianceBaselineRead(
        device_role=baseline.device_role,
        config=config_text,
        config_pretty=config_format_service.pretty_xml(config_text) if is_xml else None,
        is_xml=is_xml,
        checksum=baseline.checksum,
        description=baseline.description,
        set_by=baseline.set_by,
        device_count=device_count,
        created_at=baseline.created_at,
        updated_at=baseline.updated_at,
    )


@router.get("", response_model=list[ComplianceBaselineSummary])
def list_compliance_baselines(db: Session = Depends(get_db), _=Depends(get_current_user)):
    """All role baselines currently set, for the management list view.
    Doesn't include the full config body (same reasoning as any other
    list endpoint next to a "get one" detail endpoint) -- use GET
    /compliance-baselines/{device_role} for that.
    """
    counts = _device_counts_by_role(db)
    baselines = db.query(ComplianceBaseline).order_by(ComplianceBaseline.device_role).all()
    return [
        ComplianceBaselineSummary(
            device_role=b.device_role,
            checksum=b.checksum,
            description=b.description,
            set_by=b.set_by,
            device_count=counts.get(b.device_role, 0),
            updated_at=b.updated_at,
        )
        for b in baselines
    ]


@router.get("/device-roles", response_model=list[str])
def list_device_roles_in_use(db: Session = Depends(get_db), _=Depends(get_current_user)):
    """Distinct Device.device_role values currently assigned to at least
    one device -- lets the baseline picker suggest roles that actually
    need a baseline, without hardcoding a fixed role list (orgs name
    these differently)."""
    rows = (
        db.query(Device.device_role)
        .filter(Device.device_role.isnot(None))
        .distinct()
        .order_by(Device.device_role)
        .all()
    )
    return [r[0] for r in rows]


@router.get("/{device_role}", response_model=ComplianceBaselineRead)
def get_compliance_baseline(device_role: str, db: Session = Depends(get_db), _=Depends(get_current_user)):
    baseline = db.query(ComplianceBaseline).filter(ComplianceBaseline.device_role == device_role).first()
    if not baseline:
        raise HTTPException(
            status_code=404,
            detail=f"No compliance baseline set for role '{device_role}' yet. PUT this endpoint to set one.",
        )
    counts = _device_counts_by_role(db)
    return _to_read(baseline, counts.get(device_role, 0))


@router.put("/{device_role}", response_model=ComplianceBaselineRead)
def set_compliance_baseline(
    device_role: str,
    payload: ComplianceBaselineSet,
    db: Session = Depends(get_db),
    current_user: User = Depends(BASELINE_WRITE_ROLES),
):
    """Sets (or replaces) the shared baseline template for every device
    with this device_role. Upsert, same as Golden Config: one row per
    role, a current approved state rather than a history.
    """
    if not payload.config or not payload.config.strip():
        raise HTTPException(status_code=400, detail="Compliance baseline config cannot be empty")

    baseline = db.query(ComplianceBaseline).filter(ComplianceBaseline.device_role == device_role).first()
    if baseline is None:
        baseline = ComplianceBaseline(device_role=device_role)
        db.add(baseline)

    baseline.config_encrypted = snapshot_service.encrypt_config(payload.config)
    baseline.checksum = snapshot_service.compute_checksum(payload.config)
    baseline.description = payload.description
    baseline.set_by = current_user.email
    db.commit()
    db.refresh(baseline)

    audit_service.record_event(
        db, actor=current_user.email, tenant_id=current_user.tenant_id, action="Compliance Baseline Set", result="Success",
        detail=f"device_role={device_role} checksum={baseline.checksum}",
    )

    counts = _device_counts_by_role(db)
    return _to_read(baseline, counts.get(device_role, 0))


@router.delete("/{device_role}", status_code=204)
def delete_compliance_baseline(
    device_role: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(BASELINE_WRITE_ROLES),
):
    baseline = db.query(ComplianceBaseline).filter(ComplianceBaseline.device_role == device_role).first()
    if not baseline:
        raise HTTPException(status_code=404, detail=f"No compliance baseline set for role '{device_role}'")
    db.delete(baseline)
    db.commit()

    audit_service.record_event(
        db, actor=current_user.email, tenant_id=current_user.tenant_id, action="Compliance Baseline Deleted", result="Success",
        detail=f"device_role={device_role}",
    )


@router.post("/{device_role}/remediate/{device_id}", response_model=dict, status_code=202)
def remediate_compliance_baseline(
    device_role: str,
    device_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(BASELINE_WRITE_ROLES),
):
    """Generates and submits a Change Request to bring `device_id` back into
    compliance with the approved baseline for `device_role`."""
    import json

    from app.models.change_request import ChangePriority, ChangeRequest, ChangeStatus
    from app.models.snapshot import ConfigSnapshot
    from app.services import diff_engine, risk_engine, validation_engine

    baseline = db.query(ComplianceBaseline).filter(ComplianceBaseline.device_role == device_role).first()
    if not baseline:
        raise HTTPException(status_code=404, detail=f"No compliance baseline set for role '{device_role}'")

    device = db.get(Device, device_id)
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")

    baseline_config = snapshot_service.decrypt_config(baseline.config_encrypted)
    latest_snap = (
        db.query(ConfigSnapshot)
        .filter(ConfigSnapshot.device_id == device.id)
        .order_by(ConfigSnapshot.created_at.desc())
        .first()
    )
    current_config = snapshot_service.decrypt_config(latest_snap.running_config_encrypted) if latest_snap else None
    diff_text = diff_engine.generate_diff(current_config or "", baseline_config)

    vendor = device.vendor.value if hasattr(device.vendor, "value") else str(device.vendor)
    validation = validation_engine.validate_syntax(baseline_config, vendor=vendor, current_config=current_config)
    risk = risk_engine.analyze(baseline_config, current_config)

    cr = ChangeRequest(
        device_id=device.id,
        submitted_by=current_user.id,
        priority=ChangePriority.MEDIUM,
        description=f"Compliance baseline remediation ({device_role}) for {device.hostname}",
        business_justification=f"Restore approved compliance baseline (checksum {baseline.checksum[:12]}).",
        current_config=current_config,
        config_source="snapshot" if latest_snap else "none",
        proposed_config=baseline_config,
        config_diff=diff_text,
        validation_passed="true" if validation.passed else "false",
        validation_errors=json.dumps(validation.errors) if validation.errors else None,
        validation_warnings=json.dumps(validation.warnings) if validation.warnings else None,
        risk_score=risk.risk_score,
        risk_findings="; ".join(risk.findings),
        risk_classification=risk.classification,
        requires_dual_approval=(risk.classification == "Critical Risk"),
        dual_approval_reason="Critical Risk" if risk.classification == "Critical Risk" else None,
        status=ChangeStatus.PENDING_APPROVAL if validation.passed else ChangeStatus.DRAFT,
    )
    db.add(cr)
    db.commit()
    db.refresh(cr)

    audit_service.record_event(
        db, actor=current_user.email, tenant_id=current_user.tenant_id,
        action="Compliance Remediation CR Submitted", result="Pending Approval",
        device_hostname=device.hostname, change_request_id=cr.id,
        detail=f"device_role={device_role}",
    )
    return {
        "change_request_id": str(cr.id),
        "device_id": str(device.id),
        "device_role": device_role,
        "status": cr.status.value,
    }
