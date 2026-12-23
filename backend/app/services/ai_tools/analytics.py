"""Analytics tools: trends, baselines, and anomaly detection."""
from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy.orm import Session

from app.models.device import Device
from app.services import anomaly_service, health_service, syslog_service
from app.services.ai_tools import ToolResult, ToolSpec


def _scoped_devices(db: Session, tenant_id: uuid.UUID | None, device_hint: str | None = None) -> list[Device]:
    q = db.query(Device)
    if tenant_id is not None:
        q = q.filter(Device.tenant_id == tenant_id)
    devices = q.all()
    if device_hint:
        low = device_hint.lower()
        matched = [
            d for d in devices
            if low in (d.hostname or "").lower() or low in (d.ip_address or "").lower()
        ]
        if matched:
            return matched
    return devices[:15]


def get_anomaly_findings(
    db: Session,
    params: dict[str, Any],
    tenant_id: uuid.UUID | None = None,
) -> ToolResult:
    devices = _scoped_devices(db, tenant_id, device_hint=params.get("device_hint"))
    findings: list[dict[str, Any]] = []
    sources: list[dict[str, Any]] = []

    for dev in devices:
        try:
            dev_findings = anomaly_service.check_device_for_anomalies(db, dev)
        except Exception:  # noqa: BLE001
            continue
        for f in dev_findings:
            item = {
                "device_id": str(dev.id),
                "hostname": dev.hostname,
                "metric": f.metric,
                "latest_value": round(float(f.latest_value), 2),
                "baseline_mean": round(float(f.baseline_mean), 2),
                "baseline_stddev": round(float(f.baseline_stddev), 2),
                "z_score": round(float(f.z_score), 2),
                "sample_count": f.sample_count,
            }
            findings.append(item)
            sources.append({
                "source_type": "anomaly",
                "title": f"Anomaly: {dev.hostname} {f.metric} (z={item['z_score']})",
                "summary": (
                    f"Latest {item['latest_value']} vs baseline {item['baseline_mean']} "
                    f"± {item['baseline_stddev']} ({item['sample_count']} samples)."
                ),
                "url": f"/devices/{dev.id}",
                "score": 9.0,
                "metadata": item,
            })

    summary = (
        f"Checked {len(devices)} device(s) against 14-day hour-of-day baselines; "
        f"detected {len(findings)} statistical anomaly finding(s)."
    )
    return ToolResult(
        tool_name="get_anomaly_findings",
        category="analytics",
        summary=summary,
        data={"checked_devices": len(devices), "findings": findings[:20]},
        sources=sources[:12],
    )


def get_syslog_rate_anomalies(
    db: Session,
    params: dict[str, Any],
    tenant_id: uuid.UUID | None = None,
) -> ToolResult:
    try:
        anomalies = syslog_service.detect_message_rate_anomalies(db) or []
    except Exception:  # noqa: BLE001
        anomalies = []

    sources = [
        {
            "source_type": "syslog_anomaly",
            "title": f"Syslog spike: {a.get('hostname') or a.get('source_ip') or 'device'}",
            "summary": f"Recent rate {a.get('recent_rate')} vs baseline {a.get('baseline_rate')} ({a.get('ratio')}x).",
            "url": "/syslog",
            "score": 8.0,
            "metadata": a,
        }
        for a in anomalies[:10]
    ]
    return ToolResult(
        tool_name="get_syslog_rate_anomalies",
        category="analytics",
        summary=f"Detected {len(anomalies)} syslog message-rate anomaly spike(s).",
        data={"anomalies": anomalies[:15]},
        sources=sources,
    )


def get_bandwidth_trends_and_anomalies(
    db: Session,
    params: dict[str, Any],
    tenant_id: uuid.UUID | None = None,
) -> ToolResult:
    minutes = int(params.get("minutes") or 60)
    try:
        bw_anomalies = health_service.detect_bandwidth_anomalies(db) or []
    except Exception:  # noqa: BLE001
        bw_anomalies = []
    try:
        series = health_service.bandwidth_timeseries(db, minutes=minutes, bucket_minutes=5) or []
    except Exception:  # noqa: BLE001
        series = []

    sources = []
    for a in bw_anomalies[:8]:
        sources.append({
            "source_type": "bandwidth_anomaly",
            "title": f"Bandwidth anomaly: {a.get('host') or a.get('ip') or 'host'}",
            "summary": f"Traffic deviation detected against rolling baseline: {a}",
            "url": "/traffic",
            "score": 8.0,
            "metadata": a,
        })
    if series:
        sources.append({
            "source_type": "bandwidth_trend",
            "title": f"Bandwidth trend (last {minutes}m)",
            "summary": f"Collected {len(series)} 5-minute time-series bucket(s).",
            "url": "/traffic",
            "score": 5.5,
            "metadata": {"buckets": len(series)},
        })

    return ToolResult(
        tool_name="get_bandwidth_trends_and_anomalies",
        category="analytics",
        summary=f"Analyzed {len(series)} bandwidth bucket(s) over {minutes}m; found {len(bw_anomalies)} bandwidth anomaly(ies).",
        data={"minutes": minutes, "buckets": series[-12:], "anomalies": bw_anomalies[:15]},
        sources=sources[:12],
    )


def get_troubleshooting_advisor(
    db: Session,
    params: dict[str, Any],
    tenant_id: uuid.UUID | None = None,
) -> ToolResult:
    """Cross-domain read-only troubleshooter.

    Correlates unhealthy devices, active critical alerts, recent config drift,
    and matching runbooks to produce structured diagnostic hypotheses and
    safe, read-only operator suggestions.
    """
    from sqlalchemy import desc

    from app.models.alert import Alert, AlertSeverity
    from app.models.alert_runbook import AlertRunbook
    from app.models.config_drift import ConfigDrift
    from app.models.device import DeviceStatus

    devices = _scoped_devices(db, tenant_id, device_hint=params.get("device_hint"))
    dev_map = {d.id: d for d in devices}
    unhealthy = [d for d in devices if d.status in (DeviceStatus.OFFLINE, DeviceStatus.DEGRADED)]

    alert_q = db.query(Alert).filter(Alert.resolved.is_(False), Alert.severity == AlertSeverity.CRITICAL)
    drift_q = db.query(ConfigDrift)
    if tenant_id is not None and dev_map:
        ids = list(dev_map.keys())
        alert_q = alert_q.filter(Alert.device_id.in_(ids))
        drift_q = drift_q.filter(ConfigDrift.device_id.in_(ids))

    critical_alerts = alert_q.order_by(desc(Alert.created_at)).limit(10).all()
    recent_drifts = drift_q.order_by(desc(ConfigDrift.detected_at)).limit(10).all()
    alert_categories = {a.category for a in critical_alerts if a.category}
    runbooks = db.query(AlertRunbook).filter(AlertRunbook.category.in_(list(alert_categories))).all() if alert_categories else []

    hypotheses: list[str] = []
    safe_next_steps: list[str] = []

    if unhealthy:
        names = ", ".join(d.hostname for d in unhealthy[:5])
        hypotheses.append(f"{len(unhealthy)} device(s) unreachable/degraded ({names}).")
        safe_next_steps.append("Run a topology path trace and verify upstream chokepoint links/interfaces.")
        safe_next_steps.append("Check recent SNMP reachability and ICMP/TCP latency before escalating.")
    if recent_drifts:
        drift_devs = sorted({dev_map[dr.device_id].hostname for dr in recent_drifts if dr.device_id in dev_map})
        if drift_devs:
            hypotheses.append(f"Recent config drift detected on: {', '.join(drift_devs[:5])}.")
            safe_next_steps.append("Inspect config diffs against the last golden snapshot (read-only) before proposing a rollback CR.")
    if critical_alerts:
        hypotheses.append(f"{len(critical_alerts)} active CRITICAL alert(s) across categories: {', '.join(sorted(alert_categories))}.")
        safe_next_steps.append("Check event correlation to separate root-cause alerts from suppressed downstream noise.")
    if runbooks:
        safe_next_steps.append("Review matching runbooks: " + ", ".join(rb.title for rb in runbooks[:4]) + ".")
    if not hypotheses:
        hypotheses.append("No immediate critical device-down, drift, or critical alert signals detected.")
        safe_next_steps.append("Check 14-day metric baselines and bandwidth trends for early warning anomalies.")

    sources = [
        {
            "source_type": "troubleshooting_advisor",
            "title": "Cross-Domain Diagnostic Plan (Read-Only)",
            "summary": f"{len(hypotheses)} hypothesis(es), {len(safe_next_steps)} safe suggested check(s).",
            "url": "/insights",
            "score": 9.0,
            "metadata": {"advisory_only": True},
        }
    ]
    return ToolResult(
        tool_name="get_troubleshooting_advisor",
        category="analytics",
        summary=" | ".join(hypotheses),
        data={
            "advisory_only": True,
            "hypotheses": hypotheses,
            "suggested_read_only_steps": safe_next_steps,
            "unhealthy_count": len(unhealthy),
            "critical_alert_count": len(critical_alerts),
            "recent_drift_count": len(recent_drifts),
            "matching_runbooks": [{"title": rb.title, "category": rb.category, "url": rb.url} for rb in runbooks[:6]],
        },
        sources=sources,
    )


def get_config_compliance_summary(
    db: Session,
    params: dict[str, Any],
    tenant_id: uuid.UUID | None = None,
) -> ToolResult:
    from app.services import compliance_rules_service

    data = compliance_rules_service.get_fleet_compliance_summary(db, tenant_id=tenant_id)
    summary = (
        f"Config compliance fleet score: {data['fleet_score']}% "
        f"({data['passing_devices']} passing, {data['failing_devices']} failing, "
        f"{data['without_backup']} without backup)."
        if data["fleet_score"] is not None
        else "No config backups available yet to evaluate compliance rules."
    )
    return ToolResult(
        tool_name="get_config_compliance_summary",
        category="analytics",
        summary=summary,
        data=data,
        sources=[{
            "source_type": "config_compliance",
            "title": "Rule-Based Config Compliance (Read-Only)",
            "summary": summary,
            "url": "/drift",
            "score": 9.0,
        }],
    )


def get_cve_eol_exposure(
    db: Session,
    params: dict[str, Any],
    tenant_id: uuid.UUID | None = None,
) -> ToolResult:
    from app.services import cve_service

    data = cve_service.get_fleet_exposure_summary(db, tenant_id=tenant_id)
    summary = (
        f"Offline CVE/EoL scan ({data['database_entries']} rules, mode={data['mode']}): "
        f"{data['affected_device_count']}/{data['total_devices']} devices at risk "
        f"({data['critical_cve_matches']} critical CVE matches, {data['high_cve_matches']} high, "
        f"{data['eol_device_count']} EoL, {data['eos_device_count']} EoS)."
    )
    return ToolResult(
        tool_name="get_cve_eol_exposure",
        category="analytics",
        summary=summary,
        data=data,
        sources=[{
            "source_type": "cve_eol",
            "title": "Offline CVE & EoL Exposure (Air-Gapped)",
            "summary": summary,
            "url": "/devices",
            "score": 9.5,
        }],
    )


TOOLS: tuple[ToolSpec, ...] = (
    ToolSpec(
        name="get_anomaly_findings",
        category="analytics",
        description="Compare live CPU/memory/interface metrics against 14-day hour-of-day baselines using z-scores.",
        keywords=("anomaly", "anomalies", "outlier", "baseline", "baselines", "z-score", "spike", "unusual", "drift"),
        fn=get_anomaly_findings,
    ),
    ToolSpec(
        name="get_syslog_rate_anomalies",
        category="analytics",
        description="Detect abnormal syslog volume spikes compared against historical message rates.",
        keywords=("syslog spike", "log spike", "volume", "burst", "noise", "flood"),
        fn=get_syslog_rate_anomalies,
    ),
    ToolSpec(
        name="get_bandwidth_trends_and_anomalies",
        category="analytics",
        description="Analyze flow bandwidth trends and detect traffic deviations against rolling baselines.",
        keywords=("trend", "trends", "bandwidth", "traffic", "throughput", "forecast", "growth", "congestion"),
        fn=get_bandwidth_trends_and_anomalies,
    ),
    ToolSpec(
        name="get_troubleshooting_advisor",
        category="analytics",
        description="Cross-domain read-only root-cause correlator and safe troubleshooting suggestion engine.",
        keywords=("troubleshoot", "diagnose", "debug", "suggest", "recommend", "why", "fix", "investigate", "help", "root cause", "next step"),
        fn=get_troubleshooting_advisor,
    ),
    ToolSpec(
        name="get_config_compliance_summary",
        category="analytics",
        description="Evaluate backed-up device configs against security hygiene rules (telnet, weak SNMP, HTTP, SSH v2, NTP, syslog, admin VLANs, banner).",
        keywords=("compliance", "telnet", "weak snmp", "community", "ntp", "syslog", "ssh v2", "banner", "hardening", "audit", "score"),
        fn=get_config_compliance_summary,
    ),
    ToolSpec(
        name="get_cve_eol_exposure",
        category="analytics",
        description="Check polled device OS versions against the offline air-gapped CVE and EoL/EoS database.",
        keywords=("cve", "cves", "vulnerability", "vulnerabilities", "vulnerable", "eol", "eos", "end of life", "end of support", "exploit", "security"),
        fn=get_cve_eol_exposure,
    ),
)
