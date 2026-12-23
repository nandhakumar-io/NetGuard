"""Event intelligence tools: alerts, traps, logs, and event correlation."""
from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import desc
from sqlalchemy.orm import Session

from app.models.alert import Alert, AlertSeverity, AlertSource
from app.models.device import Device
from app.models.incident import Incident
from app.models.syslog_message import SyslogMessage
from app.services.ai_tools import ToolResult, ToolSpec


def _scoped_device_map(db: Session, tenant_id: uuid.UUID | None) -> dict[Any, Device]:
    q = db.query(Device)
    if tenant_id is not None:
        q = q.filter(Device.tenant_id == tenant_id)
    return {d.id: d for d in q.all()}


def get_active_alerts(
    db: Session,
    params: dict[str, Any],
    tenant_id: uuid.UUID | None = None,
) -> ToolResult:
    dev_map = _scoped_device_map(db, tenant_id)
    q = db.query(Alert).filter(Alert.resolved.is_(False), Alert.ignored_by_rule_id.is_(None))
    if tenant_id is not None:
        if not dev_map:
            return ToolResult(
                tool_name="get_active_alerts",
                category="event_intelligence",
                summary="No active alerts found in tenant scope.",
                data={"alerts": [], "total": 0, "by_severity": {}},
            )
        q = q.filter(Alert.device_id.in_(list(dev_map.keys())))

    alerts = q.order_by(desc(Alert.created_at)).limit(40).all()
    by_sev: dict[str, int] = {}
    items: list[dict[str, Any]] = []
    sources: list[dict[str, Any]] = []

    for a in alerts:
        sev = a.severity.value if hasattr(a.severity, "value") else str(a.severity)
        src = a.source.value if hasattr(a.source, "value") else str(a.source)
        by_sev[sev] = by_sev.get(sev, 0) + 1
        dev = dev_map.get(a.device_id)
        item = {
            "id": str(a.id),
            "device": dev.hostname if dev else None,
            "severity": sev,
            "source": src,
            "category": a.category,
            "message": a.message[:220],
            "suppressed": bool(a.suppressed),
            "root_cause_alert_id": str(a.root_cause_alert_id) if a.root_cause_alert_id else None,
            "occurrence_count": a.occurrence_count or 1,
        }
        items.append(item)
        sources.append({
            "source_type": "alert",
            "title": f"[{sev.upper()}] {a.category}" + (f" — {dev.hostname}" if dev else ""),
            "summary": a.message[:220],
            "url": "/alerts",
            "score": 9.5 if a.severity == AlertSeverity.CRITICAL else 7.0,
            "metadata": item,
        })

    summary = (
        f"Found {len(items)} active alert(s): "
        + (", ".join(f"{k}={v}" for k, v in sorted(by_sev.items())) if by_sev else "none")
        + "."
    )
    return ToolResult(
        tool_name="get_active_alerts",
        category="event_intelligence",
        summary=summary,
        data={"total": len(items), "by_severity": by_sev, "alerts": items[:20]},
        sources=sources[:12],
    )


def get_recent_logs_and_traps(
    db: Session,
    params: dict[str, Any],
    tenant_id: uuid.UUID | None = None,
) -> ToolResult:
    dev_map = _scoped_device_map(db, tenant_id)

    syslog_q = db.query(SyslogMessage)
    trap_q = db.query(Alert).filter(Alert.source == AlertSource.SNMP_TRAP)
    if tenant_id is not None:
        if not dev_map:
            return ToolResult(
                tool_name="get_recent_logs_and_traps",
                category="event_intelligence",
                summary="No scoped devices found for syslog/trap inspection.",
                data={"syslogs": [], "traps": []},
            )
        ids = list(dev_map.keys())
        syslog_q = syslog_q.filter(SyslogMessage.device_id.in_(ids))
        trap_q = trap_q.filter(Alert.device_id.in_(ids))

    syslogs = syslog_q.order_by(desc(SyslogMessage.received_at)).limit(20).all()
    traps = trap_q.order_by(desc(Alert.created_at)).limit(15).all()

    syslog_items = []
    trap_items = []
    sources = []

    for msg in syslogs:
        dev = dev_map.get(msg.device_id)
        sev = msg.severity.name if hasattr(msg.severity, "name") else str(msg.severity)
        item = {
            "device": dev.hostname if dev else msg.source_ip,
            "severity": sev,
            "tag": msg.tag,
            "message": (msg.message or "")[:200],
            "correlated_category": msg.correlated_category,
            "received_at": msg.received_at.isoformat() if msg.received_at else None,
        }
        syslog_items.append(item)
        sources.append({
            "source_type": "syslog",
            "title": f"Syslog [{sev}] {item['device']}",
            "summary": item["message"],
            "url": "/syslog",
            "score": 6.5 if msg.correlated_category else 5.0,
            "metadata": item,
        })

    for t in traps:
        dev = dev_map.get(t.device_id)
        item = {
            "device": dev.hostname if dev else None,
            "category": t.category,
            "message": (t.message or "")[:200],
            "resolved": bool(t.resolved),
            "created_at": t.created_at.isoformat() if t.created_at else None,
        }
        trap_items.append(item)
        sources.append({
            "source_type": "snmp_trap",
            "title": f"SNMP Trap: {t.category}" + (f" — {dev.hostname}" if dev else ""),
            "summary": item["message"],
            "url": "/alerts",
            "score": 7.5,
            "metadata": item,
        })

    summary = f"Retrieved {len(syslog_items)} recent syslog message(s) and {len(trap_items)} SNMP trap alert(s)."
    return ToolResult(
        tool_name="get_recent_logs_and_traps",
        category="event_intelligence",
        summary=summary,
        data={"syslogs": syslog_items[:15], "traps": trap_items[:15]},
        sources=sources[:12],
    )


def get_event_correlation(
    db: Session,
    params: dict[str, Any],
    tenant_id: uuid.UUID | None = None,
) -> ToolResult:
    dev_map = _scoped_device_map(db, tenant_id)
    alert_q = db.query(Alert).filter(Alert.resolved.is_(False))
    if tenant_id is not None and dev_map:
        alert_q = alert_q.filter(Alert.device_id.in_(list(dev_map.keys())))
    elif tenant_id is not None and not dev_map:
        return ToolResult(
            tool_name="get_event_correlation",
            category="event_intelligence",
            summary="No correlated events in tenant scope.",
            data={"root_causes": [], "suppressed_count": 0, "open_incidents": []},
        )

    alerts = alert_q.all()
    by_id = {a.id: a for a in alerts}
    children: dict[uuid.UUID, list[Alert]] = {}
    suppressed_count = 0
    for a in alerts:
        if a.suppressed:
            suppressed_count += 1
        if a.root_cause_alert_id:
            children.setdefault(a.root_cause_alert_id, []).append(a)

    root_causes = []
    sources = []
    for root_id, downstream in sorted(children.items(), key=lambda kv: len(kv[1]), reverse=True):
        root = by_id.get(root_id)
        root_dev = dev_map.get(root.device_id) if root else None
        item = {
            "root_alert_id": str(root_id),
            "root_device": root_dev.hostname if root_dev else None,
            "root_category": root.category if root else "Unknown",
            "downstream_suppressed_count": len(downstream),
            "impacted_devices": sorted({
                dev_map[d.device_id].hostname for d in downstream if d.device_id in dev_map
            })[:10],
        }
        root_causes.append(item)
        sources.append({
            "source_type": "event_correlation",
            "title": f"Root Cause: {item['root_category']}" + (f" ({item['root_device']})" if item["root_device"] else ""),
            "summary": f"Suppresses {len(downstream)} downstream alert(s).",
            "url": "/alerts",
            "score": 9.0,
            "metadata": item,
        })

    open_incidents = []
    try:
        inc_rows = db.query(Incident).order_by(desc(Incident.created_at)).limit(10).all()
        for inc in inc_rows:
            status_val = inc.status.value if hasattr(inc.status, "value") else str(inc.status)
            if status_val.lower() in ("resolved", "closed"):
                continue
            open_incidents.append({
                "id": str(inc.id),
                "title": getattr(inc, "title", None) or str(inc.id),
                "status": status_val,
            })
    except Exception:  # noqa: BLE001
        pass

    summary = (
        f"Event correlation found {len(root_causes)} root-cause group(s), "
        f"{suppressed_count} suppressed alert(s), and {len(open_incidents)} open incident(s)."
    )
    return ToolResult(
        tool_name="get_event_correlation",
        category="event_intelligence",
        summary=summary,
        data={
            "root_causes": root_causes[:10],
            "suppressed_count": suppressed_count,
            "open_incidents": open_incidents[:10],
        },
        sources=sources[:12],
    )


def get_config_and_drift(
    db: Session,
    params: dict[str, Any],
    tenant_id: uuid.UUID | None = None,
) -> ToolResult:
    from app.models.config_drift import ConfigDrift
    from app.models.snapshot import ConfigSnapshot
    from app.services import rag_chat_service
    from app.services.snapshot_service import decrypt_config

    dev_map = _scoped_device_map(db, tenant_id)
    drift_q = db.query(ConfigDrift)
    snap_q = db.query(ConfigSnapshot)
    if tenant_id is not None:
        if not dev_map:
            return ToolResult(
                tool_name="get_config_and_drift",
                category="event_intelligence",
                summary="No scoped devices found for config drift inspection.",
                data={"drifts": [], "snapshots": []},
            )
        ids = list(dev_map.keys())
        drift_q = drift_q.filter(ConfigDrift.device_id.in_(ids))
        snap_q = snap_q.filter(ConfigSnapshot.device_id.in_(ids))

    drifts = drift_q.order_by(desc(ConfigDrift.detected_at)).limit(20).all()
    snaps = snap_q.order_by(desc(ConfigSnapshot.created_at)).limit(5).all()

    drift_items = []
    sources = []
    for dr in drifts:
        dev = dev_map.get(dr.device_id)
        item = {
            "device": dev.hostname if dev else str(dr.device_id),
            "severity": dr.severity.value if hasattr(dr.severity, "value") else str(dr.severity),
            "status": dr.status.value if hasattr(dr.status, "value") else str(dr.status),
            "compliance_score": dr.compliance_score,
            "summary": dr.ai_summary or "",
            "cli_diff": (dr.cli_diff or "")[:500],
            "unattributed": bool(dr.unattributed),
            "detected_at": dr.detected_at.isoformat() if dr.detected_at else None,
        }
        drift_items.append(item)
        if len(sources) < 8:
            sources.append({
                "source_type": "config_drift",
                "title": f"Config Drift [{item['severity'].upper()}] — {item['device']}",
                "summary": item["summary"] or f"Compliance score {item['compliance_score']}/100, status {item['status']}.",
                "url": "/drift",
                "score": 8.0,
                "metadata": {"device": item["device"], "compliance_score": item["compliance_score"]},
            })

    snap_items = []
    for s in snaps:
        dev = dev_map.get(s.device_id)
        excerpt = ""
        try:
            raw = getattr(s, "config_encrypted", None)
            if raw:
                excerpt = rag_chat_service.redact_secrets(decrypt_config(raw))[:400]
        except Exception:  # noqa: BLE001
            excerpt = ""
        snap_items.append({
            "id": str(s.id),
            "device": dev.hostname if dev else str(s.device_id),
            "created_at": s.created_at.isoformat() if getattr(s, "created_at", None) else None,
            "excerpt": excerpt,
        })

    return ToolResult(
        tool_name="get_config_and_drift",
        category="event_intelligence",
        summary=f"Found {len(drift_items)} config drift record(s) and {len(snap_items)} recent config snapshot(s) (secrets redacted).",
        data={"drifts": drift_items, "snapshots": snap_items},
        sources=sources,
    )


def get_change_requests_and_deployments(
    db: Session,
    params: dict[str, Any],
    tenant_id: uuid.UUID | None = None,
) -> ToolResult:
    from app.models.change_request import ChangeRequest

    crs = db.query(ChangeRequest).order_by(desc(ChangeRequest.created_at)).limit(20).all()
    items = []
    sources = []
    for cr in crs:
        status_val = cr.status.value if hasattr(cr.status, "value") else str(cr.status)
        item = {
            "id": str(cr.id),
            "title": getattr(cr, "title", None) or str(cr.id),
            "status": status_val,
            "risk_score": cr.risk_score,
            "risk_classification": cr.risk_classification,
            "policy_validation_status": cr.policy_validation_status,
            "batfish_validation_status": cr.batfish_validation_status,
            "combined_validation_status": cr.combined_validation_status,
            "config_diff_summary": (cr.config_diff_summary or "")[:240],
            "created_at": cr.created_at.isoformat() if cr.created_at else None,
        }
        items.append(item)
        if len(sources) < 8:
            sources.append({
                "source_type": "change_request",
                "title": f"CR: {item['title']} [{status_val}]",
                "summary": f"Risk: {cr.risk_classification or 'n/a'} ({cr.risk_score or 'n/a'}), OPA: {cr.policy_validation_status or 'n/a'}, Batfish: {cr.batfish_validation_status or 'n/a'}.",
                "url": "/change-requests",
                "score": 7.5,
                "metadata": item,
            })
    return ToolResult(
        tool_name="get_change_requests_and_deployments",
        category="event_intelligence",
        summary=f"Retrieved {len(items)} recent change request(s) with risk, OPA, and Batfish validation statuses.",
        data={"change_requests": items},
        sources=sources,
    )


def get_alert_runbooks(
    db: Session,
    params: dict[str, Any],
    tenant_id: uuid.UUID | None = None,
) -> ToolResult:
    from app.models.alert_runbook import AlertRunbook

    rows = db.query(AlertRunbook).order_by(desc(AlertRunbook.updated_at)).limit(25).all()
    items = []
    sources = []
    for rb in rows:
        item = {
            "id": str(rb.id),
            "category": rb.category,
            "title": rb.title,
            "url": rb.url,
            "notes": (rb.notes or "")[:300],
            "remediation_label": rb.remediation_label,
            "advisory_only": True,
        }
        items.append(item)
        if len(sources) < 8:
            sources.append({
                "source_type": "alert_runbook",
                "title": f"Runbook: {rb.title} ({rb.category})",
                "summary": item["notes"] or f"Reference runbook: {rb.url}",
                "url": "/alert-runbooks",
                "score": 7.0,
                "metadata": item,
            })
    return ToolResult(
        tool_name="get_alert_runbooks",
        category="event_intelligence",
        summary=f"Retrieved {len(items)} troubleshooting runbook(s) (read-only guidance).",
        data={"runbooks": items},
        sources=sources,
    )


def get_audit_and_operations(
    db: Session,
    params: dict[str, Any],
    tenant_id: uuid.UUID | None = None,
) -> ToolResult:
    from app.models.audit_log import AuditLog
    from app.models.maintenance_window import MaintenanceWindow
    from app.models.protocol_operation import ProtocolOperation

    dev_map = _scoped_device_map(db, tenant_id)
    audits = db.query(AuditLog).order_by(desc(AuditLog.created_at)).limit(15).all()
    ops_q = db.query(ProtocolOperation).filter(ProtocolOperation.success.is_(False))
    if tenant_id is not None and dev_map:
        ops_q = ops_q.filter(ProtocolOperation.device_id.in_(list(dev_map.keys())))
    failed_ops = ops_q.order_by(desc(ProtocolOperation.created_at)).limit(15).all()
    windows = db.query(MaintenanceWindow).limit(10).all()

    audit_items = [
        {
            "action": getattr(a, "action", None),
            "actor": getattr(a, "actor", None) or getattr(a, "user_email", None),
            "resource": getattr(a, "resource", None) or getattr(a, "target", None),
            "created_at": a.created_at.isoformat() if getattr(a, "created_at", None) else None,
        }
        for a in audits
    ]
    op_items = [
        {
            "device": dev_map[o.device_id].hostname if o.device_id in dev_map else str(o.device_id),
            "protocol": o.protocol.value if hasattr(o.protocol, "value") else str(o.protocol),
            "operation": o.operation,
            "error_message": (o.error_message or "")[:200],
            "created_at": o.created_at.isoformat() if o.created_at else None,
        }
        for o in failed_ops
    ]
    win_items = [
        {"name": w.name, "reason": w.reason}
        for w in windows
    ]

    sources = [
        {
            "source_type": "protocol_failure",
            "title": f"Failed {o['protocol']} op: {o['operation']} ({o['device']})",
            "summary": o["error_message"] or "Operation failed.",
            "url": "/audit",
            "score": 7.5,
            "metadata": o,
        }
        for o in op_items[:6]
    ]
    return ToolResult(
        tool_name="get_audit_and_operations",
        category="event_intelligence",
        summary=f"Retrieved {len(audit_items)} audit log(s), {len(op_items)} failed protocol op(s), and {len(win_items)} maintenance window(s).",
        data={"audit_logs": audit_items, "failed_protocol_ops": op_items, "maintenance_windows": win_items},
        sources=sources,
    )


def get_evidence_and_backups(
    db: Session,
    params: dict[str, Any],
    tenant_id: uuid.UUID | None = None,
) -> ToolResult:
    from app.models.backup_job import BackupJob

    jobs = db.query(BackupJob).order_by(desc(BackupJob.started_at)).limit(10).all()
    items = [
        {
            "id": str(j.id),
            "status": j.status,
            "size_bytes": j.size_bytes,
            "includes_metrics": bool(j.includes_metrics),
            "error_message": (j.error_message or "")[:200],
            "started_at": j.started_at.isoformat() if j.started_at else None,
            "duration_seconds": j.duration_seconds,
        }
        for j in jobs
    ]
    sources = [
        {
            "source_type": "backup_job",
            "title": f"Backup job [{j['status']}]",
            "summary": j["error_message"] or f"Size {j['size_bytes'] or 0} bytes, duration {j['duration_seconds'] or 'n/a'}s.",
            "url": "/backups",
            "score": 6.0 if j["status"] == "completed" else 8.0,
            "metadata": j,
        }
        for j in items[:5]
    ]
    return ToolResult(
        tool_name="get_evidence_and_backups",
        category="event_intelligence",
        summary=f"Retrieved {len(items)} recent backup job record(s).",
        data={"backups": items},
        sources=sources,
    )


TOOLS: tuple[ToolSpec, ...] = (
    ToolSpec(
        name="get_active_alerts",
        category="event_intelligence",
        description="List active unresolved alerts grouped by severity and device.",
        keywords=("alert", "alerts", "critical", "warning", "alarm", "alarms", "incident", "issue", "issues"),
        fn=get_active_alerts,
    ),
    ToolSpec(
        name="get_recent_logs_and_traps",
        category="event_intelligence",
        description="Fetch recent syslog entries and SNMP trap events.",
        keywords=("log", "logs", "syslog", "trap", "traps", "snmp", "event", "events", "message"),
        fn=get_recent_logs_and_traps,
    ),
    ToolSpec(
        name="get_event_correlation",
        category="event_intelligence",
        description="Identify correlated root-cause alerts, suppressed downstream alerts, and open incidents.",
        keywords=("correlate", "correlation", "root", "cause", "rca", "suppressed", "storm", "incident", "incidents"),
        fn=get_event_correlation,
    ),
    ToolSpec(
        name="get_config_and_drift",
        category="event_intelligence",
        description="Read config drift detections, compliance scores, CLI diffs, and redacted config snapshots.",
        keywords=("config", "configuration", "drift", "compliance", "snapshot", "diff", "acl", "vlan", "running-config"),
        fn=get_config_and_drift,
    ),
    ToolSpec(
        name="get_change_requests_and_deployments",
        category="event_intelligence",
        description="Inspect recent change requests, risk scores, OPA policy checks, and Batfish validation status.",
        keywords=("change", "changes", "cr", "deploy", "deployment", "approval", "batfish", "opa", "policy", "risk"),
        fn=get_change_requests_and_deployments,
    ),
    ToolSpec(
        name="get_alert_runbooks",
        category="event_intelligence",
        description="Look up operator troubleshooting runbooks (read-only guidance only).",
        keywords=("runbook", "runbooks", "playbook", "troubleshoot", "remediate", "fix", "how to", "suggest"),
        fn=get_alert_runbooks,
    ),
    ToolSpec(
        name="get_audit_and_operations",
        category="event_intelligence",
        description="Read recent audit logs, failed NETCONF/RESTCONF/SSH/gNMI operations, and maintenance windows.",
        keywords=("audit", "netconf", "restconf", "ssh", "gnmi", "maintenance", "window", "failed", "operation", "who changed"),
        fn=get_audit_and_operations,
    ),
    ToolSpec(
        name="get_evidence_and_backups",
        category="event_intelligence",
        description="Check database/metrics backup job statuses and failure messages.",
        keywords=("backup", "backups", "restore", "archive", "evidence"),
        fn=get_evidence_and_backups,
    ),
)
