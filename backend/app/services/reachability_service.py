"""Device reachability (ping) sweep.

Device.status previously only ever got set to ONLINE in one place --
app.api.gns3, when a device is imported from a GNS3 lab topology -- and
was never otherwise updated. Any manually-added ("non-lab") device stayed
at its creation-time default (UNKNOWN) forever, regardless of whether it
was actually reachable, since nothing else in the codebase ever touched
Device.status.

This runs independently of SNMP polling (app.services.metrics_service):
plenty of real devices don't have SNMP configured at all, but should
still show accurate online/offline status from a basic reachability
check. Reachable devices are DEGRADED only when an operator explicitly
sets their manual degraded override; health readings and interface errors
remain visible through their own metrics and alerts.
"""
import datetime
import platform
import socket
import subprocess

from sqlalchemy.orm import Session

from app.core import vm_client
from app.core.config import settings
from app.models.alert import AlertSource
from app.models.device import Device, DeviceStatus
from app.models.device_status_history import DeviceStatusHistory
from app.services import alert_service, event_bus, notification_service
from app.services.device_status_service import status_for_reachability

# Ports tried, in order, for the TCP-connect reachability check -- this is
# the *primary* signal (see is_reachable() below), not ICMP ping.
# Rationale: ICMP ping requires either the `ping` binary being present in
# the runtime image (frequently missing from slim/distroless containers)
# or raw-socket privileges (CAP_NET_RAW, routinely dropped by container
# runtimes/orchestrators for security) -- so a container that's otherwise
# perfectly able to reach a device over the network can still make every
# single ping fail, which would make Device.status *worse* than the
# UNKNOWN it replaces (a confidently wrong OFFLINE instead of an honest
# "don't know yet"). A plain TCP connect needs neither: it's a normal
# outbound socket, same as any other network call this app already makes.
# SSH (22) covers the overwhelming majority of managed network gear;
# 443/80 catch REST/web-managed devices; 23 catches older Telnet-only kit.
_TCP_PROBE_PORTS = (22, 443, 80, 23)


def _probe_single_port(ip_address: str, port: int, timeout: float) -> bool:
    try:
        with socket.create_connection((ip_address, port), timeout=timeout):
            return True
    except OSError:
        return False


def _tcp_probe(ip_address: str, timeout: float) -> bool:
    from concurrent.futures import ThreadPoolExecutor, as_completed

    pool = ThreadPoolExecutor(max_workers=len(_TCP_PROBE_PORTS), thread_name_prefix="tcp-probe")
    try:
        futures = [pool.submit(_probe_single_port, ip_address, port, timeout) for port in _TCP_PROBE_PORTS]
        for fut in as_completed(futures):
            try:
                if fut.result():
                    return True
            except Exception:  # noqa: BLE001
                continue
        return False
    finally:
        # Don't block caller waiting on slow remaining port timeouts once one port answered
        pool.shutdown(wait=False, cancel_futures=True)


def _icmp_ping(ip_address: str, timeout: float = 1.0, count: int = 1) -> bool | None:
    """Best-effort ICMP ping. Returns None (not False) if the `ping`
    binary itself isn't available, so callers can tell "confirmed
    unreachable" apart from "couldn't even try" -- collapsing those into
    the same False would make an environment with no `ping` binary look
    identical to a genuinely dead device.
    """
    is_windows = platform.system().lower() == "windows"
    count_flag = "-n" if is_windows else "-c"
    timeout_flag = "-w" if is_windows else "-W"
    timeout_value = str(int(timeout * 1000)) if is_windows else str(max(1, int(timeout)))

    try:
        result = subprocess.run(
            ["ping", count_flag, str(count), timeout_flag, timeout_value, ip_address],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout * count + 2,
        )
        return result.returncode == 0
    except FileNotFoundError:
        return None  # no `ping` binary in this image -- not a reachability signal either way
    except Exception:  # noqa: BLE001 - any other ping failure reads as "not confirmed up"
        return False


def is_reachable(ip_address: str, timeout: float = 1.0) -> bool:
    """A device counts as reachable if EITHER a TCP connect to one of its
    likely management ports succeeds, OR ICMP ping gets a reply. TCP is
    checked first (and is the one guaranteed to work everywhere -- see
    module docstring); ICMP is an extra positive signal for devices that
    only answer ping and have no management port open to this host
    (e.g. behind an ACL that permits ICMP but not the probed TCP ports).
    """
    if _tcp_probe(ip_address, timeout):
        return True
    return bool(_icmp_ping(ip_address, timeout))


def ping_host(ip_address: str, timeout: float = 1.0, count: int = 1) -> bool:
    """Backwards-compatible alias -- prefer is_reachable() for new code;
    this name is kept because it's the more obviously-named entry point
    for anyone skimming for "how do we check if a device is up"."""
    return is_reachable(ip_address, timeout=timeout)


def measure_packet_loss_pct(ip_address: str, timeout: float = 1.0, count: int = 5) -> float | None:
    """Fires `count` individual ICMP probes and returns the % that got no
    reply (0-100), or None if the `ping` binary isn't available in this
    image at all (see _icmp_ping's docstring -- same "couldn't even try"
    vs "confirmed unreachable" distinction). Backs the
    PING_PACKET_LOSS_PCT custom alert-rule metric.

    Deliberately sends `count` separate single-probe pings rather than
    one `ping -c N` call and parsing its "X% packet loss" summary line:
    that summary's wording/format differs across ping implementations
    (iputils vs BusyBox vs Windows), which is fragile to parse reliably,
    whereas a bool per _icmp_ping() call is already normalized.
    """
    results = [_icmp_ping(ip_address, timeout=timeout, count=1) for _ in range(count)]
    if all(r is None for r in results):
        return None  # no `ping` binary at all -- not a loss measurement, just unavailable
    attempted = [r for r in results if r is not None]
    lost = sum(1 for r in attempted if r is False)
    return round(100.0 * lost / len(attempted), 1) if attempted else None


def _probe_tcp(ip_address: str, port: int, timeout: float = 1.0) -> bool:
    try:
        with socket.create_connection((ip_address, port), timeout=timeout):
            return True
    except OSError:
        return False


def _format_downtime(seconds: int) -> str:
    if seconds >= 86400:
        days, rem = divmod(seconds, 86400)
        hours = rem // 3600
        return f"{days}d {hours}h" if hours else f"{days}d"
    if seconds >= 3600:
        hours, rem = divmod(seconds, 3600)
        mins = rem // 60
        return f"{hours}h {mins}m" if mins else f"{hours}h"
    mins = max(1, seconds // 60)
    return f"{mins}m"


def _device_down_since(db: Session, device_id) -> datetime.datetime:
    row = (
        db.query(DeviceStatusHistory.changed_at)
        .filter(DeviceStatusHistory.device_id == device_id, DeviceStatusHistory.status == DeviceStatus.OFFLINE)
        .order_by(DeviceStatusHistory.changed_at.desc())
        .first()
    )
    ts = row[0] if row else None
    if ts is None:
        return datetime.datetime.now(datetime.timezone.utc)
    if ts.tzinfo is None:
        return ts.replace(tzinfo=datetime.timezone.utc)
    return ts


def check_device(db: Session, device: Device) -> DeviceStatus:
    """Pings a device and updates+commits its Device.status, returning
    the new status. Reachable devices are further downgraded to DEGRADED
    if their most recent SNMP health reading (if any, within the last two
    poll intervals so stale readings don't linger) was yellow/red --
    "reachable but unhealthy" is a more useful status than a flat ONLINE
    for a device already flagged as struggling.
    """
    was_offline_now = device.status == DeviceStatus.OFFLINE
    reachable = is_reachable(device.ip_address, timeout=settings.REACHABILITY_PING_TIMEOUT_SECONDS)

    # TCP/ICMP failing doesn't necessarily mean the device is actually down:
    # is_reachable() only probes SSH/HTTPS/HTTP/Telnet + ICMP (see its
    # docstring) -- plenty of switches/APs are locked down to answer *only*
    # SNMP (161/UDP) from this host, with management ports closed/filtered
    # and ICMP blocked by ACL. Previously that combination made this sweep
    # flip the device to OFFLINE ("failed to connect") on every run, even
    # seconds after metrics_service.poll_device() had just confirmed it
    # answering SNMP fine -- the two subsystems disagreed and this one won
    # every time since it runs independently and unconditionally overwrites
    # Device.status. If SNMP is configured and a poll inside the current
    # freshness window came back with real data (uptime_seconds present,
    # no last_snmp_poll_error), treat that as reachability evidence too.
    snmp_reachable = False
    if not reachable and device.supports_snmp:
        effective_interval = max(
            int(settings.SNMP_POLL_INTERVAL_SECONDS or 60),
            int(device.snmp_poll_interval_seconds or 0),
            180,
        )
        freshness_cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(
            seconds=effective_interval * 3
        )
        latest = vm_client.latest_device_metrics(device.id)
        if latest is not None and latest.get("polled_at") is not None:
            polled_at = latest["polled_at"]
            if polled_at.tzinfo is None:
                polled_at = polled_at.replace(tzinfo=datetime.timezone.utc)
            has_live_sample = (
                latest.get("uptime_seconds") is not None
                or latest.get("cpu_utilization_pct") is not None
                or latest.get("health_score") is not None
            )
            snmp_reachable = bool(polled_at >= freshness_cutoff and has_live_sample)

    new_status = status_for_reachability(device, reachable=reachable or snmp_reachable)

    if device.status != new_status:
        was_offline = device.status == DeviceStatus.OFFLINE
        db.add(DeviceStatusHistory(device_id=device.id, status=new_status, previous_status=device.status))
        device.status = new_status
        db.commit()

        # Push the new node color to every open Topology tab immediately --
        # a NOC wall display watching this page needs to see a device drop
        # offline the moment it's detected, not on the next manual refresh.
        event_bus.publish_event(
            "device_status_changed",
            channel=event_bus.TOPOLOGY_CHANNEL,
            device_id=str(device.id),
            status=new_status.value,
        )

    if new_status == DeviceStatus.OFFLINE:
        netconf_port = int(getattr(device, "netconf_port", None) or 830)
        ssh_ok = _probe_tcp(device.ip_address, 22, timeout=1.0)
        netconf_ok = _probe_tcp(device.ip_address, netconf_port, timeout=1.0) if device.supports_netconf else None
        down_since = _device_down_since(db, device.id)
        down_seconds = max(0, int((datetime.datetime.now(datetime.timezone.utc) - down_since).total_seconds()))
        down_label = _format_downtime(down_seconds)

        if down_seconds >= 86400:
            priority_tag = "P1 · Extended Outage"
        elif down_seconds >= 3600:
            priority_tag = "P2 · Prolonged Outage"
        else:
            priority_tag = "P3 · Down"

        parts = [
            f"Ping/TCP: {'OK' if reachable else 'FAIL'}",
            f"SNMP: {'OK' if snmp_reachable else 'FAIL'}" if device.supports_snmp else "SNMP: n/a",
        ]
        if netconf_ok is not None:
            parts.append(f"NETCONF({netconf_port}): {'OK' if netconf_ok else 'FAIL'}")
        parts.append(f"SSH(22): {'OK' if ssh_ok else 'FAIL'}")

        msg = (
            f"{device.hostname} ({device.ip_address}) is unreachable — "
            + " | ".join(parts)
            + f" · Down for {down_label} ({priority_tag})"
        )
        alert_service.raise_alert(
            db,
            device_id=device.id,
            severity="critical",
            source=AlertSource.HEALTH_POLL,
            category="Device Unreachable",
            message=msg,
        )
        if not was_offline_now:
            try:
                from app.services import ai_outage_summary_service

                ai_outage_summary_service.trigger_for_device_down(
                    db,
                    device,
                    reachability_summary=" | ".join(parts),
                )
            except Exception:  # noqa: BLE001
                pass
    elif was_offline_now:
        resolved_alert = alert_service.auto_resolve(
            db,
            device_id=device.id,
            category="Device Unreachable",
            note=f"{device.hostname} ({device.ip_address}) is responding again",
        )
        for category in (
            "Device Outage AI Summary",
            "Scheduled Configuration Backup Skipped",
            "Scheduled Drift Scan Skipped",
        ):
            alert_service.auto_resolve(
                db,
                device_id=device.id,
                category=category,
                note=f"{device.hostname} is responding again.",
            )
        if resolved_alert is not None:
            notification_service.notify(
                event="Device Recovered",
                message=f"{device.hostname} ({device.ip_address}) is back online",
                severity="resolved",
                device_hostname=device.hostname,
                alert_id=resolved_alert.id,
                tenant_id=device.tenant_id,
            )

    return new_status
