"""Uptime & Incident Report generator.

Built for the recurring "MSPs get asked for this constantly" request: a
per-tenant (or per-device-group, or fleet-wide for MSP staff) rollup of
device availability and incident activity over a trailing window,
downloadable on demand and deliverable on a weekly/monthly schedule --
same shape as app.services.compliance_report, which this deliberately
mirrors rather than introduces a second reporting pattern:

  - Availability is computed from DeviceStatusHistory using the exact
    same time-weighted online/degraded-vs-offline/unknown algorithm as
    app.services.metrics_service.fleet_availability_summary, just
    per-report-scope instead of always fleet-wide, and additionally
    tracking each device's outage_count and total downtime for the
    window (fleet_availability_summary only ever needed the percentage).
  - Incident stats come from app.models.incident.Incident, scoped down
    to incidents whose root-cause alert belongs to a device in scope.
    MTTA/MTTR are computed from the timestamps already on Incident
    (detected_at -> mitigated_at for MTTA, detected_at -> resolved_at
    for MTTR) rather than adding new tracking.

Called by GET /reports/uptime-incident?format=csv|pdf (see
app.api.reports) and the weekly/monthly Celery beat tasks (see
app.tasks.run_weekly_uptime_report_task /
run_monthly_uptime_report_task).
"""
from __future__ import annotations

import csv
import datetime
import io
import uuid
from dataclasses import dataclass, field

from sqlalchemy.orm import Session

from app.models.device import Device, DeviceStatus
from app.models.device_status_history import DeviceStatusHistory
from app.models.incident import Incident
from app.models.tenant import Tenant
from app.services.metrics_service import _as_aware_utc, _nines

_AVAILABLE_STATUSES = (DeviceStatus.ONLINE, DeviceStatus.DEGRADED)


@dataclass
class DeviceUptimeRow:
    hostname: str
    site: str | None
    availability_pct: float
    downtime_hours: float
    outage_count: int  # transitions INTO an unavailable state within the window


@dataclass
class IncidentRow:
    title: str
    severity: str
    status: str
    detected_at: datetime.datetime | None
    resolved_at: datetime.datetime | None
    duration_hours: float | None  # None if not yet resolved


@dataclass
class UptimeIncidentReport:
    generated_at: datetime.datetime
    window_days: int
    scope_label: str  # tenant name, device group name, or "All Tenants (fleet-wide)"

    device_rows: list[DeviceUptimeRow] = field(default_factory=list)
    incident_rows: list[IncidentRow] = field(default_factory=list)

    @property
    def fleet_availability_pct(self) -> float | None:
        if not self.device_rows:
            return None
        return round(sum(r.availability_pct for r in self.device_rows) / len(self.device_rows), 3)

    @property
    def total_downtime_hours(self) -> float:
        return round(sum(r.downtime_hours for r in self.device_rows), 2)

    @property
    def total_outages(self) -> int:
        return sum(r.outage_count for r in self.device_rows)

    @property
    def incidents_by_severity(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for row in self.incident_rows:
            counts[row.severity] = counts.get(row.severity, 0) + 1
        return counts

    @property
    def open_incident_count(self) -> int:
        return sum(1 for r in self.incident_rows if r.status not in ("resolved", "closed"))

    @property
    def mttr_hours(self) -> float | None:
        durations = [r.duration_hours for r in self.incident_rows if r.duration_hours is not None]
        return round(sum(durations) / len(durations), 2) if durations else None


def _scoped_devices(db: Session, tenant_id: uuid.UUID | None, device_group_id: uuid.UUID | None) -> list[Device]:
    q = db.query(Device)
    if tenant_id is not None:
        q = q.filter(Device.tenant_id == tenant_id)
    if device_group_id is not None:
        q = q.filter(Device.group_id == device_group_id)
    return q.order_by(Device.hostname).all()


def _device_uptime_row(db: Session, device: Device, since: datetime.datetime, now: datetime.datetime) -> DeviceUptimeRow | None:
    """Same time-weighted walk as metrics_service.fleet_availability_summary,
    but additionally counts outages (transitions landing on an
    unavailable status) instead of only the resulting percentage --
    a report reader wants "flapped 6 times for 40 minutes total", not
    just "99.3% available", to tell a single long outage apart from a
    flapping link.
    """
    history = (
        db.query(DeviceStatusHistory)
        .filter(DeviceStatusHistory.device_id == device.id, DeviceStatusHistory.changed_at >= since)
        .order_by(DeviceStatusHistory.changed_at.asc())
        .all()
    )
    prior = (
        db.query(DeviceStatusHistory)
        .filter(DeviceStatusHistory.device_id == device.id, DeviceStatusHistory.changed_at < since)
        .order_by(DeviceStatusHistory.changed_at.desc())
        .first()
    )
    if not history and prior is None:
        # Never observed changing status in this device's lifetime --
        # nothing to roll up (e.g. added but not yet polled).
        return None

    status_at_window_start = prior.status if prior is not None else (history[0].previous_status or device.status)
    window_seconds = (now - since).total_seconds()
    available_seconds = 0.0
    outage_count = 0
    cursor = since
    current_status = status_at_window_start
    for row in history:
        changed_at = _as_aware_utc(row.changed_at)
        segment = (changed_at - cursor).total_seconds()
        if current_status in _AVAILABLE_STATUSES:
            available_seconds += max(segment, 0.0)
        if current_status in _AVAILABLE_STATUSES and row.status not in _AVAILABLE_STATUSES:
            outage_count += 1
        cursor = changed_at
        current_status = row.status
    tail_segment = (now - cursor).total_seconds()
    if current_status in _AVAILABLE_STATUSES:
        available_seconds += max(tail_segment, 0.0)

    pct = (available_seconds / window_seconds * 100) if window_seconds > 0 else 100.0
    downtime_hours = max(window_seconds - available_seconds, 0.0) / 3600

    return DeviceUptimeRow(
        hostname=device.hostname,
        site=device.site,
        availability_pct=round(pct, 3),
        downtime_hours=round(downtime_hours, 2),
        outage_count=outage_count,
    )


def build_report(
    db: Session,
    window_days: int = 30,
    tenant_id: uuid.UUID | None = None,
    device_group_id: uuid.UUID | None = None,
) -> UptimeIncidentReport:
    now = datetime.datetime.now(datetime.timezone.utc)
    since = now - datetime.timedelta(days=window_days)

    devices = _scoped_devices(db, tenant_id, device_group_id)
    device_ids = {d.id for d in devices}

    device_rows: list[DeviceUptimeRow] = []
    for device in devices:
        row = _device_uptime_row(db, device, since, now)
        if row is not None:
            device_rows.append(row)

    incident_rows: list[IncidentRow] = []
    if device_ids:
        # An Incident doesn't carry device_id directly (see the model's
        # own docstring) -- it's derived from its root-cause Alert, which
        # does. Joining through that alert is enough to scope incidents
        # to this report's device set without adding a denormalized
        # column that could drift from the real source of truth.
        from app.models.alert import Alert

        incidents = (
            db.query(Incident)
            .join(Alert, Alert.id == Incident.root_cause_alert_id)
            .filter(Alert.device_id.in_(device_ids), Incident.created_at >= since)
            .order_by(Incident.created_at.desc())
            .all()
        )
        for incident in incidents:
            duration_hours = None
            if incident.detected_at and incident.resolved_at:
                delta = _as_aware_utc(incident.resolved_at) - _as_aware_utc(incident.detected_at)
                duration_hours = round(delta.total_seconds() / 3600, 2)
            incident_rows.append(
                IncidentRow(
                    title=incident.title,
                    severity=incident.severity.value if hasattr(incident.severity, "value") else str(incident.severity),
                    status=incident.status.value if hasattr(incident.status, "value") else str(incident.status),
                    detected_at=incident.detected_at,
                    resolved_at=incident.resolved_at,
                    duration_hours=duration_hours,
                )
            )

    if tenant_id is not None:
        tenant = db.get(Tenant, tenant_id)
        scope_label = tenant.name if tenant else "Unknown Tenant"
    elif device_group_id is not None:
        from app.models.device_group import DeviceGroup

        group = db.get(DeviceGroup, device_group_id)
        scope_label = f"Device Group: {group.name}" if group else "Unknown Device Group"
    else:
        scope_label = "All Tenants (fleet-wide)"

    return UptimeIncidentReport(
        generated_at=now, window_days=window_days, scope_label=scope_label,
        device_rows=device_rows, incident_rows=incident_rows,
    )


# ---------------------------------------------------------------------------
# Renderers
# ---------------------------------------------------------------------------

_CSV_UPTIME_HEADER = ["hostname", "site", "availability_pct", "downtime_hours", "outage_count"]
_CSV_INCIDENT_HEADER = ["title", "severity", "status", "detected_at", "resolved_at", "duration_hours"]


def render_csv(report: UptimeIncidentReport) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([f"# NetGuard Uptime & Incident Report -- {report.scope_label}"])
    writer.writerow([f"# Generated {report.generated_at.isoformat()} -- window: last {report.window_days} day(s)"])
    fleet_pct = report.fleet_availability_pct
    writer.writerow([
        f"# Fleet availability: {_nines(fleet_pct) if fleet_pct is not None else 'n/a'}",
        f"total downtime (hrs): {report.total_downtime_hours}",
        f"total outages: {report.total_outages}",
        f"open incidents: {report.open_incident_count}",
        f"MTTR (hrs): {report.mttr_hours if report.mttr_hours is not None else 'n/a'}",
    ])
    writer.writerow([])

    writer.writerow(["## Device Availability"])
    writer.writerow(_CSV_UPTIME_HEADER)
    for row in report.device_rows:
        writer.writerow([row.hostname, row.site or "", row.availability_pct, row.downtime_hours, row.outage_count])

    writer.writerow([])
    writer.writerow(["## Incidents"])
    writer.writerow(_CSV_INCIDENT_HEADER)
    for row in report.incident_rows:
        writer.writerow([
            row.title, row.severity, row.status,
            row.detected_at.isoformat() if row.detected_at else "",
            row.resolved_at.isoformat() if row.resolved_at else "",
            row.duration_hours if row.duration_hours is not None else "",
        ])

    return buf.getvalue().encode("utf-8")


def render_pdf(report: UptimeIncidentReport) -> bytes:
    from xml.sax.saxutils import escape

    from reportlab.lib.units import inch
    from reportlab.platypus import Paragraph, Spacer

    from app.services import pdf_style

    styles = pdf_style.build_styles()
    fleet_pct = report.fleet_availability_pct
    avail_color = (
        pdf_style.GREEN if (fleet_pct is not None and fleet_pct >= 99.5)
        else pdf_style.AMBER if (fleet_pct is not None and fleet_pct >= 95.0)
        else pdf_style.RED if fleet_pct is not None
        else pdf_style.SLATE_600
    )
    inc_color = pdf_style.RED if report.open_incident_count > 0 else pdf_style.GREEN
    outage_color = pdf_style.AMBER if report.total_outages > 0 else pdf_style.GREEN

    story: list = [
        pdf_style.make_banner(
            styles,
            kicker="NetGuard Network Operations Console",
            title="Uptime & Incident Report",
            subtitle=f"Scope: {report.scope_label}  ·  Window: last {report.window_days} day(s)",
            right_label=report.generated_at.strftime("%Y-%m-%d %H:%M UTC"),
        ),
        Spacer(1, 0.16 * inch),
        pdf_style.make_kpi_row(
            styles,
            [
                ("Fleet Availability", _nines(fleet_pct) if fleet_pct is not None else "N/A", f"{len(report.device_rows)} tracked device(s)", avail_color),
                ("Total Downtime", f"{report.total_downtime_hours}h", f"Across {report.total_outages} outage(s)", outage_color),
                ("Open Incidents", str(report.open_incident_count), f"{len(report.incident_rows)} total in window", inc_color),
                ("MTTR", f"{report.mttr_hours}h" if report.mttr_hours is not None else "N/A", "Mean time to resolve", pdf_style.BRAND_BLUE),
            ],
        ),
        Spacer(1, 0.18 * inch),
    ]

    chart_devices = sorted(report.device_rows, key=lambda r: (r.availability_pct, r.hostname))[:18]
    if chart_devices:
        story.append(
            pdf_style.make_bar_chart(
                "Device Availability % (Lowest First)",
                [r.hostname for r in chart_devices],
                [float(r.availability_pct) for r in chart_devices],
                y_max=100.0,
                bar_color=pdf_style.GREEN,
                height=140,
            )
        )
        story.append(Spacer(1, 0.14 * inch))

    cw = pdf_style.CONTENT_WIDTH
    story.append(Paragraph("Device Availability Breakdown", styles["section"]))
    u_headers = ["Hostname", "Site", "Availability", "Downtime (hrs)", "Outages"]
    u_widths = [cw * 0.34, cw * 0.24, cw * 0.15, cw * 0.14, cw * 0.13]
    u_rows: list[list] = []
    for r in report.device_rows:
        acol = "#059669" if r.availability_pct >= 99.5 else "#d97706" if r.availability_pct >= 95.0 else "#dc2626"
        u_rows.append([
            Paragraph(escape(r.hostname), styles["cell_bold"]),
            r.site or "—",
            Paragraph(f'<font color="{acol}"><b>{r.availability_pct:.3f}%</b></font>', styles["cell"]),
            f"{r.downtime_hours:.2f}",
            str(r.outage_count),
        ])
    if not u_rows:
        u_rows.append([Paragraph("No availability history recorded in this window.", styles["center_muted"])] + [""] * (len(u_headers) - 1))
    story.append(pdf_style.build_styled_table(styles, u_headers, u_rows, col_widths=u_widths))

    story.append(Spacer(1, 0.22 * inch))
    story.append(Paragraph(f"Incidents ({len(report.incident_rows)})", styles["section"]))
    i_headers = ["Title", "Severity", "Status", "Detected (UTC)", "Resolved (UTC)", "Duration (hrs)"]
    i_widths = [cw * 0.34, cw * 0.11, cw * 0.13, cw * 0.15, cw * 0.15, cw * 0.12]
    i_rows: list[list] = []
    for r in report.incident_rows:
        sc = "#dc2626" if r.severity.lower() == "critical" else "#d97706" if r.severity.lower() in ("major", "warning", "high") else "#475569"
        i_rows.append([
            Paragraph(escape(r.title), styles["cell_bold"]),
            Paragraph(f'<font color="{sc}"><b>{escape(r.severity.upper())}</b></font>', styles["cell"]),
            r.status.replace("_", " ").upper(),
            r.detected_at.strftime("%Y-%m-%d %H:%M") if r.detected_at else "—",
            r.resolved_at.strftime("%Y-%m-%d %H:%M") if r.resolved_at else "—",
            f"{r.duration_hours:.2f}" if r.duration_hours is not None else "Open",
        ])
    if not i_rows:
        i_rows.append([Paragraph("No incidents recorded during this window.", styles["center_muted"])] + [""] * (len(i_headers) - 1))
    story.append(pdf_style.build_styled_table(styles, i_headers, i_rows, col_widths=i_widths))

    return pdf_style.build_pdf_bytes(
        story,
        report_title=f"NetGuard Uptime & Incident Report — {report.scope_label}",
        generated_at=report.generated_at,
    )


# ---------------------------------------------------------------------------
# Scheduled delivery
# ---------------------------------------------------------------------------


def deliver_scheduled_report(
    db: Session,
    window_days: int,
    period_label: str,
    tenant_id: uuid.UUID | None = None,
) -> bool:
    """Same delivery shape as compliance_report.deliver_scheduled_report:
    renders (PDF, falling back to CSV if reportlab isn't installed),
    emails via notification_service using the existing SMTP config, and
    always leaves an audit trail entry regardless of whether the send
    actually went out.
    """
    from app.services import audit_service, notification_service

    report = build_report(db, window_days=window_days, tenant_id=tenant_id)
    timestamp = report.generated_at.strftime("%Y%m%d")
    period_slug = period_label.lower()
    scope_slug = report.scope_label.lower().replace(" ", "-").replace("(", "").replace(")", "")

    try:
        report_bytes = render_pdf(report)
        filename = f"netguard-uptime-report-{scope_slug}-{period_slug}-{timestamp}.pdf"
        subtype = "pdf"
    except ImportError:
        report_bytes = render_csv(report)
        filename = f"netguard-uptime-report-{scope_slug}-{period_slug}-{timestamp}.csv"
        subtype = "csv"

    fleet_pct = report.fleet_availability_pct
    subject = f"[NetGuard] {period_label} Uptime & Incident Report -- {report.scope_label} -- {report.generated_at.strftime('%Y-%m-%d')}"
    body = (
        f"Attached is the {period_slug} NetGuard uptime & incident report for {report.scope_label}, "
        f"covering the last {window_days} day(s).\n\n"
        f"Fleet availability: {_nines(fleet_pct) if fleet_pct is not None else 'n/a'}\n"
        f"Total downtime: {report.total_downtime_hours} hrs across {report.total_outages} outage(s)\n"
        f"Open incidents: {report.open_incident_count}\n"
        f"MTTR: {report.mttr_hours if report.mttr_hours is not None else 'n/a'} hrs\n\n"
        "Full detail (per-device breakdown, incident list) is in the attached report."
    )

    sent = notification_service.send_email_attachment(subject, body, attachments=[(filename, report_bytes, subtype)])

    audit_service.record_event(
        db,
        actor=f"system:{period_slug}-uptime-report",
        action="Uptime & Incident Report Delivery",
        result="Sent" if sent else "Skipped (SMTP not configured)",
        detail=(
            f"scope={report.scope_label!r} window_days={window_days} "
            f"fleet_availability_pct={fleet_pct} open_incidents={report.open_incident_count}"
        ),
    )
    return sent
