import logging
import uuid
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import get_db
from app.core.deps import get_current_user, get_tenant_scope
from app.models.alert import Alert
from app.models.approval_chain import ApprovalStageStatus, ApprovalStageType
from app.models.blockchain_evidence import AnchorStatus, EvidenceType
from app.models.change_request import ChangeRequest, ChangeStatus
from app.models.device import Device
from app.models.golden_config import GoldenConfig
from app.models.snapshot import ConfigSnapshot
from app.models.user import User, UserRole
from app.schemas.approval_chain import (
    ApprovalChainRead,
    ApprovalStageActionRequest,
    ApprovalStageRead,
)
from app.schemas.change_request import (
    BatfishFindingReport,
    BatfishValidationReport,
    BlastRadiusPreview,
    CandidateDryRunResponse,
    ChangeRequestCreate,
    ChangeRequestRead,
    CombinedValidationReport,
    DeviceImpactPreview,
    ImpactSimulationPreview,
    ImpactSimulationRequest,
    OpaValidationReport,
    OpaViolationReport,
    PendingApprovalItem,
    RemovedLinkPreview,
    RiskAnalysisResult,
    ThreeWayDiffResponse,
)
from app.schemas.device_job import DeviceOperation
from app.services import (
    approval_chain_service,
    audit_service,
    change_validation_service,
    deployment_engine,
    device_job_service,
    diff_engine,
    event_bus,
    fabric_service,
    impact_simulation_service,
    maintenance_window_service,
    platform_drivers,
    protocol_manager,
    risk_engine,
    snapshot_service,
    topology_service,
    validation_engine,
)
from app.services.opa_service import OpaDecision
from app.services.pipeline_service import target_device_ids
from app.tasks import run_deployment_pipeline_task

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/change-requests", tags=["change-requests"])

# Roles permitted to approve/reject change requests (FR-1 RBAC)
APPROVER_ROLES = (UserRole.NETWORK_ADMIN,)


def _hydrate(db: Session, crs: list[ChangeRequest]) -> list[ChangeRequestRead]:
    """Attach display-only extras to ChangeRequestRead that aren't plain
    columns on the model: submitter/approver names (resolved from
    app.models.user.User rather than making the UI issue a /users lookup
    per row) and a summarized triggering alert, if any. Batches the User
    and Alert lookups instead of querying per-row.
    """
    if not crs:
        return []

    user_ids = {c.submitted_by for c in crs}
    user_ids |= {c.approved_by for c in crs if c.approved_by}
    user_ids |= {c.first_approved_by for c in crs if c.first_approved_by}
    users = {u.id: u for u in db.query(User).filter(User.id.in_(user_ids)).all()} if user_ids else {}

    alert_ids = {c.triggering_alert_id for c in crs if c.triggering_alert_id}
    alerts = {a.id: a for a in db.query(Alert).filter(Alert.id.in_(alert_ids)).all()} if alert_ids else {}

    out = []
    for cr in crs:
        item = ChangeRequestRead.model_validate(cr)
        submitter = users.get(cr.submitted_by)
        item.submitted_by_name = submitter.full_name if submitter else None
        approver = users.get(cr.approved_by) if cr.approved_by else None
        item.approved_by_name = approver.full_name if approver else None
        first_approver = users.get(cr.first_approved_by) if cr.first_approved_by else None
        item.first_approved_by_name = first_approver.full_name if first_approver else None
        alert = alerts.get(cr.triggering_alert_id) if cr.triggering_alert_id else None
        if alert:
            item.triggering_alert = {
                "id": alert.id,
                "severity": alert.severity.value if hasattr(alert.severity, "value") else alert.severity,
                "category": alert.category,
                "message": alert.message,
                "created_at": alert.created_at,
            }
        out.append(item)
    return out


def _latest_config(db: Session, device_id) -> str | None:
    """Best-effort decrypted running-config from the most recent snapshot
    for a device, used as the "current" side of risk analysis. Returns
    None (not an error) if no snapshot exists yet -- analysis still runs,
    just without before/after-aware checks for that device."""
    snap = (
        db.query(ConfigSnapshot)
        .filter(ConfigSnapshot.device_id == device_id)
        .order_by(ConfigSnapshot.seq.desc())
        .first()
    )
    if not snap:
        return None
    try:
        return snapshot_service.decrypt_config(snap.running_config_encrypted)
    except Exception:
        return None


def _fleet_configs(db: Session, exclude_device_id) -> dict[str, str]:
    """{hostname: latest decrypted config} for every other device, used for
    cross-device duplicate-IP / VLAN-conflict checks (SRS 6.2 / FR-6). Kept
    to one query + one snapshot lookup per device rather than N+1 per call
    site; fine at prototype fleet sizes, revisit if this becomes hot."""
    configs: dict[str, str] = {}
    for device in db.query(Device).filter(Device.id != exclude_device_id).all():
        cfg = _latest_config(db, device.id)
        if cfg:
            configs[device.hostname] = cfg
    return configs


def _resolve_current_config(db: Session, device: Device, current_user: User) -> tuple[str | None, str]:
    """Current config: prefer a fresh live read from the device itself (it's
    already been proven reachable -- see health_monitor/snmp -- so use that
    reachability instead of trusting a snapshot that may be stale or may
    not exist yet for a device that's never been deployed to). Falls back
    to the last snapshot on file if the live read fails for any reason
    (device briefly unreachable, no supported protocol configured, etc.).

    Returns (current_config, config_source) where config_source is "live",
    "snapshot", or "none" (no live read and no snapshot on file) --
    recorded on the CR so a reviewer can see how fresh the "current" side
    of the diff/risk analysis actually was, and so POST
    /change-requests/{id}/rescore has something concrete to retry.
    """
    # Section 3/9: was an unconditional in-process ProtocolManager call
    # with no DEVICE_GATEWAY_ENABLED gate (one of four found in the
    # hardening audit, alongside backup_service.py, devices.py's
    # ssh-credentials/test endpoint, and runbook_execution_service.py's
    # deploy_config write). This is a sync `def` FastAPI route (runs in
    # a threadpool, so submit_job_sync's own-event-loop requirement is
    # safe here).
    from app.core.config import settings

    if settings.DEVICE_GATEWAY_ENABLED:
        from app.services import device_job_service
        from app.services.device_job_service import (
            DeviceJobFailedError,
            DeviceJobTimeoutError,
            DeviceOperation,
        )

        try:
            job_result = device_job_service.submit_job_sync(
                tenant_id=str(device.tenant_id),
                device_id=str(device.id),
                operation=DeviceOperation.GET_RUNNING_CONFIG,
                params={},
                requested_by=current_user.email,
            )
            return job_result.output, "live"
        except (DeviceJobTimeoutError, DeviceJobFailedError):
            pass  # falls through to the snapshot fallback below
    else:
        pm = protocol_manager.ProtocolManager(db, device, operator=current_user.email)
        live_running = pm.get_running_config()
        if live_running.success:
            return live_running.output, "live"

    snapshot_config = _latest_config(db, device.id)
    if snapshot_config is not None:
        return snapshot_config, "snapshot"
    return None, "none"


def _score_change(
    db: Session, device: Device, proposed_config: str, current_user: User,
) -> dict:
    """Shared by create_change_request and rescore_change_request: resolves
    current_config (live, falling back to the last snapshot), runs
    validation + risk_engine.analyze, and returns every field derived from
    that -- so both endpoints stay in sync with exactly one implementation
    instead of the retry/rescore action drifting from what submission does.
    """
    current_config, config_source = _resolve_current_config(db, device, current_user)
    fleet_configs = _fleet_configs(db, device.id)
    diff_text = diff_engine.generate_diff(current_config, proposed_config)
    uplink_interfaces = topology_service.uplink_interfaces_for_device(db, device.id)
    validation = validation_engine.validate_syntax(
        proposed_config,
        vendor=device.vendor.value if hasattr(device.vendor, "value") else device.vendor,
        current_config=current_config,
        uplink_interfaces=uplink_interfaces,
        mgmt_ip=device.ip_address,
    )
    risk: RiskAnalysisResult = risk_engine.analyze(proposed_config, current_config, fleet_configs)
    return {
        "current_config": current_config,
        "config_source": config_source,
        "config_diff": diff_text,
        "validation": validation,
        "risk": risk,
    }


def _dual_approval(risk: RiskAnalysisResult, device_count: int) -> tuple[bool, str | None]:
    """Blast-radius dual approval (SRS 6.2 / FR-6 extension): a change
    fanned out to enough devices requires two distinct Network
    Administrator approvals regardless of its individual risk score -- a
    low-risk change pushed to 50 devices is still high blast-radius.
    Shared by create and rescore so a rescore can't silently drop a dual-
    approval requirement the original submission had (or vice versa)
    through separately-maintained logic.
    """
    critical = risk_engine.is_critical(risk)
    blast_radius_triggered = device_count > settings.RISK_BLAST_RADIUS_DUAL_APPROVAL_THRESHOLD
    critical_triggered = critical and settings.RISK_CRITICAL_DUAL_APPROVAL_ENABLED
    requires_dual_approval = critical_triggered or blast_radius_triggered
    reason = None
    if critical_triggered and blast_radius_triggered:
        reason = "Critical Risk + Blast Radius"
    elif critical_triggered:
        reason = "Critical Risk"
    elif blast_radius_triggered:
        reason = (
            f"Blast Radius ({device_count} devices, threshold "
            f"{settings.RISK_BLAST_RADIUS_DUAL_APPROVAL_THRESHOLD})"
        )
    return requires_dual_approval, reason


def _get_scoped_change_request(db: Session, cr_id: uuid.UUID, tenant_id) -> ChangeRequest:
    """Fetches a ChangeRequest and enforces tenant ownership via its
    target Device -- ChangeRequest has no tenant_id column of its own
    (migration-free retrofit, same join-based approach as api.devices),
    so scoping rides on Device.tenant_id through the required device_id
    FK. 404 (not 403) on a cross-tenant hit, same posture as
    api.devices.get_device."""
    cr = db.get(ChangeRequest, cr_id)
    if not cr:
        raise HTTPException(status_code=404, detail="Change request not found")
    if tenant_id is not None:
        device = db.get(Device, cr.device_id)
        if device is not None and device.tenant_id != tenant_id:
            raise HTTPException(status_code=404, detail="Change request not found")
    return cr


@router.get("", response_model=list[ChangeRequestRead])
def list_change_requests(
    alert_id: uuid.UUID | None = None,
    db: Session = Depends(get_db),
    _=Depends(get_current_user),
    tenant_id=Depends(get_tenant_scope),
):
    """List change requests, optionally filtered to those auto-linked to a
    given alert (?alert_id=...) -- used by the Alert Center postmortem
    view to show "what change(s) were raised for this incident"."""
    query = db.query(ChangeRequest).order_by(ChangeRequest.created_at.desc())
    if tenant_id is not None:
        # No tenant_id column on ChangeRequest -- join through the
        # required device_id FK, same pattern as api.devices. A change
        # request always targets a real device, so this is an inner join
        # (unlike webhooks/alert-rules, there's no "global CR" concept).
        query = query.join(Device, ChangeRequest.device_id == Device.id).filter(Device.tenant_id == tenant_id)
    if alert_id is not None:
        query = query.filter(ChangeRequest.triggering_alert_id == alert_id)
    return _hydrate(db, query.all())


@router.get("/pending-approvals", response_model=list[PendingApprovalItem])
def list_pending_approvals(db: Session = Depends(get_db), _=Depends(get_current_user), tenant_id=Depends(get_tenant_scope)):
    """Approval workflow visibility (FR-1/FR-6): every PENDING_APPROVAL
    change request with its SLA timer, sorted most-overdue-first so an
    approver's queue surfaces what needs attention first rather than just
    submission order. See settings.APPROVAL_SLA_HOURS for the thresholds.
    """
    crs_query = db.query(ChangeRequest).filter(ChangeRequest.status == ChangeStatus.PENDING_APPROVAL)
    if tenant_id is not None:
        crs_query = crs_query.join(Device, ChangeRequest.device_id == Device.id).filter(Device.tenant_id == tenant_id)
    crs = crs_query.order_by(ChangeRequest.created_at.asc()).all()
    hydrated = {cr.id: h for cr, h in zip(crs, _hydrate(db, crs))}
    now = datetime.now(timezone.utc)

    items: list[PendingApprovalItem] = []
    for cr in crs:
        priority_key = cr.priority.value if hasattr(cr.priority, "value") else cr.priority
        sla_hours = settings.APPROVAL_SLA_HOURS.get(priority_key, 24.0)
        created_at = cr.created_at if cr.created_at.tzinfo else cr.created_at.replace(tzinfo=timezone.utc)
        elapsed_hours = (now - created_at).total_seconds() / 3600
        due_at = created_at + timedelta(hours=sla_hours)
        items.append(
            PendingApprovalItem(
                change_request=hydrated[cr.id],
                sla_hours=sla_hours,
                elapsed_hours=round(elapsed_hours, 2),
                due_at=due_at,
                is_overdue=now > due_at,
                is_first_approval_needed=cr.requires_dual_approval and cr.first_approved_by is None,
            )
        )

    items.sort(key=lambda i: i.due_at)
    return items


@router.get("/blast-radius", response_model=BlastRadiusPreview)
def preview_blast_radius(
    device_id: uuid.UUID,
    additional_device_ids: str | None = None,
    db: Session = Depends(get_db),
    _=Depends(get_current_user),
    tenant_id=Depends(get_tenant_scope),
):
    """Blast-radius preview for a not-yet-submitted change: "this touches
    N devices, M are core, K devices depend on them via topology" --
    called live from the New Change Request form as devices are
    selected, so a risky-looking fan-out gets a second look *before*
    submission, not just via the existing device-count dual-approval
    threshold. `additional_device_ids` is a comma-separated list of
    UUIDs (mirrors ChangeRequestCreate.additional_device_ids, but this
    endpoint takes it as a query param since there's no CR yet to hang
    it off).
    """
    if tenant_id is not None:
        anchor = db.get(Device, device_id)
        if not anchor or anchor.tenant_id != tenant_id:
            raise HTTPException(status_code=404, detail="Device not found")

    target_ids = [str(device_id)]
    if additional_device_ids:
        target_ids += [part.strip() for part in additional_device_ids.split(",") if part.strip()]

    result = topology_service.compute_blast_radius(db, target_ids)
    return BlastRadiusPreview(
        touched_count=result.touched_count,
        touched_core_count=result.touched_core_count,
        touched_roles=result.touched_roles,
        touched_device_ids=result.touched_device_ids,
        dependent_count=result.dependent_count,
        dependent_device_ids=result.dependent_device_ids,
        unknown_device_ids=result.unknown_device_ids,
    )


def _impact_preview(result: impact_simulation_service.ImpactSimulationResult) -> ImpactSimulationPreview:
    return ImpactSimulationPreview(
        device_id=result.device_id,
        hostname=result.hostname,
        affected_interfaces=result.affected_interfaces,
        removed_links=[
            RemovedLinkPreview(
                interface=link.interface,
                reason=link.reason,
                neighbor_device_id=link.neighbor_device_id,
                neighbor_hostname=link.neighbor_hostname,
                neighbor_port=link.neighbor_port,
            )
            for link in result.removed_links
        ],
        isolated_devices=[
            DeviceImpactPreview(
                device_id=d.device_id,
                hostname=d.hostname,
                device_role=d.device_role,
                before_hop_count=d.before_hop_count,
                after_hop_count=d.after_hop_count,
                status=d.status,
            )
            for d in result.isolated_devices
        ],
        degraded_devices=[
            DeviceImpactPreview(
                device_id=d.device_id,
                hostname=d.hostname,
                device_role=d.device_role,
                before_hop_count=d.before_hop_count,
                after_hop_count=d.after_hop_count,
                status=d.status,
            )
            for d in result.degraded_devices
        ],
        reachable_unaffected_count=result.reachable_unaffected_count,
        total_dependent_count=result.total_dependent_count,
        classification=result.classification,
        summary=result.summary,
    )


@router.post("/simulate-impact", response_model=ImpactSimulationPreview)
def simulate_impact(
    payload: ImpactSimulationRequest,
    db: Session = Depends(get_db),
    _=Depends(get_current_user),
    tenant_id=Depends(get_tenant_scope),
):
    """Pre-deployment "what-if" dry run (SRS-adjacent to blast-radius, but
    routing/reachability-aware rather than just a device-count fan-out):
    simulates the proposed config's effect on the *live* topology graph --
    which confirmed links would go down (interface shutdown / a
    traffic-denying ACL), and whether every device on the far side of them
    still has a redundant path afterwards -- before the change is ever
    submitted, let alone pushed to a device. Called live from the New
    Change Request form as the operator types, same pattern as
    /blast-radius above.
    """
    device = db.get(Device, payload.device_id)
    if not device or (tenant_id is not None and device.tenant_id != tenant_id):
        raise HTTPException(status_code=404, detail="Device not found")

    current_config = _latest_config(db, device.id)
    result = impact_simulation_service.simulate_impact(db, device, payload.proposed_config, current_config)
    return _impact_preview(result)


@router.get("/{cr_id}/simulate-impact", response_model=ImpactSimulationPreview)
def simulate_impact_for_change_request(
    cr_id: uuid.UUID,
    db: Session = Depends(get_db),
    _=Depends(get_current_user),
    tenant_id=Depends(get_tenant_scope),
):
    """Same dry run as POST /simulate-impact above, but re-run against an
    already-submitted change request's stored current_config/proposed_config
    -- lets a reviewer re-check the routing impact from the CR detail page
    without retyping the diff, and reflects whatever the topology looks
    like *right now* (which may have drifted since submission).
    """
    cr = _get_scoped_change_request(db, cr_id, tenant_id)
    device = db.get(Device, cr.device_id)
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")

    result = impact_simulation_service.simulate_impact(db, device, cr.proposed_config, cr.current_config)
    return _impact_preview(result)


@router.post("", response_model=ChangeRequestRead, status_code=201)
def create_change_request(
    payload: ChangeRequestCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    tenant_id=Depends(get_tenant_scope),
):
    device = db.get(Device, payload.device_id)
    if not device or (tenant_id is not None and device.tenant_id != tenant_id):
        raise HTTPException(status_code=404, detail="Device not found")

    triggering_alert = None
    if payload.alert_id is not None:
        triggering_alert = db.get(Alert, payload.alert_id)
        if not triggering_alert:
            raise HTTPException(status_code=404, detail="Alert not found")

    additional_device_ids_json = None
    if payload.additional_device_ids:
        for extra_id in payload.additional_device_ids:
            extra_device = db.get(Device, extra_id)
            if not extra_device or (tenant_id is not None and extra_device.tenant_id != tenant_id):
                raise HTTPException(status_code=404, detail=f"Device {extra_id} not found")
        import json
        additional_device_ids_json = json.dumps([str(i) for i in payload.additional_device_ids])

    result = _score_change(db, device, payload.proposed_config, current_user)
    current_config, config_source = result["current_config"], result["config_source"]
    diff_text, validation, risk = result["config_diff"], result["validation"], result["risk"]

    device_count = 1 + len(payload.additional_device_ids or [])
    requires_dual_approval, dual_approval_reason = _dual_approval(risk, device_count)

    cr = ChangeRequest(
        device_id=payload.device_id,
        additional_device_ids=additional_device_ids_json,
        submitted_by=current_user.id,
        priority=payload.priority,
        description=payload.description,
        business_justification=payload.business_justification,
        maintenance_window_start=payload.maintenance_window_start,
        maintenance_window_end=payload.maintenance_window_end,
        current_config=current_config,
        config_source=config_source,
        proposed_config=payload.proposed_config,
        config_diff=diff_text,
        validation_passed="true" if validation.passed else "false",
        validation_errors=json.dumps(validation.errors) if validation.errors else None,
        validation_warnings=json.dumps(validation.warnings) if validation.warnings else None,
        risk_score=risk.risk_score,
        risk_findings="; ".join(risk.findings),
        risk_classification=risk.classification,
        risk_engine_backend=settings.RISK_ENGINE_BACKEND,
        risk_llm_applied=risk.llm_applied,
        risk_llm_error=risk.llm_error,
        requires_dual_approval=requires_dual_approval,
        dual_approval_reason=dual_approval_reason,
        canary_enabled=payload.canary_enabled,
        confirm_timer_minutes=payload.confirm_timer_minutes,
        triggering_alert_id=payload.alert_id,
        status=ChangeStatus.PENDING_APPROVAL if validation.passed else ChangeStatus.DRAFT,
    )
    db.add(cr)
    db.commit()
    db.refresh(cr)

    chain_decision = approval_chain_service.decide_chain(
        risk.classification, requires_dual_approval, dual_approval_reason
    )
    approval_chain_service.build_chain(db, cr, chain_decision)
    db.commit()

    audit_service.record_event(
        db,
        actor=current_user.email, tenant_id=current_user.tenant_id,
        action="Submitted CR",
        result="Success" if validation.passed else "Validation Failed",
        device_hostname=device.hostname,
        change_request_id=cr.id,
        detail=(
            ("; ".join(validation.errors) if validation.errors else "")
            + (f" (raised from alert: {triggering_alert.category})" if triggering_alert else "")
        ).strip() or None,
    )
    event_bus.publish_event("change_request_status_changed", status=cr.status.value, change_request_id=str(cr.id))

    return _hydrate(db, [cr])[0]


@router.get("/{cr_id}", response_model=ChangeRequestRead)
def get_change_request(cr_id: uuid.UUID, db: Session = Depends(get_db), _=Depends(get_current_user), tenant_id=Depends(get_tenant_scope)):
    cr = _get_scoped_change_request(db, cr_id, tenant_id)
    return _hydrate(db, [cr])[0]


@router.get("/{cr_id}/three-way-diff", response_model=ThreeWayDiffResponse)
def get_three_way_diff(cr_id: uuid.UUID, db: Session = Depends(get_db), _=Depends(get_current_user), tenant_id=Depends(get_tenant_scope)):
    """Running vs. golden vs. proposed, for a reviewer deciding whether to
    approve. The plain `config_diff` on the CR already shows what the
    change itself does (current -> proposed); this adds the two legs
    against the device's approved golden config so a reviewer can see
    whether the change moves the device toward or away from compliance,
    not just what it changes.

    golden_available is False (and drift_direction is "unknown") when the
    device has no golden config set yet -- the two golden-side diffs are
    still returned (against an empty baseline) so the response shape is
    always the same, but they aren't meaningful without a real baseline.
    """
    cr = _get_scoped_change_request(db, cr_id, tenant_id)

    golden = db.query(GoldenConfig).filter(GoldenConfig.device_id == cr.device_id).first()
    golden_text = snapshot_service.decrypt_config(golden.config_encrypted) if golden else None

    result = diff_engine.three_way_diff(golden_text, cr.current_config, cr.proposed_config)
    return ThreeWayDiffResponse(change_request_id=cr.id, **result)


def _opa_report(opa) -> OpaValidationReport | None:
    if opa is None:
        return None
    return OpaValidationReport(
        passed=opa.passed,
        decision=opa.decision,
        violations=[
            OpaViolationReport(policy=v.policy, severity=v.severity, message=v.message, details=v.details)
            for v in opa.violations
        ],
        warnings=opa.warnings,
        matched_policies=opa.matched_policies,
        policy_version=opa.policy_version,
        evaluation_time_ms=opa.evaluation_time_ms,
        error=opa.error,
    )


def _batfish_report(batfish) -> BatfishValidationReport | None:
    if batfish is None:
        return None
    return BatfishValidationReport(
        status=batfish.status.value,
        snapshot_id=batfish.snapshot_id,
        findings=[
            BatfishFindingReport(
                query=f.query, source=f.source, destination=f.destination, protocol=f.protocol, port=f.port,
                before=f.before, after=f.after, behavior_changed=f.behavior_changed, severity=f.severity,
                explanation=f.explanation, affected_device=f.affected_device,
            )
            for f in batfish.findings
        ],
        behavior_changes=batfish.behavior_changes,
        duration_ms=batfish.duration_ms,
        batfish_version=batfish.batfish_version,
        reason=batfish.reason,
    )


def _validation_report(cr_id: uuid.UUID, result) -> CombinedValidationReport:
    return CombinedValidationReport(
        change_request_id=cr_id,
        decision=result.decision,
        overall_score=result.overall_score,
        syntax_passed=result.syntax_passed,
        syntax_errors=result.syntax_errors,
        syntax_warnings=result.syntax_warnings,
        opa=_opa_report(result.opa),
        batfish=_batfish_report(result.batfish),
        risk_score=result.risk_score,
        risk_classification=result.risk_classification,
        blast_radius_devices=result.blast_radius_devices,
        reasons=result.reasons,
    )


def _persist_validation(db: Session, cr: ChangeRequest, result) -> None:
    """Writes the orchestrator's result onto the ChangeRequest row (Section
    12/24) so it survives past this request -- both GET .../validation and
    the frontend validation panel read these columns rather than re-running
    validation on every page load."""
    cr.combined_validation_status = result.decision
    cr.combined_validation_score = result.overall_score
    cr.combined_validation_summary = "; ".join(result.reasons) if result.reasons else None
    if result.opa is not None:
        cr.policy_validation_status = result.opa.decision
        cr.policy_validation_result = result.opa.to_dict()
        cr.policy_violations = [
            {"policy": v.policy, "severity": v.severity, "message": v.message, "details": v.details}
            for v in result.opa.violations
        ]
        cr.policy_warnings = result.opa.warnings
        cr.policy_version = result.opa.policy_version
    if result.batfish is not None:
        cr.batfish_validation_status = result.batfish.status.value
        cr.batfish_snapshot_id = result.batfish.snapshot_id
        cr.batfish_result = result.batfish.to_dict()
        cr.batfish_findings = [f.to_dict() for f in result.batfish.findings]
        cr.batfish_behavior_changes = result.batfish.behavior_changes
    cr.validated_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(cr)


@router.post("/{cr_id}/validate", response_model=CombinedValidationReport)
async def run_validation(
    cr_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    tenant_id=Depends(get_tenant_scope),
):
    """Runs the full OPA + Batfish orchestrator (Section 12) on demand --
    used both for the "Re-run validation" button on the Change Request
    detail page and for a reviewer wanting a fresh read before acting on
    approval. Uses the CR's on-file current/proposed config rather than a
    fresh live device read; the pre-deploy gate in pipeline_service.py is
    the one that re-validates against a fresh read immediately before a
    push."""
    cr = _get_scoped_change_request(db, cr_id, tenant_id)
    device = db.get(Device, cr.device_id)
    if device is None:
        raise HTTPException(status_code=404, detail="Target device not found")

    uplink_interfaces = topology_service.uplink_interfaces_for_device(db, device.id)
    result = await change_validation_service.validate_change(
        db,
        device=device,
        change_request=cr,
        current_config=cr.current_config,
        proposed_config=cr.proposed_config,
        user_context={"id": str(current_user.id), "roles": [current_user.role.value]},
        uplink_interfaces=uplink_interfaces,
        mgmt_ip=device.ip_address,
        actor=current_user.email,
    )
    _persist_validation(db, cr, result)
    event_bus.publish_event("change_request_status_changed", status=cr.status.value, change_request_id=str(cr.id))
    return _validation_report(cr.id, result)


@router.get("/{cr_id}/validation", response_model=CombinedValidationReport)
def get_validation(cr_id: uuid.UUID, db: Session = Depends(get_db), _=Depends(get_current_user), tenant_id=Depends(get_tenant_scope)):
    """Returns the most recently persisted validation result for this CR
    (from the columns POST .../validate or the pipeline_service pre-deploy
    gate last wrote) without re-running anything. 404s with a clear detail
    if validation has never been run for this CR yet, rather than
    returning a report full of nulls that looks like a PASS."""
    cr = _get_scoped_change_request(db, cr_id, tenant_id)
    if cr.validated_at is None:
        raise HTTPException(status_code=404, detail="This change request has not been validated yet")

    opa_report = None
    if cr.policy_validation_status is not None:
        opa_report = OpaValidationReport(
            passed=cr.policy_validation_status != OpaDecision.DENY,
            decision=cr.policy_validation_status,
            violations=[OpaViolationReport(**v) for v in (cr.policy_violations or [])],
            warnings=cr.policy_warnings or [],
            matched_policies=(cr.policy_validation_result or {}).get("matched_policies", []),
            policy_version=cr.policy_version,
            evaluation_time_ms=(cr.policy_validation_result or {}).get("evaluation_time_ms", 0.0),
            error=(cr.policy_validation_result or {}).get("error"),
        )

    batfish_report = None
    if cr.batfish_validation_status is not None:
        batfish_report = BatfishValidationReport(
            status=cr.batfish_validation_status,
            snapshot_id=cr.batfish_snapshot_id,
            findings=[BatfishFindingReport(**f) for f in (cr.batfish_findings or [])],
            behavior_changes=cr.batfish_behavior_changes or 0,
            duration_ms=(cr.batfish_result or {}).get("duration_ms", 0.0),
            batfish_version=(cr.batfish_result or {}).get("batfish_version"),
            reason=(cr.batfish_result or {}).get("reason"),
        )

    return CombinedValidationReport(
        change_request_id=cr.id,
        decision=cr.combined_validation_status or "pass",
        overall_score=cr.combined_validation_score,
        syntax_passed=True,
        syntax_errors=[],
        syntax_warnings=[],
        opa=opa_report,
        batfish=batfish_report,
        risk_score=cr.combined_validation_score,
        risk_classification=None,
        blast_radius_devices=cr.batfish_behavior_changes,
        reasons=(cr.combined_validation_summary or "").split("; ") if cr.combined_validation_summary else [],
    )


# Only DRAFT/PENDING_APPROVAL CRs can be rescored -- once a CR has been
# approved (or moved beyond), the analysis that was approved must stay
# exactly what gets deployed; rescoring after that point would silently
# change what's about to ship without a fresh approval.
RESCORE_ALLOWED_STATUSES = (ChangeStatus.DRAFT, ChangeStatus.PENDING_APPROVAL)


@router.post("/{cr_id}/rescore", response_model=ChangeRequestRead)
def rescore_change_request(
    cr_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    tenant_id=Depends(get_tenant_scope),
):
    """Retry/re-score an existing change request in place, instead of the
    submitter having to discard it and resubmit from scratch.

    Two situations this exists for, both visible on the CR detail page:
      - config_source came back "snapshot"/"none" -- the live device read
        failed at submission time (device briefly unreachable, etc.) and
        the analysis ran against a stale/absent snapshot instead.
      - risk_llm_applied is False despite risk_engine_backend == "llm" --
        the model call didn't actually run (see risk_llm_error for why:
        no credential, Ollama/Anthropic unreachable, bad response, ...).

    Re-runs the exact same live-read-with-snapshot-fallback + validation +
    risk_engine.analyze used at submission (see _score_change), then
    overwrites this CR's current_config/config_diff/validation_*/risk_*/
    dual-approval fields with the fresh result. Only allowed while the CR
    hasn't been acted on yet (DRAFT or PENDING_APPROVAL).
    """
    cr = _get_scoped_change_request(db, cr_id, tenant_id)
    if cr.status not in RESCORE_ALLOWED_STATUSES:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Cannot rescore a change request in '{cr.status.value}' status -- "
                "only draft or pending-approval change requests can be rescored."
            ),
        )

    device = db.get(Device, cr.device_id)
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")

    result = _score_change(db, device, cr.proposed_config, current_user)
    validation, risk = result["validation"], result["risk"]

    import json
    device_count = 1 + (len(json.loads(cr.additional_device_ids)) if cr.additional_device_ids else 0)
    requires_dual_approval, dual_approval_reason = _dual_approval(risk, device_count)

    cr.current_config = result["current_config"]
    cr.config_source = result["config_source"]
    cr.config_diff = result["config_diff"]
    cr.validation_passed = "true" if validation.passed else "false"
    cr.validation_errors = json.dumps(validation.errors) if validation.errors else None
    cr.validation_warnings = json.dumps(validation.warnings) if validation.warnings else None
    cr.risk_score = risk.risk_score
    cr.risk_findings = "; ".join(risk.findings)
    cr.risk_classification = risk.classification
    cr.risk_engine_backend = settings.RISK_ENGINE_BACKEND
    cr.risk_llm_applied = risk.llm_applied
    cr.risk_llm_error = risk.llm_error
    cr.requires_dual_approval = requires_dual_approval
    cr.dual_approval_reason = dual_approval_reason
    # A rescore that now passes validation moves a DRAFT into the approval
    # queue; one that now fails pulls a PENDING_APPROVAL CR back to draft
    # rather than leaving it approvable with a failing validation result.
    cr.status = ChangeStatus.PENDING_APPROVAL if validation.passed else ChangeStatus.DRAFT

    # Rebuild the approval chain from scratch against the fresh risk
    # classification -- safe because rescore is only allowed while the CR
    # is still DRAFT/PENDING_APPROVAL, i.e. before anyone has acted on any
    # stage of the old chain (see RESCORE_ALLOWED_STATUSES).
    approval_chain_service.reset_chain(db, cr)
    chain_decision = approval_chain_service.decide_chain(risk.classification, requires_dual_approval, dual_approval_reason)
    approval_chain_service.build_chain(db, cr, chain_decision)

    db.commit()
    db.refresh(cr)

    audit_service.record_event(
        db, actor=current_user.email, tenant_id=current_user.tenant_id, action="Rescored CR",
        result="Success" if validation.passed else "Validation Failed",
        device_hostname=device.hostname, change_request_id=cr.id,
        detail=(
            f"config_source={result['config_source']} risk_score={risk.risk_score} "
            f"llm_applied={risk.llm_applied}" + (f" llm_error={risk.llm_error}" if risk.llm_error else "")
        ),
    )
    event_bus.publish_event("change_request_status_changed", status=cr.status.value, change_request_id=str(cr.id))

    return _hydrate(db, [cr])[0]


@router.post("/{cr_id}/dry-run", response_model=CandidateDryRunResponse)
def dry_run_change_request(
    cr_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    tenant_id=Depends(get_tenant_scope),
):
    """Non-committing candidate validation (`commit check` + `show | compare` on
    Junos, `show commit changes diff` on IOS-XR) against the live device."""
    cr = _get_scoped_change_request(db, cr_id, tenant_id)
    device = db.get(Device, cr.device_id)
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")

    vendor = device.vendor.value if hasattr(device.vendor, "value") else str(device.vendor)
    netmiko_type = platform_drivers.resolve_platform_profile(
        vendor, getattr(device, "platform", None), getattr(device, "model", None)
    ).netmiko_device_type
    native_confirm = deployment_engine.supports_native_commit_confirm(netmiko_type)

    if settings.DEVICE_GATEWAY_ENABLED:
        try:
            res = device_job_service.submit_job_sync(
                tenant_id=str(device.tenant_id),
                device_id=str(device.id),
                operation=DeviceOperation.VALIDATE_CANDIDATE,
                params={"config_text": cr.proposed_config},
                requested_by=str(current_user.id),
                timeout_seconds=45.0,
            )
            passed, output, error = res.success, res.output, res.error
        except (device_job_service.DeviceJobFailedError, device_job_service.DeviceJobTimeoutError) as exc:
            passed, output, error = False, "", str(exc)
    else:
        pm = protocol_manager.ProtocolManager(db, device, operator=current_user.email)
        res = pm.validate_candidate(cr.proposed_config)
        passed, output, error = res.success, res.output, res.error

    audit_service.record_event(
        db, actor=current_user.email, tenant_id=current_user.tenant_id,
        action="Candidate Dry-Run", result="Success" if passed else "Failed",
        device_hostname=device.hostname, change_request_id=cr.id,
    )
    return CandidateDryRunResponse(
        change_request_id=cr.id,
        device_id=device.id,
        hostname=device.hostname,
        passed=passed,
        native_commit_confirm_supported=native_confirm,
        output=output or "",
        error=error,
    )


@router.get("/{cr_id}/approval-chain", response_model=ApprovalChainRead)
def get_approval_chain(cr_id: uuid.UUID, db: Session = Depends(get_db), _=Depends(get_current_user), tenant_id=Depends(get_tenant_scope)):
    """The role-based approval chain (if any) attached to this change
    request -- empty `stages` means this CR only needs the plain single
    (or dual, see requires_dual_approval) Network Administrator approval,
    same as before this feature existed.
    """
    _get_scoped_change_request(db, cr_id, tenant_id)

    stages = approval_chain_service.get_chain(db, cr_id)
    actor_ids = {s.acted_by for s in stages if s.acted_by}
    names = {}
    if actor_ids:
        for u in db.query(User).filter(User.id.in_(actor_ids)).all():
            names[u.id] = u.full_name

    stage_reads = [
        ApprovalStageRead(
            id=s.id, change_request_id=s.change_request_id, sequence=s.sequence,
            stage_type=s.stage_type.value, required_role=s.required_role, status=s.status.value,
            acted_by=s.acted_by, acted_by_name=names.get(s.acted_by), acted_at=s.acted_at, notes=s.notes,
        )
        for s in stages
    ]
    pending = approval_chain_service.current_stage(db, cr_id)
    return ApprovalChainRead(
        change_request_id=cr_id,
        stages=stage_reads,
        fully_approved=approval_chain_service.is_chain_fully_approved(db, cr_id),
        current_stage_sequence=pending.sequence if pending else None,
    )


@router.post("/{cr_id}/approval-chain/act", response_model=ApprovalChainRead)
def act_on_approval_chain(
    cr_id: uuid.UUID,
    payload: ApprovalStageActionRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    tenant_id=Depends(get_tenant_scope),
):
    """Approves or rejects whatever stage is currently pending on this
    change request's approval chain (Peer Review or Manager Sign-off --
    the final ADMIN_APPROVAL stage is resolved by
    POST /change-requests/{id}/approve instead, since that's also the
    call that enqueues deployment).

    Enforces segregation of duties: the actor must hold the role that
    stage requires, cannot be the change's original submitter, and
    cannot have already acted on an earlier stage of the same chain.
    Rejecting immediately rejects the whole change request.
    """
    cr = _get_scoped_change_request(db, cr_id, tenant_id)
    if cr.status != ChangeStatus.PENDING_APPROVAL:
        raise HTTPException(status_code=400, detail=f"Cannot act on a request in status '{cr.status.value}'")

    pending = approval_chain_service.current_stage(db, cr.id)
    if pending is not None and pending.stage_type == ApprovalStageType.ADMIN_APPROVAL:
        raise HTTPException(
            status_code=409,
            detail="The final stage of this chain is resolved via POST /change-requests/{id}/approve, not here.",
        )

    try:
        stage = approval_chain_service.act_on_current_stage(
            db, cr, current_user, approve=payload.approve, notes=payload.notes
        )
    except approval_chain_service.ApprovalChainError as exc:
        raise HTTPException(status_code=403, detail=str(exc))

    device = db.get(Device, cr.device_id)
    if stage.status == ApprovalStageStatus.REJECTED:
        cr.status = ChangeStatus.REJECTED
        db.commit()
        audit_service.record_event(
            db, actor=current_user.email, tenant_id=current_user.tenant_id, action=f"Rejected at {stage.stage_type.value}", result="Rejected",
            device_hostname=device.hostname if device else None, change_request_id=cr.id, detail=payload.notes,
        )
        event_bus.publish_event(
            "change_request_status_changed", status=cr.status.value, change_request_id=str(cr.id)
        )
    else:
        audit_service.record_event(
            db, actor=current_user.email, tenant_id=current_user.tenant_id, action=f"Approved at {stage.stage_type.value}", result="Approved",
            device_hostname=device.hostname if device else None, change_request_id=cr.id, detail=payload.notes,
        )

    return get_approval_chain(cr_id, db, current_user, tenant_id)


@router.post("/{cr_id}/approve", response_model=ChangeRequestRead)
def approve_change_request(
    cr_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    tenant_id=Depends(get_tenant_scope),
):
    """Approves a pending change request and enqueues the deployment
    pipeline (Snapshot -> Deploy -> Health Monitor -> Success/Rollback) as
    background Celery task(s) -- one per target device, run concurrently
    (SRS 6.6) -- rather than blocking this request until deployment
    finishes. Only Network Administrators may approve (RBAC, FR-1/FR-3).

    Returns immediately with status "approved"; poll GET /change-requests/{id}
    or GET /deployments?change_request_id={id} for progress.
    """
    if current_user.role not in APPROVER_ROLES:
        raise HTTPException(status_code=403, detail="Only Network Administrators may approve change requests")

    cr = _get_scoped_change_request(db, cr_id, tenant_id)
    if cr.status != ChangeStatus.PENDING_APPROVAL:
        raise HTTPException(status_code=400, detail=f"Cannot approve a request in status '{cr.status.value}'")

    # Self-approval defense (Section 11 / Section 20 test checklist).
    # Previously this was only enforced inside the role-chain branch
    # (approval_chain_service._act, for CRs that have a chain) and the
    # dual-approval "same admin twice" check below (for Critical-Risk /
    # blast-radius CRs) -- a routine low/medium-risk CR with neither a
    # chain nor requires_dual_approval had NO check at all here, so its
    # own submitter could approve it. The Device Gateway's validator.py
    # independently re-checks this too (defense-in-depth, in case this
    # check has a bug), but that was never meant to be the ONLY check --
    # see its own comment ("Even if the API's own approval endpoint has
    # a bug..."), which presumes an API-level check exists in the first
    # place.
    if cr.submitted_by == current_user.id:
        raise HTTPException(status_code=403, detail="You cannot approve a change request you submitted yourself.")

    # Role-based approval chain (segregation of duties): if this CR has a
    # chain (Peer Review -> Manager Sign-off -> Admin Approval, see
    # approval_chain_service.decide_chain), the earlier stages must be
    # cleared -- by other people, in their required roles -- via
    # POST /change-requests/{id}/approval-chain/act before a Network
    # Administrator's call here can do anything. This mirrors the
    # ADMIN_APPROVAL stage itself, so acting on that stage and calling
    # this endpoint are two views of the same final step, not two
    # separate approvals to collect.
    chain = approval_chain_service.get_chain(db, cr.id)
    if chain:
        pending = approval_chain_service.current_stage(db, cr.id)
        if pending is not None and pending.stage_type != ApprovalStageType.ADMIN_APPROVAL:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"This change request requires {pending.stage_type.value.replace('_', ' ')} "
                    "before Network Administrator approval. See GET "
                    f"/change-requests/{cr.id}/approval-chain."
                ),
            )
        if any(s.status == ApprovalStageStatus.REJECTED for s in chain):
            raise HTTPException(
                status_code=409, detail="This change request's approval chain was rejected at an earlier stage."
            )
        if pending is not None and pending.stage_type == ApprovalStageType.ADMIN_APPROVAL:
            # Acting here also resolves the chain's final stage, so the
            # chain and cr.status/approved_by never disagree about
            # whether this change is approved.
            try:
                approval_chain_service.act_on_current_stage(db, cr, current_user, approve=True)
            except approval_chain_service.ApprovalChainError as exc:
                raise HTTPException(status_code=403, detail=str(exc))

    device = db.get(Device, cr.device_id)
    reason = cr.dual_approval_reason or "Critical Risk"

    # Dual approval (AI Configuration Analyzer, SRS 6.2 / FR-6, extended to
    # blast radius): a single approval is not enough. The first Network
    # Administrator's approval is recorded but does NOT move the request
    # out of PENDING_APPROVAL or enqueue deployment; a *different* Network
    # Administrator must approve again to finalize it. Triggered either by
    # Critical Risk classification or by additional_device_ids fanning the
    # change out past RISK_BLAST_RADIUS_DUAL_APPROVAL_THRESHOLD devices --
    # see cr.dual_approval_reason / app.api.change_requests.create_change_request.
    #
    # Skipped entirely when a role-based approval chain exists (`chain`
    # above): the chain already enforces two-person integrity with
    # stronger segregation of duties (distinct *roles*, not just two
    # people holding the same role) -- running both mechanisms would
    # require a third person for no added safety.
    if not chain and cr.requires_dual_approval and cr.first_approved_by is None:
        cr.first_approved_by = current_user.id
        cr.first_approved_at = datetime.now(timezone.utc)
        db.commit()
        db.refresh(cr)

        audit_service.record_event(
            db, actor=current_user.email, tenant_id=current_user.tenant_id, action=f"First Approval ({reason})",
            result="Awaiting Second Approval",
            device_hostname=device.hostname if device else None, change_request_id=cr.id,
            detail=f"{reason}: a second, different Network Administrator must approve before deployment.",
        )
        event_bus.publish_event(
            "change_request_status_changed", status=cr.status.value, change_request_id=str(cr.id)
        )
        return _hydrate(db, [cr])[0]

    if not chain and cr.requires_dual_approval and cr.first_approved_by == current_user.id:
        raise HTTPException(
            status_code=400,
            detail=f"{reason}: the second approval must come from a different Network Administrator.",
        )

    # Fabric evidence gate (Section 20): a critical change (dual-approval
    # / emergency) may not finalize approval while its validation
    # evidence is not yet ANCHORED, when FABRIC_REQUIRED_FOR_CRITICAL_CHANGES
    # is set. FABRIC_UNAVAILABLE is never silently treated as VERIFIED --
    # this raises rather than proceeding. Skipped entirely when Fabric is
    # disabled (dev/local) so this never blocks environments that haven't
    # opted into the evidence layer.
    if settings.FABRIC_ENABLED and settings.FABRIC_REQUIRED_FOR_CRITICAL_CHANGES and fabric_service.is_critical_change(cr):
        validation_evidence = [
            e for e in fabric_service.get_evidence_for_change_request(db, cr.id)
            if e.evidence_type == EvidenceType.CHANGE_VALIDATION
        ]
        latest = validation_evidence[-1] if validation_evidence else None
        if latest is None or latest.anchor_status != AnchorStatus.ANCHORED:
            audit_service.record_event(
                db, actor=current_user.email, tenant_id=current_user.tenant_id,
                action="Approval Blocked — Fabric Evidence Not Anchored", result="Blocked",
                device_hostname=device.hostname if device else None, change_request_id=cr.id,
                detail=f"anchor_status={latest.anchor_status.value if latest else 'NONE'}",
            )
            raise HTTPException(
                status_code=409,
                detail=(
                    "This critical change's validation evidence has not been anchored to Hyperledger "
                    "Fabric yet (FABRIC_REQUIRED_FOR_CRITICAL_CHANGES=true). Retry once anchoring "
                    "completes, or check GET /api/v1/change-requests/{id}/evidence."
                ),
            )

    cr.status = ChangeStatus.APPROVED
    cr.approved_by = current_user.id
    cr.approved_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(cr)

    try:
        fabric_service.anchor_evidence(
            db,
            evidence_type=EvidenceType.CHANGE_APPROVED,
            change_request=cr,
            device=device,
            actor_subject=current_user.email,
            previous_evidence=next(
                (
                    e for e in reversed(fabric_service.get_evidence_for_change_request(db, cr.id))
                    if e.evidence_type == EvidenceType.CHANGE_VALIDATION
                ),
                None,
            ),
            fields={"decision": "APPROVED", "approver_subject": current_user.email},
        )
    except Exception:  # noqa: BLE001 -- evidence anchoring is additive, never blocks approval
        logger.exception("Fabric approval-evidence anchoring failed for change request %s", cr.id)

    action = (
        "Approved (Peer Review + Manager Sign-off + Admin Approval chain complete)"
        if chain
        else (f"Approved (2nd of 2, {reason})" if cr.requires_dual_approval else "Approved")
    )
    audit_service.record_event(
        db, actor=current_user.email, tenant_id=current_user.tenant_id, action=action, result="Approved",
        device_hostname=device.hostname if device else None, change_request_id=cr.id,
    )
    event_bus.publish_event("change_request_status_changed", status=cr.status.value, change_request_id=str(cr.id))

    # Maintenance window enforcement (SRS change-freeze / compliance
    # requirement): maintenance_window_start/end have been captured on the
    # change request since submission but, until now, were never actually
    # checked -- approving a change enqueued its deployment immediately
    # regardless of the declared window, so nothing stopped a change from
    # firing outside a scheduled freeze/maintenance period.
    #
    # A change with no window declared deploys immediately, same as
    # before (not every shop declares one). One with a window:
    #   - already within it right now -> deploy immediately, as before.
    #   - starts in the future -> APPROVED now, but the deployment task is
    #     scheduled via Celery's `eta` for the window's actual start
    #     instead of firing right away -- pre-approving ahead of a
    #     maintenance window is a normal workflow, deploying outside it
    #     is not.
    #   - has already ended -> approval is refused outright (422); the
    #     change must be resubmitted with a current window rather than
    #     silently deploying late outside its declared freeze period.
    now = datetime.now(timezone.utc)
    window_start = cr.maintenance_window_start
    window_end = cr.maintenance_window_end

    if window_end is not None and now > window_end:
        cr.status = ChangeStatus.APPROVED  # leave the approval on record...
        db.commit()
        audit_service.record_event(
            db, actor=current_user.email, tenant_id=current_user.tenant_id, action="Deployment Blocked — Maintenance Window Expired",
            result="Blocked", device_hostname=device.hostname if device else None, change_request_id=cr.id,
            detail=f"Window was {window_start} - {window_end}; approval happened at {now}.",
        )
        raise HTTPException(
            status_code=422,
            detail=(
                f"This change's maintenance window ({window_start} - {window_end}) has already passed. "
                "It has been recorded as approved, but deployment was not scheduled -- resubmit with a "
                "current maintenance window to deploy it."
            ),
        )

    # Alert-suppression tie-in: a declared window here only ever gated *when
    # the deployment task fires* above -- it never touched the separate
    # MaintenanceWindow table alert_service actually checks, so a device
    # being deployed to during its own approved change still paged NOC for
    # the alert noise that change caused. Auto-create a suppression window
    # per target device covering the same declared start/end; see
    # maintenance_window_service.sync_for_change_request for the no-op case
    # (no window declared) and cancel_for_change_request for the cleanup
    # side when a deployment ends up FAILED/ROLLED_BACK.
    windows = maintenance_window_service.sync_for_change_request(
        db, cr, target_device_ids(cr), actor_email=current_user.email
    )
    if windows:
        audit_service.record_event(
            db, actor=current_user.email, tenant_id=current_user.tenant_id, action="Alert Suppression Window Created", result="Created",
            device_hostname=device.hostname if device else None, change_request_id=cr.id,
            detail=f"{len(windows)} device(s) suppressed {window_start} - {window_end} for this change.",
        )

    if window_start is not None and now < window_start:
        run_deployment_pipeline_task.apply_async(
            args=[str(cr.id), current_user.email], eta=window_start
        )
        audit_service.record_event(
            db, actor=current_user.email, tenant_id=current_user.tenant_id, action="Deployment Scheduled For Maintenance Window", result="Scheduled",
            device_hostname=device.hostname if device else None, change_request_id=cr.id,
            detail=f"Scheduled for {window_start} (window ends {window_end}).",
        )
        return _hydrate(db, [cr])[0]

    run_deployment_pipeline_task.delay(str(cr.id), current_user.email)
    return _hydrate(db, [cr])[0]


@router.post("/{cr_id}/reject", response_model=ChangeRequestRead)
def reject_change_request(
    cr_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    tenant_id=Depends(get_tenant_scope),
):
    if current_user.role not in APPROVER_ROLES:
        raise HTTPException(status_code=403, detail="Only Network Administrators may reject change requests")

    cr = _get_scoped_change_request(db, cr_id, tenant_id)

    cr.status = ChangeStatus.REJECTED
    db.commit()
    db.refresh(cr)

    device = db.get(Device, cr.device_id)
    audit_service.record_event(
        db, actor=current_user.email, tenant_id=current_user.tenant_id, action="Rejected", result="Rejected",
        device_hostname=device.hostname if device else None, change_request_id=cr.id,
    )
    event_bus.publish_event("change_request_status_changed", status=cr.status.value, change_request_id=str(cr.id))

    # Section 3/9: best-effort CHANGE_REJECTED evidence anchor -- rejection is
    # an audit-significant event that closes the change lifecycle, so it
    # deserves a Fabric record just like CHANGE_APPROVED. Swallowed (never
    # blocks rejection) per the "evidence is additive" contract (Section 1).
    try:
        fabric_service.anchor_evidence(
            db,
            evidence_type=EvidenceType.CHANGE_REJECTED,
            change_request=cr,
            device=device,
            actor_subject=current_user.email,
            previous_evidence=next(
                (
                    e for e in reversed(fabric_service.get_evidence_for_change_request(db, cr.id))
                    if e.evidence_type == EvidenceType.CHANGE_VALIDATION
                ),
                None,
            ),
            fields={"decision": "REJECTED", "rejector_subject": current_user.email},
        )
    except Exception:  # noqa: BLE001 -- evidence anchoring is additive, never blocks rejection
        logger.exception("Fabric rejection-evidence anchoring failed for change request %s", cr.id)

    return _hydrate(db, [cr])[0]
