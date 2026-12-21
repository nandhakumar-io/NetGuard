"""SNMP Health Dashboard: persistence + query layer on top of app.services.snmp_service.

snmp_service.poll_health() does the actual SNMP GET/WALK work and returns a
plain SnmpMetrics dataclass -- it doesn't know about the database. This
module is the glue: it runs a poll for a Device, turns the raw cumulative
interface counters into a utilization % (by diffing against the previous
DeviceMetric row), computes the health score/color, writes one DeviceMetric
row per poll, raises Alerts for any threshold breach, and fires
notifications for anything critical -- then exposes the read-side queries
(latest, history, fleet/device health summaries) the Metrics APIs use.
"""
import datetime
import math
import uuid

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core import vm_client
from app.models.alert import AlertSource
from app.models.device import Device, DeviceStatus
from app.models.device_status_history import DeviceStatusHistory
from app.models.health_color import HealthColor
from app.models.interface_alert_config import InterfaceAlertConfig
from app.models.interface_status import InterfaceOperStatus, InterfaceStatus
from app.services import (
    alert_rule_engine,
    alert_service,
    credential_service,
    event_bus,
    notification_service,
    snmp_service,
)
from app.services.snmp_service import SnmpMetrics

__all__ = ["HealthColor"]  # re-exported: callers used to import this off
# device_metric, then off this module during the VM cutover -- kept
# importable from here too so nothing downstream had to change twice.


class SnmpNotConfiguredError(Exception):
    """Raised when a device isn't set up for SNMP polling."""


def build_snmp_auth(device: Device) -> "snmp_service.SnmpAuthConfig":
    """Public entry point for _build_snmp_auth -- used by
    app.api.devices' SNMP credentials test-connection endpoint, which
    needs the same v1/v2c/v3 credential resolution as poll_device()
    without actually running a full health poll.
    """
    return _build_snmp_auth(device)


def _build_snmp_auth(device: Device) -> "snmp_service.SnmpAuthConfig":
    """Builds the SnmpAuthConfig poll_health needs from a device row +
    the credential store -- v1/v2c resolves the community string, v3
    resolves username/USM params and raises CredentialNotFoundError with
    a specific, actionable message if a security-level-required secret
    (auth key for authNoPriv/authPriv, priv key for authPriv) is missing.
    """
    version = device.snmp_version.value
    port = device.snmp_port or 161

    if version in ("v1", "v2c"):
        community = credential_service.get_snmp_community(device)
        return snmp_service.SnmpAuthConfig(version=version, community=community, port=port)

    # v3
    if not device.snmp_username:
        raise credential_service.CredentialNotFoundError(
            f"Device '{device.hostname}' is set to SNMPv3 but has no snmp_username configured."
        )
    security_level = device.snmp_security_level.value if device.snmp_security_level else "noAuthNoPriv"
    # Default to SHA/AES128 when the security level requires auth/priv
    # but the operator hasn't explicitly picked a protocol yet (the
    # SnmpCredentialsModal only sends snmp_username + security_level in
    # the first "Save Version & Continue" step; protocol selectors are
    # added below in the frontend fix but we guard against None here too
    # so the poll-on-enable path never crashes with AttributeError).
    auth_protocol = device.snmp_auth_protocol.value if device.snmp_auth_protocol else (
        "SHA" if security_level in ("authNoPriv", "authPriv") else None
    )
    priv_protocol = device.snmp_priv_protocol.value if device.snmp_priv_protocol else (
        "AES128" if security_level == "authPriv" else None
    )
    auth_key = credential_service.get_snmp_v3_auth_key(device)
    priv_key = credential_service.get_snmp_v3_priv_key(device)

    if security_level in ("authNoPriv", "authPriv") and not auth_key:
        raise credential_service.CredentialNotFoundError(
            f"Device '{device.hostname}' security level is {security_level} but has no SNMPv3 auth key configured."
        )
    if security_level == "authPriv" and not priv_key:
        raise credential_service.CredentialNotFoundError(
            f"Device '{device.hostname}' security level is authPriv but has no SNMPv3 privacy key configured."
        )

    return snmp_service.SnmpAuthConfig(
        version="v3",
        port=port,
        username=device.snmp_username,
        security_level=security_level,
        auth_protocol=auth_protocol,
        auth_key=auth_key,
        priv_protocol=priv_protocol,
        priv_key=priv_key,
    )


def _compute_interface_utilization(
    metrics: SnmpMetrics, previous: dict | None, interval_seconds: float
) -> float | None:
    """Interface Statistics panel: SNMP octet counters are cumulative
    since boot, not instantaneous, so utilization has to be derived from
    the delta between this poll and the previous one, divided by the
    elapsed time and the link's max throughput (ifHighSpeed).

    Returns None (rather than 0) when there's no prior sample to diff
    against, when the counters reset (device rebooted -- delta negative),
    or when speed is unknown -- all of these mean "can't compute yet", not
    "0% utilized".

    `previous` is the dict returned by vm_client.latest_device_metrics
    (was a DeviceMetric ORM row before the VictoriaMetrics cutover).
    """
    if metrics.interface_octets_total is None or metrics.interface_speed_bps is None:
        return None
    if metrics.interface_speed_bps <= 0:
        return None
    if previous is None or previous.get("interface_octets_total") is None:
        return None
    if interval_seconds <= 0:
        return None

    delta_octets = metrics.interface_octets_total - previous["interface_octets_total"]
    if delta_octets < 0:
        # Counter reset (reboot, counter wrap) -- not a valid delta.
        return None

    bits_transferred = delta_octets * 8
    bps = bits_transferred / interval_seconds
    # `interface_octets_total` (see snmp_service.walk_interface_stats)
    # is ifHCInOctets + ifHCOutOctets summed across every up interface --
    # i.e. combined *bidirectional* traffic. `interface_speed_bps` is
    # ifHighSpeed summed the same way, but ifHighSpeed is a link's
    # single-direction nominal speed (a "1 Gbps" switchport can do 1 Gbps
    # in AND 1 Gbps out at once over full duplex, not 1 Gbps combined).
    # Dividing combined in+out bits by that single-direction figure
    # silently doubled every reading -- a perfectly healthy port pushing
    # an ordinary 30% in / 30% out came back as "60% utilized", and any
    # port genuinely busy in both directions could peg at/near 100% even
    # though neither direction was actually maxed. That inflated
    # utilization then dragged compute_health_score()'s average down
    # into the yellow/red band -- and with it Device.status into
    # DEGRADED -- for devices that were, by every other measure (CPU,
    # memory, temperature, reachability), completely healthy. Doubling
    # the denominator here (full-duplex combined capacity) is what
    # actually matches what the numerator counts.
    utilization = round((bps / (metrics.interface_speed_bps * 2)) * 100, 1)
    return max(0.0, min(100.0, utilization))


_SFP_SPEED_THRESHOLD_BPS = 1_000_000_000  # 1 Gbps -- copper Gig ports exist too, but this is the same
# heuristic NetGuard has no dedicated optical-transceiver OID for (most
# vendors gate that behind ENTITY-SENSOR-MIB / vendor-proprietary MIBs
# that aren't walked anywhere else in this app yet); at-or-above 1G on a
# switchport is a reasonable proxy for "this is very likely an SFP/SFP+
# cage, not a fixed copper port" without adding a new per-poll SNMP walk.


def _count_sfp_ports_down(metrics: SnmpMetrics) -> int:
    count = 0
    for iface in metrics.per_interface:
        if iface.get("status") != "down":
            continue
        speed = iface.get("speed_bps")
        if speed is not None and speed >= _SFP_SPEED_THRESHOLD_BPS:
            count += 1
    return count


def _populate_link_metrics(db: Session, device: Device, auth, metrics: SnmpMetrics) -> None:
    """Fills in the opportunistic SnmpMetrics fields that back the
    trunk/SFP/route custom alert-rule metrics (see AlertRuleMetric).
    sfp_ports_down is pure arithmetic over data this poll already
    collected, so it's always computed. trunk_ports_down and
    route_unreachable each need an *extra* SNMP walk beyond the base
    health poll (switchport VLAN table / routing table) -- those only run
    when at least one enabled AlertRule actually references that metric,
    so fleets that don't use the feature pay zero extra SNMP traffic for
    it.
    """
    from app.models.alert_rule import AlertRule, AlertRuleMetric

    metrics.sfp_ports_down = _count_sfp_ports_down(metrics)

    needed = {
        row[0].value if hasattr(row[0], "value") else row[0]
        for row in db.query(AlertRule.metric)
        .filter(
            AlertRule.enabled == True,
            AlertRule.metric.in_([
                AlertRuleMetric.TRUNK_PORT_DOWN,
                AlertRuleMetric.ROUTE_UNREACHABLE,
                AlertRuleMetric.OSPF_NEIGHBOR_DOWN,
                AlertRuleMetric.BGP_SESSION_DOWN,
                AlertRuleMetric.LACP_MEMBER_DOWN,
            ]),
        )
        .distinct()
        .all()
    }
    if not needed:
        return

    if "trunk_port_down" in needed:
        try:
            switchports = snmp_service.walk_switchport_vlans(device.ip_address, auth)
        except Exception:  # noqa: BLE001 - best-effort, never break the base poll over this
            switchports = {}
        # walk_switchport_vlans keys its result by ifDescr, not ifIndex
        # (see its docstring) -- match on the same if_descr per_interface
        # already carries, not if_index.
        down_if_descrs = {
            iface.get("if_descr") for iface in metrics.per_interface if iface.get("status") == "down"
        }
        metrics.trunk_ports_down = sum(
            1
            for if_descr, info in switchports.items()
            if info.get("mode") == "trunk" and if_descr in down_if_descrs
        )

    if "route_unreachable" in needed:
        has_default = snmp_service.has_default_route(device.ip_address, auth)
        metrics.route_unreachable = None if has_default is None else not has_default

    # Routing-protocol adjacency (OSPF/BGP) and LACP bundling health --
    # same opt-in-only extra-walk gating as the two above. See
    # SnmpMetrics.ospf_neighbors_down/bgp_sessions_down/
    # lacp_degraded_channels for why these stay None rather than 0 when
    # not evaluated this poll.
    if "ospf_neighbor_down" in needed:
        try:
            neighbors = snmp_service.walk_ospf_neighbors(device.ip_address, auth)
        except Exception:  # noqa: BLE001
            neighbors = []
        metrics.ospf_neighbors_down = sum(1 for n in neighbors if n["state"] != "full")

    if "bgp_session_down" in needed:
        try:
            peers = snmp_service.walk_bgp_peers(device.ip_address, auth)
        except Exception:  # noqa: BLE001
            peers = []
        metrics.bgp_sessions_down = sum(1 for p in peers if p["state"] != "established")

    if "lacp_member_down" in needed:
        try:
            aggregates = snmp_service.walk_lacp_aggregates(device.ip_address, auth)
        except Exception:  # noqa: BLE001
            aggregates = {}
        metrics.lacp_degraded_channels = sum(1 for agg in aggregates.values() if agg.get("degraded"))


def _raise_alerts(db: Session, device: Device, metrics: SnmpMetrics) -> None:
    """Turns snmp_service.evaluate_thresholds() findings into Alert rows
    (Alert Engine) and fans critical ones out to Slack/Teams on first
    occurrence. Dedup-aware (alert_service.raise_alert): a still-active
    breach found on every subsequent poll updates the same standing alert
    rather than piling up a fresh duplicate row each time -- previously
    every poll unconditionally inserted a new Alert, which made "Clear
    Alerts" look broken since the next poll immediately recreated
    whatever had just been cleared. Best-effort: notification failures
    never block the poll (notification_service already swallows its own
    errors).
    """
    if metrics.reachable:
        # SNMP just answered -- if a prior poll had this device flagged
        # "Device Unreachable" via SNMP, that's over now. (The ping-based
        # "Device Unreachable" raised by reachability_service is cleared
        # independently there, on its own next successful ping.)
        alert_service.auto_resolve(
            db, device_id=device.id, category="Device Unreachable", note=f"{device.hostname}: SNMP poll succeeded again"
        )

    for severity, category, message in snmp_service.evaluate_thresholds(metrics):
        alert, is_new = alert_service.raise_alert(
            db,
            device_id=device.id,
            severity=severity,
            source=AlertSource.HEALTH_POLL,
            category=category,
            message=f"{device.hostname}: {message}",
        )
        # Notification fan-out now happens inside alert_service.raise_alert
        # itself (all severities, not just critical) -- see
        # alert_service._dispatch_notification.

    # Operator-defined custom rules (Alert Center > Custom Alert Rules) run
    # against the same sample right after the built-in thresholds above --
    # see app.services.alert_rule_engine for why this used to be a no-op.
    alert_rule_engine.evaluate_rules(db, device, metrics)


def record_interface_transition(
    db: Session, device: Device, *, if_index: str, if_descr: str, is_up: bool, source: str = AlertSource.HEALTH_POLL
) -> bool:
    """Writes an InterfaceStatus transition row (if the status actually
    changed since the last known reading) and raises/auto-resolves the
    per-port "Interface Down" alert -- the shared core of interface
    up/down handling, extracted so a trap-driven transition
    (app.services.trap_service, source=AlertSource.SNMP_TRAP) goes
    through the exact same alert-dedup/notify path as a poll-driven one
    (_sync_interface_status below) instead of a parallel, easy-to-drift
    implementation. Returns True if this call recorded a real
    transition (status differed from the latest row on file), False if
    it was a no-op repeat of the already-known state.
    """
    new_status = InterfaceOperStatus.DOWN if not is_up else InterfaceOperStatus.UP

    latest = (
        db.query(InterfaceStatus)
        .filter(InterfaceStatus.device_id == device.id, InterfaceStatus.if_index == if_index)
        .order_by(InterfaceStatus.changed_at.desc())
        .first()
    )

    if latest is not None and latest.status == new_status:
        return False

    db.add(
        InterfaceStatus(
            device_id=device.id,
            if_index=if_index,
            if_descr=if_descr,
            status=new_status,
            previous_status=latest.status if latest is not None else None,
        )
    )

    category = f"Interface Down: {if_descr}"

    alert_config = (
        db.query(InterfaceAlertConfig)
        .filter(InterfaceAlertConfig.device_id == device.id, InterfaceAlertConfig.if_descr == if_descr)
        .first()
    )
    alerts_enabled = alert_config.enabled if alert_config is not None else True

    if new_status == InterfaceOperStatus.DOWN:
        if alerts_enabled:
            uplink_tag = " [WAN/UPLINK]" if device.is_uplink else ""
            alert, is_new = alert_service.raise_alert(
                db,
                device_id=device.id,
                severity="critical",
                source=source,
                category=category,
                message=f"{device.hostname}: interface {if_descr} is down{uplink_tag}",
            )
            # Notification fan-out now happens inside alert_service.raise_alert.
    elif latest is not None:
        uplink_tag = " [WAN/UPLINK]" if device.is_uplink else ""
        resolved_alert = alert_service.auto_resolve(
            db,
            device_id=device.id,
            category=category,
            note=f"{device.hostname}: interface {if_descr} is back up{uplink_tag}",
        )
        # auto_resolve only flips the Alert row -- it never told anyone.
        # A down interface coming back up is exactly as actionable as it
        # going down in the first place (an engineer paged at 2am wants
        # to know the outage cleared, not just that the DB no longer
        # thinks it's ongoing), so fan it out the same way, just with
        # severity="resolved" (green check / low-priority push instead
        # of the "critical"/red treatment for the down event). Only
        # fires when there was actually a standing alert to clear --
        # alerts_enabled=False devices never raised one, so there's
        # nothing to announce recovering either.
        if resolved_alert is not None and alerts_enabled:
            notification_service.notify(
                event="Interface Recovered",
                message=f"{device.hostname}: interface {if_descr} is back up{uplink_tag}",
                severity="resolved",
                device_hostname=device.hostname,
                alert_id=resolved_alert.id,
                tenant_id=device.tenant_id,
            )
    return True


def _sync_interface_status(db: Session, device: Device, metrics: SnmpMetrics) -> None:
    """Diffs this poll's per-interface oper status against the latest
    known InterfaceStatus row for each (device, ifIndex) and, on a real
    change, writes a new history row plus raises/auto-resolves the
    per-port "Interface Down" alert -- the NOC-dashboard-facing half of
    port monitoring (the other half, walking the SNMP table itself, is
    snmp_service.walk_interface_stats). See record_interface_transition
    above for the actual write/alert logic, shared with the trap-driven
    path (app.services.trap_service) so a linkDown trap and a poll that
    independently notices the same down port behave identically.

    Category is scoped to the specific interface (f"Interface Down:
    {descr}") rather than a single shared "Interface Down" category per
    device, so multiple down ports on the same device show as distinct,
    individually-resolvable alerts instead of one alert whose message
    keeps getting overwritten by whichever port polled last.
    """
    if not metrics.per_interface:
        return

    for entry in metrics.per_interface:
        if_index = str(entry.get("if_index"))
        if_descr = entry.get("if_descr") or f"if{if_index}"
        is_up = entry.get("status") != "down"
        record_interface_transition(db, device, if_index=if_index, if_descr=if_descr, is_up=is_up)


def _sync_interface_metrics(db: Session, device: Device, metrics: SnmpMetrics, poll_interval_seconds: float) -> None:
    """Per-interface counterpart to DeviceMetric's whole-device
    interface_utilization_pct: writes one InterfaceMetric sample per
    currently-up interface in this poll (to VictoriaMetrics -- see
    vm_client.write_interface_polls), with utilization_pct computed the
    same delta-against-previous-poll way as _compute_interface_utilization,
    just scoped to a single ifIndex instead of the device-wide sum.

    Vendor-neutral: metrics.per_interface already comes from IF-MIB
    ifTable/ifXTable (see snmp_service.walk_interface_stats), which
    Cisco and Juniper both implement identically -- there is nothing
    Cisco- or Juniper-specific to branch on here. Down interfaces are
    skipped (matching walk_interface_stats' own "no meaningful current
    rate" treatment); an interface's first-ever row simply has
    utilization_pct=None until a second sample exists to diff against,
    same as the device-level figure.
    """
    if not metrics.per_interface:
        return

    up_entries = [e for e in metrics.per_interface if e.get("status") == "up"]
    if not up_entries:
        return

    # Latest prior sample per if_index, in one VM query rather than N --
    # same "latest per key" shape the old Postgres subquery used.
    previous_by_index = {row["if_index"]: row for row in vm_client.latest_interface_metrics(device.id)}

    now = datetime.datetime.now(datetime.timezone.utc)
    write_entries = []
    for entry in up_entries:
        if_index = str(entry.get("if_index"))
        if_descr = entry.get("if_descr") or f"if{if_index}"
        octets_total = entry.get("octets_total")
        in_octets = entry.get("in_octets")
        out_octets = entry.get("out_octets")
        speed_bps = entry.get("speed_bps")
        errors = entry.get("errors")

        previous = previous_by_index.get(if_index)
        utilization_pct = None
        error_delta = None
        in_bps, out_bps, in_util, out_util = _directional_rates(
            previous, in_octets, out_octets, speed_bps, now, poll_interval_seconds
        )

        # A full-duplex link saturates per direction, so a port's figure is
        # its busier direction. (Averaging Rx+Tx over 2x speed showed a
        # link maxed one way as only 50%.)
        directions = [u for u in (in_util, out_util) if u is not None]
        utilization_pct = max(directions) if directions else None

        discard_delta = None
        deltas = [
            entry[key] - previous[key]
            for key in ("in_discards", "out_discards")
            if previous is not None and entry.get(key) is not None and previous.get(key) is not None
        ]
        if deltas and min(deltas) >= 0:
            discard_delta = sum(deltas)

        if errors is not None and previous is not None and previous.get("errors") is not None:
            delta_errors = errors - previous["errors"]
            if delta_errors >= 0:
                error_delta = delta_errors

        write_entries.append(
            {
                "if_index": if_index,
                "if_descr": if_descr,
                "octets_total": octets_total,
                "speed_bps": speed_bps,
                "errors": errors,
                "utilization_pct": utilization_pct,
                "error_delta": error_delta,
                "in_octets": in_octets,
                "out_octets": out_octets,
                "in_bps": in_bps,
                "out_bps": out_bps,
                "in_utilization_pct": in_util,
                "out_utilization_pct": out_util,
                "in_discards": entry.get("in_discards"),
                "out_discards": entry.get("out_discards"),
                "discard_delta": discard_delta,
            }
        )

    vm_client.write_interface_polls(device.id, device.hostname, now, write_entries)


_MAX_RATE_GAP_SECONDS = 3600


def _directional_rates(
    previous: dict | None,
    in_octets: int | None,
    out_octets: int | None,
    speed_bps: int | None,
    now: datetime.datetime,
    fallback_interval_seconds: float,
) -> tuple[int | None, int | None, float | None, float | None]:
    """Rx/Tx bits-per-second (and each direction's % of the one-way link
    speed) from two consecutive cumulative HC octet counters.

    Elapsed time comes from the previous sample's own timestamp when it
    has one -- more accurate than the nominal poll interval, which drifts
    with jitter and on-demand polls. Any direction whose counter is
    missing, went backwards (reboot / counter reset) or has no usable time
    base yields None for that direction, never a fabricated 0.
    """
    if previous is None:
        return None, None, None, None

    elapsed = fallback_interval_seconds
    prev_ts = previous.get("polled_at")
    if isinstance(prev_ts, datetime.datetime):
        measured = (now - prev_ts).total_seconds()
        if measured > 0:
            elapsed = measured
    # Don't average across a long outage: it would flatten whatever happened.
    if not elapsed or elapsed < 1 or elapsed > _MAX_RATE_GAP_SECONDS:
        return None, None, None, None

    def _rate(cur: int | None, prev: int | None) -> int | None:
        if cur is None or prev is None:
            return None
        delta = cur - prev
        if delta < 0:
            return None
        return int(round((delta * 8) / elapsed))

    in_bps = _rate(in_octets, previous.get("in_octets"))
    out_bps = _rate(out_octets, previous.get("out_octets"))

    def _util(bps: int | None) -> float | None:
        if bps is None or not speed_bps or speed_bps <= 0:
            return None
        return max(0.0, min(100.0, round(bps / speed_bps * 100, 2)))

    return in_bps, out_bps, _util(in_bps), _util(out_bps)


def _check_device_restart(db: Session, device: Device, metrics: SnmpMetrics, previous: dict | None) -> None:
    """Detects a reboot (sysUpTime counter reset to a value lower than
    the previous poll's) and raises a "Device Restart" alert -- the same
    category name app.services.snmp_service.classify_trap already uses
    for inbound coldStart/warmStart traps, so the Alert Center treats a
    polling-detected reboot identically to a trap-reported one.

    A small grace window (uptime under 5 minutes) avoids false "restart"
    alerts firing again on every subsequent poll after the real one --
    without it, a device that stays freshly-booted across two polls (poll
    interval shorter than 5 minutes) would look like it rebooted twice.

    `previous` is the dict returned by vm_client.latest_device_metrics.
    """
    if metrics.uptime_seconds is None or previous is None or previous.get("uptime_seconds") is None:
        return
    if metrics.uptime_seconds < previous["uptime_seconds"] and metrics.uptime_seconds < 300:
        alert, is_new = alert_service.raise_alert(
            db,
            device_id=device.id,
            severity="warning",
            source=AlertSource.HEALTH_POLL,
            category="Device Restart",
            message=f"{device.hostname}: device rebooted (uptime reset, now {metrics.uptime_seconds}s)",
        )
        # Notification fan-out now happens inside alert_service.raise_alert
        # (this warning-severity restart previously never notified at all,
        # since the old ad hoc calls elsewhere in this file only fired for
        # severity == "critical").


# Metric family -> (SnmpMetrics attribute, Device freshness-column attribute).
# Interface utilization deliberately uses the *computed* pct (metrics.
# interface_utilization_pct, set just above this dict's call site) rather
# than the raw octet counters, since a device needs two consecutive good
# polls before that pct exists at all -- stamping on the raw counters
# would mark the metric "fresh" one poll before it's actually usable.
_FRESHNESS_FIELDS = (
    ("cpu_utilization_pct", "last_cpu_success_at"),
    ("memory_utilization_pct", "last_memory_success_at"),
    ("interface_utilization_pct", "last_interface_success_at"),
    ("temperature_celsius", "last_temperature_success_at"),
    ("fan_status", "last_fan_success_at"),
    ("power_supply_status", "last_power_success_at"),
)


def _stamp_metric_freshness(device: Device, metrics: SnmpMetrics) -> None:
    """Data Completeness: updates each per-metric last-successful-read
    column on `device` for whichever readings actually came back non-None
    on this poll -- a metric that failed to resolve this time just keeps
    its previous timestamp (so it visibly falls behind) instead of being
    cleared or stamped with "now" like a good reading would be.
    """
    now = datetime.datetime.now(datetime.timezone.utc)
    for metrics_attr, device_attr in _FRESHNESS_FIELDS:
        if getattr(metrics, metrics_attr, None) is not None:
            setattr(device, device_attr, now)


def metric_freshness(device: Device) -> dict:
    """Per-metric last-successful-read timestamps for one device, as ISO
    strings (None if that metric has never once resolved) -- what the
    Health Dashboard card/detail view uses to show a per-metric "stale"
    badge instead of relying solely on the device-level health color."""
    return {
        "cpu": device.last_cpu_success_at.isoformat() if device.last_cpu_success_at else None,
        "memory": device.last_memory_success_at.isoformat() if device.last_memory_success_at else None,
        "interface": device.last_interface_success_at.isoformat() if device.last_interface_success_at else None,
        "temperature": device.last_temperature_success_at.isoformat() if device.last_temperature_success_at else None,
        "fan": device.last_fan_success_at.isoformat() if device.last_fan_success_at else None,
        "power": device.last_power_success_at.isoformat() if device.last_power_success_at else None,
    }


# A metric is flagged "stale" for the fleet-health rollup once its last
# successful read is older than this, even if the device's overall
# health_color is still green from whatever readings *did* come back.
# Matched to the default SNMP poll cadence (see settings.SNMP_POLL_INTERVAL_
# SECONDS) with generous headroom -- a couple of missed polls in a row is
# noise (one bad walk), several in a row is a real gap worth surfacing.
STALE_METRIC_THRESHOLD = datetime.timedelta(hours=1)


# Short metric-family name (matches metric_freshness()'s keys, and what
# the frontend badges on) -> Device freshness-column attribute.
_STALE_CHECK_FIELDS = (
    ("cpu", "last_cpu_success_at"),
    ("memory", "last_memory_success_at"),
    ("interface", "last_interface_success_at"),
    ("temperature", "last_temperature_success_at"),
    ("fan", "last_fan_success_at"),
    ("power", "last_power_success_at"),
)


def stale_metric_names(device: Device) -> list[str]:
    """Names (matching MetricFreshness's fields, e.g. "interface") of
    metric families that have resolved at least once for this device but
    are now lagging significantly behind its own most recent poll -- e.g.
    CPU/mem keep advancing every poll while the interface table has
    quietly stopped resolving. A metric that has *never* resolved (still
    None) is not included: for hardware without a given sensor (e.g. a
    lab image with no fan/power MIBs) that's expected and permanent, not
    a regression. Devices never polled at all return [] too (pre-existing
    empty-Health-tab case, not a "gone stale" case).
    """
    if device.last_snmp_poll_at is None:
        return []
    stale: list[str] = []
    for family, device_attr in _STALE_CHECK_FIELDS:
        stamped = getattr(device, device_attr, None)
        if stamped is not None and (device.last_snmp_poll_at - stamped) > STALE_METRIC_THRESHOLD:
            stale.append(family)
    return stale


def has_stale_metric(device: Device) -> bool:
    """True if this SNMP-monitored device has at least one metric family
    that used to resolve successfully but has fallen behind the device's
    own recent polls -- the Data Completeness signal the fleet health
    strip's "N devices with stale metrics" badge is built from.
    """
    return bool(stale_metric_names(device))


def poll_device(db: Session, device: Device) -> dict:
    """Runs one SNMP health poll for `device`, persists the result as a new
    sample in VictoriaMetrics (see app.core.vm_client), raises any
    threshold-breach Alerts, and returns the sample as a dict (mirrors the
    old DeviceMetric row's columns). This is the single entry point both the Celery poll task and the
    on-demand "poll now" API call go through, so both paths get identical
    behavior (same alerting, same interface-utilization math).

    Also stamps device.last_snmp_poll_at/last_snmp_poll_error on every
    attempt -- success, "device didn't respond" (a poll that completes
    without exception but comes back with nothing, e.g. an unreachable
    device -- see the all-None SnmpMetrics case below), and a hard
    failure before any SNMP call went out (not configured / credentials
    missing). Previously none of that was visible anywhere but the
    server log, so a device with an empty Health tab looked identical
    whether it had never been polled, had incomplete SNMPv3 credentials,
    or was simply unreachable.
    """
    device.last_snmp_poll_at = datetime.datetime.now(datetime.timezone.utc)
    previous = vm_client.latest_device_metrics(device.id)
    interval_seconds = (
        (datetime.datetime.now(datetime.timezone.utc) - previous["polled_at"]).total_seconds()
        if previous is not None
        else 0.0
    )

    if not device.supports_snmp and getattr(device, "cloud_provider", None) == "aws" and getattr(device, "cloud_resource_id", None):
        from app.services import aws_service

        aws_health = aws_service.poll_aws_device_health(device)
        octets_total = None
        if aws_health.get("in_octets") is not None or aws_health.get("out_octets") is not None:
            octets_total = (aws_health.get("in_octets") or 0) + (aws_health.get("out_octets") or 0)
        per_if = [
            {
                "if_index": str(idx + 1),
                "if_descr": iface.get("name", f"if{idx + 1}"),
                "status": "up" if iface.get("oper_status") == "up" else "down",
                "octets_total": None,
                "speed_bps": None,
                "errors": None,
            }
            for idx, iface in enumerate(aws_health.get("interfaces", []))
        ]
        metrics = SnmpMetrics(
            cpu_utilization_pct=aws_health.get("cpu_utilization_pct"),
            interface_errors=aws_health.get("interface_errors"),
            interface_octets_total=octets_total,
            interface_count=len(per_if) or None,
            reachable=bool(aws_health.get("reachable")),
            uptime_seconds=1 if aws_health.get("reachable") else None,
            per_interface=per_if,
        )
        score, color = snmp_service.compute_health_score(metrics)
        device.last_snmp_poll_error = None if metrics.reachable else "AWS CloudWatch reports resource unavailable"
    else:
        if not device.supports_snmp or not device.snmp_version:
            device.last_snmp_poll_error = "SNMP monitoring is not enabled for this device"
            db.commit()
            raise SnmpNotConfiguredError(f"Device '{device.hostname}' is not configured for SNMP polling")

        try:
            auth = _build_snmp_auth(device)
        except credential_service.CredentialNotFoundError as exc:
            device.last_snmp_poll_error = str(exc)
            db.commit()
            raise

        from app.core.config import settings

        metrics = snmp_service.poll_health(
            device.ip_address,
            auth,
            timeout=settings.SNMP_TIMEOUT_SECONDS,
            vendor=device.vendor.value if hasattr(device.vendor, "value") else str(device.vendor),
            stack_aware=bool(getattr(device, "snmp_stack_aware", False)),
        )
        metrics.interface_utilization_pct = _compute_interface_utilization(metrics, previous, interval_seconds)

        score, color = snmp_service.compute_health_score(metrics)

        if metrics.reachable:
            _populate_link_metrics(db, device, auth, metrics)

        device.last_snmp_poll_error = (
            None if metrics.uptime_seconds is not None else "Device did not respond to SNMP GET (sysUpTime)"
        )

    # Keep Device.status in sync with reality the moment we have direct
    # evidence, rather than making the operator wait for the next
    # independent reachability_service ping sweep (REACHABILITY_POLL_
    # INTERVAL_SECONDS) to catch up. A device that just answered dozens
    # of SNMP GETs is unambiguously online -- there's no reason its
    # status badge should still say UNKNOWN/OFFLINE until a separate
    # subsystem gets around to pinging it. We only ever upgrade status
    # here, never downgrade to OFFLINE on a failed SNMP poll: SNMP not
    # responding (bad community string, ACL, agent disabled) is weak
    # evidence of the device being down, and that call is left to the
    # ping-based reachability sweep, which is a more direct signal for
    # "is it actually offline."
    if metrics.uptime_seconds is not None:
        new_status = DeviceStatus.DEGRADED if color in ("yellow", "red") else DeviceStatus.ONLINE
        if device.status != new_status:
            db.add(DeviceStatusHistory(device_id=device.id, status=new_status, previous_status=device.status))
        device.status = new_status

    _stamp_metric_freshness(device, metrics)

    now = datetime.datetime.now(datetime.timezone.utc)
    row = {
        "id": uuid.uuid5(uuid.NAMESPACE_URL, f"netguard-metric:{device.id}:{int(now.timestamp() * 1000)}"),
        "device_id": device.id,
        "cpu_utilization_pct": metrics.cpu_utilization_pct,
        "memory_utilization_pct": metrics.memory_utilization_pct,
        "interface_utilization_pct": metrics.interface_utilization_pct,
        "interface_errors": metrics.interface_errors,
        "temperature_celsius": metrics.temperature_celsius,
        "fan_status": metrics.fan_status,
        "power_supply_status": metrics.power_supply_status,
        "uptime_seconds": metrics.uptime_seconds,
        "health_score": score,
        "health_color": color,
        "interface_octets_total": metrics.interface_octets_total,
        "interface_speed_bps": metrics.interface_speed_bps,
        "polled_at": now,
    }
    vm_client.write_device_poll(device.id, device.hostname, now, row)
    if not device.supports_snmp and getattr(device, "cloud_provider", None) == "aws" and getattr(device, "cloud_resource_id", None):
        tunnel_total = len(metrics.per_interface) if metrics.per_interface else 0
        tunnel_up = sum(1 for iface in (metrics.per_interface or []) if iface.get("status") == "up")
        vm_client.write_cloud_poll(
            device.id,
            device.hostname,
            "aws",
            now,
            {
                "in_octets": aws_health.get("in_octets"),
                "out_octets": aws_health.get("out_octets"),
                "tunnel_up_count": tunnel_up if tunnel_total else None,
                "tunnel_total_count": tunnel_total or None,
            },
        )

    try:
        from app.services import redis_cache

        redis_cache.invalidate_dashboard_summary_cache()
    except Exception:  # noqa: BLE001
        pass

    _raise_alerts(db, device, metrics)
    _check_device_restart(db, device, metrics, previous)
    _sync_interface_status(db, device, metrics)
    _sync_interface_metrics(db, device, metrics, interval_seconds)

    db.commit()

    # This is the main source of what actually changes on the Topology
    # page minute-to-minute -- health color, interface up/down, trunk/
    # link utilization -- and it was the one poll path that never told
    # any open Topology tab about it. reachability_service publishes on
    # its own (much coarser) up/down sweep, so a device flipping OFFLINE
    # showed up live, but a port going down, a link saturating, or a
    # health color changing from an SNMP poll just sat there until the
    # page's 60s heartbeat resend happened to catch it -- which is why
    # the graph looked like it "never changes" or "takes a long time" to
    # a NOC display watching a specific port. Publish on every poll
    # rather than diffing first: this is a lightweight pub/sub notify
    # (the actual payload is rebuilt fresh from the DB by each connected
    # client), and fleet sizes here are small enough that this is cheap.
    event_bus.publish_event(
        "device_metrics_polled",
        channel=event_bus.TOPOLOGY_CHANNEL,
        device_id=str(device.id),
        health_color=color,
        status=device.status.value if hasattr(device.status, "value") else str(device.status),
    )

    return row


def device_health(db: Session, device: Device) -> dict:
    """Latest health snapshot for one device (Health Dashboard card)."""
    latest = vm_client.latest_device_metrics(device.id)
    if latest is None:
        return {
            "device_id": device.id,
            "hostname": device.hostname,
            "health_score": None,
            "health_color": "unknown",
            "reachable": False,
            "latest_metric": None,
            "metric_freshness": metric_freshness(device),
            "stale_metrics": stale_metric_names(device),
        }
    return {
        "device_id": device.id,
        "hostname": device.hostname,
        "health_score": latest["health_score"],
        "health_color": latest.get("health_color") or "unknown",
        "reachable": latest["health_score"] is not None and latest["health_score"] > 0,
        "latest_metric": latest,
        "metric_freshness": metric_freshness(device),
        "stale_metrics": stale_metric_names(device),
    }


def fleet_health_summary(db: Session, vendor: str | None = None) -> dict:
    """Fleet-wide rollup for the top of the Health Dashboard: how many
    devices are green/yellow/red right now, based on each device's most
    recent metric sample (one per device, not one per poll).

    ``vendor`` optionally scopes the rollup to a single vendor (e.g.
    "juniper") so the Device Inventory page's vendor filter can turn this
    into a one-vendor fleet-health strip without a separate endpoint --
    see GET /metrics/health-summary?vendor=. Devices with at least one
    metric family that's fallen behind (see has_stale_metric) are counted
    separately so a fleet that's green-on-paper doesn't hide a data-
    completeness gap.
    """
    query = db.query(Device).filter(Device.supports_snmp.is_(True))
    if vendor:
        from app.models.device import DeviceVendor

        try:
            query = query.filter(Device.vendor == DeviceVendor(vendor.lower()))
        except ValueError:
            pass  # unknown vendor string -- fall through to an empty summary below
    snmp_devices = query.all()

    # One fleet-wide VM query instead of an N-device query loop.
    fleet_latest = vm_client.fleet_latest_health()

    counts = {"green": 0, "yellow": 0, "red": 0, "unknown": 0}
    scores: list[int] = []
    stale_count = 0
    for device in snmp_devices:
        latest = fleet_latest.get(device.id)
        if has_stale_metric(device):
            stale_count += 1
        if latest is None or latest.get("health_color") is None:
            counts["unknown"] += 1
            continue
        counts[latest["health_color"]] += 1
        if latest.get("health_score") is not None:
            scores.append(int(latest["health_score"]))

    return {
        "devices_monitored": len(snmp_devices),
        "green": counts["green"],
        "yellow": counts["yellow"],
        "red": counts["red"],
        "unknown": counts["unknown"],
        "average_health_score": round(sum(scores) / len(scores)) if scores else None,
        "devices_with_stale_metrics": stale_count,
    }


def _nines(pct: float) -> str:
    """Renders an availability percentage as the classic NOC "how many
    nines" label (99.9%, 99.95%, 99.99%, ...) instead of a flat rounded
    number, since that's the conventional way an availability SLA number
    gets talked about on a NOC dashboard. Caps the displayed precision at
    4 nines (99.99%) -- beyond that the extra digits aren't meaningful
    given this rollup's polling-interval-scale sampling resolution.
    """
    if pct >= 99.99:
        return "99.99%"
    if pct >= 99.9:
        return f"{pct:.2f}%"
    if pct >= 99:
        return f"{pct:.1f}%"
    return f"{pct:.1f}%"


def _as_aware_utc(dt: datetime.datetime) -> datetime.datetime:
    """Normalizes a DateTime(timezone=True) column value to a
    timezone-aware UTC datetime. Postgres round-trips these as aware, but
    SQLite (used in tests) drops the tzinfo on read -- comparing/
    subtracting a naive value against the aware `now`/`since` below raises
    TypeError, so every row read out of the DB in this rollup is coerced
    through here first.
    """
    if dt.tzinfo is None:
        return dt.replace(tzinfo=datetime.timezone.utc)
    return dt


def fleet_availability_summary(db: Session, hours: int = 24) -> dict:
    """Fleet-wide uptime rollup ("five nines" number) computed from
    DeviceStatusHistory: for each monitored device, what fraction of the
    window was it in an "available" state (ONLINE or DEGRADED -- reachable
    counts even if unhealthy; only OFFLINE/UNKNOWN count as down) versus
    unavailable.

    Time-weighted, not a snapshot: a device that was offline for 10
    minutes out of a 24h window is ~99.3% available for that window, not
    just "counted as down" or "counted as up" based on its current status.
    Devices with no history rows at all in the window are assumed to have
    held their current status for the whole window (nothing changed, so
    there was nothing to log) -- see the per-device loop below.

    Devices with `supports_snmp=False` and no reachability history are
    excluded from the rollup rather than silently reported as 100%
    available, since a device NetGuard has literally never checked
    shouldn't drag the number up.
    """
    now = datetime.datetime.now(datetime.timezone.utc)
    since = now - datetime.timedelta(hours=hours)

    devices = db.query(Device).all()
    per_device: list[dict] = []
    total_available_seconds = 0.0
    total_seconds = 0.0

    for device in devices:
        history = (
            db.query(DeviceStatusHistory)
            .filter(DeviceStatusHistory.device_id == device.id, DeviceStatusHistory.changed_at >= since)
            .order_by(DeviceStatusHistory.changed_at.asc())
            .all()
        )
        # The most recent transition *before* the window opened -- tells
        # us what status the device was actually in at `since`, so the
        # very first segment of the window isn't wrongly assumed
        # UNKNOWN/available.
        prior = (
            db.query(DeviceStatusHistory)
            .filter(DeviceStatusHistory.device_id == device.id, DeviceStatusHistory.changed_at < since)
            .order_by(DeviceStatusHistory.changed_at.desc())
            .first()
        )
        if not history and prior is None:
            # Never once observed changing status -- nothing to roll up
            # for this device (e.g. added but never polled/pinged yet).
            continue

        status_at_window_start = prior.status if prior is not None else (history[0].previous_status or device.status)
        window_seconds = (now - since).total_seconds()
        available_seconds = 0.0
        cursor = since
        current_status = status_at_window_start
        for row in history:
            changed_at = _as_aware_utc(row.changed_at)
            segment = (changed_at - cursor).total_seconds()
            if current_status in (DeviceStatus.ONLINE, DeviceStatus.DEGRADED):
                available_seconds += max(segment, 0.0)
            cursor = changed_at
            current_status = row.status
        tail_segment = (now - cursor).total_seconds()
        if current_status in (DeviceStatus.ONLINE, DeviceStatus.DEGRADED):
            available_seconds += max(tail_segment, 0.0)

        pct = (available_seconds / window_seconds * 100) if window_seconds > 0 else 100.0
        per_device.append({
            "device_id": device.id,
            "hostname": device.hostname,
            "availability_pct": round(pct, 3),
        })
        total_available_seconds += available_seconds
        total_seconds += window_seconds

    fleet_pct = (total_available_seconds / total_seconds * 100) if total_seconds > 0 else None
    worst = sorted(per_device, key=lambda d: d["availability_pct"])[:10]

    return {
        "window_hours": hours,
        "devices_in_rollup": len(per_device),
        "fleet_availability_pct": round(fleet_pct, 3) if fleet_pct is not None else None,
        "fleet_availability_label": _nines(fleet_pct) if fleet_pct is not None else "n/a",
        "worst_devices": worst,
    }


def unstable_devices(db: Session, hours: int = 24, limit: int = 10) -> list[dict]:
    """"Top flapping devices" NOC widget: combines three independent
    instability signals into one per-device score so an operator doesn't
    have to cross-reference three separate pages to notice a device is
    generally misbehaving:

      - reachability_flaps: DeviceStatusHistory transitions in the window
        (device dropping on/off the network -- flaky cabling, power,
        upstream link).
      - interface_flaps: InterfaceStatus transitions in the window, summed
        across all of the device's interfaces (a specific port bouncing --
        bad transceiver, duplex mismatch, STP topology change).
      - drift_events: ConfigDrift rows detected in the window (config
        changing out from under the baseline -- often *correlated* with
        the other two, e.g. someone flapping an interface administratively
        while troubleshooting, or a device reloading to a different
        startup-config).

    `instability_score` is a simple weighted sum (reachability flaps
    weighted highest since a whole device dropping off is the worst
    signal, drift weighted lowest since a single config change is a much
    weaker instability signal than either kind of flapping) -- good enough
    to rank/triage with, not a scientific SLA metric.
    """
    from app.models.config_drift import ConfigDrift

    since = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=hours)

    reachability_counts: dict[uuid.UUID, int] = {}
    for device_id, count in (
        db.query(DeviceStatusHistory.device_id, func.count(DeviceStatusHistory.id))
        .filter(DeviceStatusHistory.changed_at >= since)
        .group_by(DeviceStatusHistory.device_id)
        .all()
    ):
        reachability_counts[device_id] = count

    interface_counts: dict[uuid.UUID, int] = {}
    for device_id, count in (
        db.query(InterfaceStatus.device_id, func.count(InterfaceStatus.id))
        .filter(InterfaceStatus.changed_at >= since)
        .group_by(InterfaceStatus.device_id)
        .all()
    ):
        interface_counts[device_id] = count

    from app.services.drift_service import HAS_DRIFT_CHANGES

    drift_counts: dict[uuid.UUID, int] = {}
    for device_id, count in (
        db.query(ConfigDrift.device_id, func.count(ConfigDrift.id))
        .filter(ConfigDrift.detected_at >= since, HAS_DRIFT_CHANGES)
        .group_by(ConfigDrift.device_id)
        .all()
    ):
        drift_counts[device_id] = count

    device_ids = set(reachability_counts) | set(interface_counts) | set(drift_counts)
    if not device_ids:
        return []

    devices_by_id = {d.id: d for d in db.query(Device).filter(Device.id.in_(device_ids)).all()}

    rows = []
    for device_id in device_ids:
        device = devices_by_id.get(device_id)
        if device is None:
            continue
        reachability_flaps = reachability_counts.get(device_id, 0)
        interface_flaps = interface_counts.get(device_id, 0)
        drift_events = drift_counts.get(device_id, 0)
        score = (reachability_flaps * 5) + (interface_flaps * 2) + (drift_events * 1)
        if score == 0:
            continue
        rows.append({
            "device_id": device_id,
            "hostname": device.hostname,
            "reachability_flaps": reachability_flaps,
            "interface_flaps": interface_flaps,
            "drift_events": drift_events,
            "instability_score": score,
        })

    rows.sort(key=lambda r: r["instability_score"], reverse=True)
    return rows[:limit]


def metric_history(
    db: Session, device_id: uuid.UUID, hours: int = 24, limit: int = 500
) -> list[dict]:
    """Historical Charts: chronological (oldest-first, so charting
    libraries don't need to reverse it) metric samples for one device
    over the last `hours` hours, capped at `limit` points so a device
    polled every minute for weeks doesn't blow up one response payload
    (enforced here via `step`, since VictoriaMetrics' query_range returns
    one point per step across the whole window rather than a row count).
    """
    end = datetime.datetime.now(datetime.timezone.utc)
    start = end - datetime.timedelta(hours=hours)
    step_seconds = max(60, int((hours * 3600) / max(limit, 1)))
    rows = vm_client.device_metric_history(device_id, start, end, step_seconds)
    return rows[-limit:]


def interface_metric_history(
    db: Session, device_id: uuid.UUID, if_descr: str, hours: int = 24, limit: int = 500
) -> list[dict]:
    """Historical chronological metric samples for one interface."""
    end = datetime.datetime.now(datetime.timezone.utc)
    start = end - datetime.timedelta(hours=hours)
    step_seconds = max(60, int((hours * 3600) / max(limit, 1)))
    rows = vm_client.interface_metric_history(device_id, if_descr, start, end, step_seconds)
    return rows[-limit:]


def merge_interface_rows_by_descr(rows: list[dict]) -> list[dict]:
    """A device streaming gNMI *and* polled over SNMP has two series per
    port (gNMI keys by interface name, SNMP by numeric ifIndex), so the
    latest-reading query returns two rows for one port -- the gNMI one with
    fresh rates but possibly no speed, the SNMP one the reverse. Collapse
    them to one row per port, taking each field from whichever reading is
    newest that actually has it."""
    grouped: dict[str, list[dict]] = {}
    for row in rows:
        grouped.setdefault(row.get("if_descr") or row.get("if_index"), []).append(row)
    merged: list[dict] = []
    for _, group in grouped.items():
        if len(group) == 1:
            merged.append(group[0])
            continue
        group = sorted(group, key=lambda r: r["polled_at"], reverse=True)
        out = dict(group[0])
        for row in group[1:]:
            for key, value in row.items():
                if out.get(key) is None and value is not None:
                    out[key] = value
        # prefer the numeric SNMP ifIndex over the gNMI name-as-index
        numeric = next((r["if_index"] for r in group if str(r.get("if_index", "")).isdigit()), None)
        if numeric:
            out["if_index"] = numeric
        merged.append(out)
    merged.sort(key=lambda r: r.get("if_descr") or "")
    return merged


def _percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    # Nearest-rank, the convention used for "95th percentile billing".
    rank = max(1, math.ceil(pct / 100 * len(ordered)))
    return ordered[min(rank, len(ordered)) - 1]


def interface_traffic(
    db: Session,
    device_id: uuid.UUID,
    if_descr: str,
    hours: int = 24,
    limit: int = 500,
    min_step_seconds: int = 60,
) -> dict:
    """Everything the per-interface traffic detail view needs in one call:
    the newest reading, Rx/Tx rate + utilization series for the window, and
    window aggregates (avg / peak / 95th percentile, bytes moved, errors).

    Samples that predate the per-direction fields (only the combined
    ``octets_total`` was stored) carry no Rx/Tx split and are left out of
    the series rather than invented, so the chart simply starts where
    per-direction data begins.
    """
    end = datetime.datetime.now(datetime.timezone.utc)
    start = end - datetime.timedelta(hours=hours)
    step_seconds = max(min_step_seconds, int((hours * 3600) / max(limit, 1)))
    rows = vm_client.interface_metric_history(device_id, if_descr, start, end, step_seconds)[-limit:]

    latest_rows = merge_interface_rows_by_descr(
        [r for r in vm_client.latest_interface_metrics(device_id) if r.get("if_descr") == if_descr]
    )
    current = latest_rows[0] if latest_rows else None
    speed_bps = (current or {}).get("speed_bps")
    if speed_bps is None:
        for row in reversed(rows):
            if row.get("speed_bps"):
                speed_bps = int(row["speed_bps"])
                break

    points: list[dict] = []
    in_vals: list[float] = []
    out_vals: list[float] = []
    util_vals: list[float] = []
    total_in = total_out = 0
    have_in = have_out = False
    prev_row: dict | None = None
    total_errors = 0
    have_errors = False

    for row in rows:
        in_bps = row.get("in_bps")
        out_bps = row.get("out_bps")
        in_util = row.get("in_utilization_pct")
        out_util = row.get("out_utilization_pct")
        # Utilization may be missing on rows from gNMI (no speed written);
        # derive it from the link speed we do know.
        if speed_bps:
            if in_util is None and in_bps is not None:
                in_util = round(min(100.0, in_bps / speed_bps * 100), 2)
            if out_util is None and out_bps is not None:
                out_util = round(min(100.0, out_bps / speed_bps * 100), 2)

        if in_bps is not None or out_bps is not None:
            points.append(
                {
                    "ts": row["polled_at"],
                    "in_bps": float(in_bps) if in_bps is not None else None,
                    "out_bps": float(out_bps) if out_bps is not None else None,
                    "in_utilization_pct": in_util,
                    "out_utilization_pct": out_util,
                    "errors_delta": row.get("error_delta"),
                }
            )
            if in_bps is not None:
                in_vals.append(float(in_bps))
            if out_bps is not None:
                out_vals.append(float(out_bps))
            peak_dir = max(v for v in (in_util, out_util) if v is not None) if (in_util is not None or out_util is not None) else None
            if peak_dir is not None:
                util_vals.append(peak_dir)

        # Bytes moved: sum of positive counter deltas between consecutive
        # samples, so a reboot mid-window (counter reset) doesn't produce a
        # huge negative/garbage total.
        if prev_row is not None:
            if row.get("in_octets") is not None and prev_row.get("in_octets") is not None:
                d = row["in_octets"] - prev_row["in_octets"]
                if d >= 0:
                    total_in += d
                    have_in = True
            if row.get("out_octets") is not None and prev_row.get("out_octets") is not None:
                d = row["out_octets"] - prev_row["out_octets"]
                if d >= 0:
                    total_out += d
                    have_out = True
        prev_row = row

        if row.get("error_delta") is not None:
            total_errors += int(row["error_delta"])
            have_errors = True

    discards = [int(r["discard_delta"]) for r in rows if r.get("discard_delta") is not None]

    stats = {
        "samples": len(points),
        "avg_in_bps": (sum(in_vals) / len(in_vals)) if in_vals else None,
        "avg_out_bps": (sum(out_vals) / len(out_vals)) if out_vals else None,
        "peak_in_bps": max(in_vals) if in_vals else None,
        "peak_out_bps": max(out_vals) if out_vals else None,
        "p95_in_bps": _percentile(in_vals, 95),
        "p95_out_bps": _percentile(out_vals, 95),
        "peak_utilization_pct": max(util_vals) if util_vals else None,
        "avg_utilization_pct": (sum(util_vals) / len(util_vals)) if util_vals else None,
        "total_in_bytes": total_in if have_in else None,
        "total_out_bytes": total_out if have_out else None,
        "total_errors": total_errors if have_errors else None,
        "total_discards": sum(discards) if discards else None,
    }
    if points:
        # Exact figures from the raw samples replace those from the resampled series.
        stats.update(vm_client.interface_window_stats(device_id, if_descr, hours))
        if speed_bps:
            peaks = [stats[k] for k in ("peak_in_bps", "peak_out_bps") if stats[k] is not None]
            if peaks:
                stats["peak_utilization_pct"] = round(min(100.0, max(peaks) / speed_bps * 100), 2)

    return {
        "device_id": device_id,
        "if_index": (current or {}).get("if_index"),
        "if_descr": if_descr,
        "speed_bps": speed_bps,
        "hours": hours,
        "step_seconds": step_seconds,
        "current": current,
        "stats": stats,
        "points": points,
    }


def purge_old_metrics(db: Session, retention_days: int) -> int:
    """No-op now that DeviceMetric/InterfaceMetric live in VictoriaMetrics:
    retention there is enforced by the `-retentionPeriod` flag on the
    victoriametrics container (see docker-compose.yaml), not by an
    application-level sweep. Kept as a callable (returning 0) so any
    existing scheduled call site doesn't need to be torn out separately.
    """
    return 0


def poll_device_via_gateway_or_inprocess(db: Session, device: "Device", requested_by: str) -> dict:
    """Same result contract as poll_device() (a dict mirroring the old
    DeviceMetric row's columns), but dispatches through the Device
    Gateway when DEVICE_GATEWAY_ENABLED, since neither `api` nor `poller`
    hold DEVICE_CREDENTIAL_ENCRYPTION_KEY anymore (Section 4 key
    re-scoping) and so can't decrypt SNMP credentials themselves. Shared
    by every SNMP-poll call site outside the Gateway process itself
    (app.tasks.snmp_poll_task, app.api.devices/api.metrics's on-demand
    poll routes, app.main's background poll loop) so the branch isn't
    duplicated four times.

    Raises SnmpNotConfiguredError / credential_service.CredentialNotFoundError
    same as poll_device(), plus DeviceJobTimeoutError/DeviceJobFailedError
    when the Gateway path itself fails (rejected job, Gateway unreachable,
    etc.) -- callers already handling the first two should add handling
    for the Gateway-specific pair too.
    """
    from app.core.config import settings

    if not settings.DEVICE_GATEWAY_ENABLED:
        return poll_device(db, device)

    import json

    from app.services import device_job_service
    from app.services.device_job_service import DeviceOperation

    timeout_seconds = device_job_service.snmp_job_response_timeout_seconds()
    job_result = device_job_service.submit_job_sync(
        tenant_id=str(device.tenant_id),
        device_id=str(device.id),
        operation=DeviceOperation.SNMP_POLL,
        params={},
        requested_by=requested_by,
        timeout_seconds=timeout_seconds,
        ttl_seconds=int(timeout_seconds + 60),
    )
    return json.loads(job_result.output) if job_result.output else {}
