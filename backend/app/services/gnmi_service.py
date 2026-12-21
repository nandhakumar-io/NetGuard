"""gNMI streaming telemetry (dial-in SUBSCRIBE), alongside SNMP polling.

SNMP polling (app.services.snmp_service / metrics_service) only ever
answers "what were this device's counters as of the last poll" --
SNMP_POLL_INTERVAL_SECONDS defaults to 60s, so a flap or a burst that
happens and clears between two polls is invisible, and shrinking that
interval further just means walking every SNMP-enabled device's
interface table more often. gNMI SUBSCRIBE (RFC-adjacent, OpenConfig-
modeled; supported natively by Arista EOS, Juniper Junos, and Cisco
IOS-XE/XR) flips that: the device pushes updates on its own schedule
(a `sample_interval` as low as sub-second, hardware permitting) over a
single long-lived streamed RPC, instead of NetGuard polling for them.

This module is the gNMI counterpart to flow_service.py's UDP listeners,
but dial-in rather than dial-out: instead of one shared listener socket,
one _DeviceSubscription task is supervised per gnmi-enabled Device, each
holding its own SUBSCRIBE session open for as long as the device stays
reachable and supports_gnmi stays true.

Subscribed paths are OpenConfig interface state/counters
(/interfaces/interface/state/counters/...), which is the paths every
listed vendor implements against the same YANG model -- vendor-specific
paths (Cisco native YANG, Arista EOS-native paths) are deliberately not
used here for the same reason config_intent_service normalizes on a
common shape rather than one vendor's dialect: a path list this module
understands should work unmodified against any of the three platforms
rather than needing a per-vendor branch.

Updates are buffered in memory per device and flushed to InterfaceMetric
(source="gnmi") every settings.GNMI_METRIC_FLUSH_INTERVAL_SECONDS rather
than written on every single SUBSCRIBE update -- a device sampling at
1s across dozens of interfaces would otherwise be one INSERT per
interface per second, far more write volume than the Health/Interface
pages need to render a smooth graph.

Requires the `pygnmi` package (see requirements.txt) -- optional at
import time the same way LLMScorer's `anthropic`/`ollama` calls are:
the device gateway imports this module only when
GNMI_INPROCESS_STREAMING_ENABLED is true, and _DeviceSubscription.run
catches ImportError so a device flagged supports_gnmi=true on a build
without pygnmi installed degrades to "streaming unavailable" (surfaced
via last_gnmi_error) rather than crashing the gateway at import time.
"""
from __future__ import annotations

import asyncio
import dataclasses
import datetime
import logging
import re
import time
from dataclasses import dataclass

from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import SessionLocal
from app.models.device import Device
from app.models.gnmi_interface_poll_override import GnmiInterfacePollingOverride
from app.services import credential_service

logger = logging.getLogger("netguard.gnmi")

# OpenConfig interface counter/state leaves this module understands.
# (path, friendly_field) -- friendly_field maps onto the same shape
# InterfaceMetric already stores for SNMP-sourced rows, so the query
# layer (top-of-Health-tab charts, etc.) doesn't need to know which
# collection path produced a given row beyond the `source` column.
_SUBSCRIBE_PATHS: list[str] = [
    "/interfaces/interface/state/counters/in-octets",
    "/interfaces/interface/state/counters/out-octets",
    "/interfaces/interface/state/counters/in-errors",
    "/interfaces/interface/state/counters/out-errors",
    # Link speed so per-port utilization can be computed straight from the
    # stream. high-speed (Mbps) is the OpenConfig leaf Junos/EOS/IOS-XE
    # expose; ethernet port-speed (an identity like SPEED_10GB) is the
    # fallback for platforms that only publish that one.
    "/interfaces/interface/state/high-speed",
    "/interfaces/interface/ethernet/state/port-speed",
    "/interfaces/interface/state/admin-status",
    "/interfaces/interface/state/oper-status",
    "/system/cpus/cpu/state/total/avg",
    "/components/component/state/temperature/instant",
]
_INTERFACE_RATE_PATHS = frozenset(
    {
        "/interfaces/interface/state/counters/in-octets",
        "/interfaces/interface/state/counters/out-octets",
        "/interfaces/interface/state/high-speed",
        "/interfaces/interface/ethernet/state/port-speed",
    }
)
_SAFE_INTERFACE_NAME = re.compile(r"^[A-Za-z0-9_.:/ -]{1,128}$")


def build_subscriptions(
    sample_interval_ms: int,
    interface_overrides: dict[str, int] | None = None,
    interface_names: set[str] | None = None,
) -> list[dict]:
    overrides = interface_overrides or {}
    default_interval_ns = sample_interval_ms * 1_000_000
    if not overrides:
        return [
            {"path": path, "mode": "sample", "sample_interval": default_interval_ns}
            for path in _SUBSCRIBE_PATHS
        ]

    names = set(interface_names or ())
    names.update(overrides)
    if any(not _SAFE_INTERFACE_NAME.fullmatch(name) for name in names):
        raise ValueError("An interface name cannot be represented as a gNMI path")

    subscriptions: list[dict] = []
    for path in _SUBSCRIBE_PATHS:
        if path not in _INTERFACE_RATE_PATHS:
            subscriptions.append(
                {"path": path, "mode": "sample", "sample_interval": default_interval_ns}
            )
            continue
        for name in sorted(names):
            interval_ms = overrides.get(name, sample_interval_ms)
            subscriptions.append(
                {
                    "path": path.replace(
                        "/interfaces/interface/",
                        f"/interfaces/interface[name={name}]/",
                        1,
                    ),
                    "mode": "sample",
                    "sample_interval": interval_ms * 1_000_000,
                }
            )
    return subscriptions


def _counter_rate(
    previous: tuple[datetime.datetime, int] | None,
    current: int | None,
    updated: bool,
    timestamp: datetime.datetime,
) -> tuple[int | None, tuple[datetime.datetime, int] | None]:
    if not updated or current is None:
        return None, previous
    rate = None
    if previous is not None:
        elapsed = (timestamp - previous[0]).total_seconds()
        if elapsed >= 1 and current >= previous[1]:
            rate = int(round((current - previous[1]) * 8 / elapsed))
    return rate, (timestamp, current)


@dataclass
class _IfaceAccumulator:
    """Latest known value per counter for one interface on one device,
    updated in place as SUBSCRIBE updates stream in and read/reset by
    the periodic flush. Mirrors the columns InterfaceMetric already has
    so the flush is a straight field copy."""

    if_descr: str
    in_octets: int | None = None
    out_octets: int | None = None
    errors: int | None = None
    in_errors: int | None = None
    out_errors: int | None = None
    speed_bps: int | None = None
    admin_status: str | None = None
    oper_status: str | None = None


_IFACE_RE = re.compile(r"interface\[name=(.+?)\](?=/|$)")
_SPEED_RE = re.compile(r"SPEED_(\d+)(MB|GB|TB)", re.IGNORECASE)
_ALLOWED_TAILS = (("state",), ("ethernet", "state"))


def parse_interface_path(gnmi_path) -> tuple[str | None, str | None]:
    """(interface_name, leaf) for an OpenConfig interface leaf, or
    (None, None) for anything else (subinterfaces, other models).

    pygnmi's subscribe_stream hands back *string* paths like
    ``interfaces/interface[name=ge-0/0/0]/state/counters/in-octets`` (note
    the ``/`` inside the key -- Junos names contain them), while a raw
    protobuf Path exposes ``.elem``. Both are accepted. Only leaves
    directly under the interface's ``state`` (or ``ethernet/state``) are
    returned so a subinterface counter can never overwrite the parent
    port's.
    """
    if gnmi_path is None:
        return None, None
    if hasattr(gnmi_path, "elem"):
        names = [e.name for e in gnmi_path.elem]
        if "interface" not in names:
            return None, None
        idx = names.index("interface")
        key = gnmi_path.elem[idx].key
        iface = key["name"] if "name" in key else None
        tail = names[idx + 1 :]
    else:
        text = str(gnmi_path)
        m = _IFACE_RE.search(text)
        if not m:
            return None, None
        iface = m.group(1)
        tail = [t for t in text[m.end() :].split("/") if t]
    if not iface:
        return None, None
    direct_state = len(tail) >= 2 and tail[0] == "state"
    eth_state = len(tail) >= 3 and tail[0] == "ethernet" and tail[1] == "state"
    if not (direct_state or eth_state):
        return None, None
    return iface, tail[-1]


def _extract_interface_name(gnmi_path) -> str | None:
    return parse_interface_path(gnmi_path)[0]


def _leaf_name(gnmi_path) -> str | None:
    return parse_interface_path(gnmi_path)[1]


def parse_speed_bps(leaf: str, value) -> int | None:
    """high-speed is Mbps; port-speed is an identity such as
    ``openconfig-if-ethernet:SPEED_10GB``. Returns bits/second."""
    try:
        if leaf == "high-speed":
            mbps = int(float(value))
            return mbps * 1_000_000 if mbps > 0 else None
        if leaf == "port-speed":
            m = _SPEED_RE.search(str(value))
            if not m:
                return None
            unit = {"MB": 10**6, "GB": 10**9, "TB": 10**12}[m.group(2).upper()]
            return int(m.group(1)) * unit
    except (TypeError, ValueError):
        return None
    return None


def _as_int(value) -> int | None:
    """json_ietf encodes uint64 as a string; scalars only."""
    if isinstance(value, bool) or isinstance(value, (dict, list)):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


class _DeviceSubscription:
    """One long-lived gNMI SUBSCRIBE session for one device. Owns
    reconnect/backoff for its own device only -- a bad cert or an
    unreachable device never blocks or slows down any other device's
    session, since each runs as an independent asyncio task."""

    def __init__(self, device_id, interface_overrides: dict[str, int] | None = None) -> None:
        self.device_id = device_id
        self.interface_overrides = dict(interface_overrides or {})
        self._stop = asyncio.Event()
        self._accumulators: dict[str, _IfaceAccumulator] = {}
        self._lock = asyncio.Lock()
        self._last_flushed: dict[str, dict[str, tuple[datetime.datetime, int]]] = {}
        self._counter_dirty: dict[str, set[str]] = {}
        self._last_heartbeat_write = 0.0
        self._dirty = False
        self._last_errors: dict[str, int] = {}

    def stop(self) -> None:
        self._stop.set()

    async def run(self) -> None:
        flush_task = asyncio.create_task(self._flush_loop())
        try:
            while not self._stop.is_set():
                try:
                    await self._connect_and_stream()
                except ImportError:
                    self._record_error("pygnmi is not installed -- see requirements.txt")
                    return  # no point retrying; the dependency isn't there
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - never let one bad session crash the supervisor
                    self._record_error(str(exc))
                    logger.warning("gNMI session for device %s failed: %s", self.device_id, exc)

                if self._stop.is_set():
                    break
                await asyncio.sleep(settings.GNMI_RECONNECT_BACKOFF_SECONDS)
        finally:
            flush_task.cancel()
            await self._flush(final=True)

    def _record_error(self, message: str) -> None:
        db = SessionLocal()
        try:
            device = db.query(Device).filter(Device.id == self.device_id).first()
            if device:
                device.last_gnmi_error = message
                db.commit()
        finally:
            db.close()

    async def _connect_and_stream(self) -> None:
        # Imported lazily (not at module top) so the whole module still
        # imports cleanly -- and gnmi_service can still be unit-tested --
        # on a build where the optional pygnmi dependency isn't
        # installed; only a device actually flagged supports_gnmi=true
        # ever reaches this import.
        from pygnmi.client import gNMIclient

        from app.services.platform_drivers import resolve_platform_profile

        db = SessionLocal()
        try:
            device = db.query(Device).filter(Device.id == self.device_id).first()
            if not device or not device.supports_gnmi:
                self._stop.set()
                return
            device_id = device.id
            vendor = device.vendor.value if hasattr(device.vendor, "value") else str(device.vendor)
            default_port = resolve_platform_profile(vendor, getattr(device, "platform", None)).default_gnmi_port
            target = (device.ip_address, device.gnmi_port or default_port)
            username = device.gnmi_username
            password = credential_service.get_gnmi_password(device) if username else None
            sample_interval_ms = device.gnmi_sample_interval_ms or settings.GNMI_DEFAULT_SAMPLE_INTERVAL_MS
            use_tls = device.gnmi_use_tls
            skip_verify = device.gnmi_skip_verify
        finally:
            db.close()

        interface_names: set[str] = set()
        if self.interface_overrides:
            from app.core import vm_client

            interface_rows = await asyncio.to_thread(vm_client.latest_interface_metrics, device_id)
            interface_names = {
                str(row["if_descr"])
                for row in interface_rows
                if row.get("if_descr")
            }
            if not self.interface_overrides.keys() <= interface_names:
                raise RuntimeError("The overridden interface is not present in current telemetry")

        subscribe_request = {
            "subscription": build_subscriptions(
                sample_interval_ms,
                self.interface_overrides,
                interface_names,
            ),
            "mode": "stream",
            "encoding": "json_ietf",
        }

        async with gNMIclient(
            target=target,
            username=username,
            password=password,
            insecure=not use_tls,
            skip_verify=skip_verify,
        ) as client:
            self._record_error(None)  # clear any previous error now that the session is up
            async for update in client.subscribe_stream(subscribe=subscribe_request):
                if self._stop.is_set():
                    break
                await self._handle_update(update)

    async def _handle_update(self, update) -> None:
        notification = getattr(update, "update", None) or update.get("update") if isinstance(update, dict) else None
        if not notification:
            return
        down_transitions: list[str] = []
        prefix = notification.get("prefix") if isinstance(notification, dict) else getattr(notification, "prefix", None)
        for u in getattr(notification, "update", []) or notification.get("update", []):
            path = u.path if hasattr(u, "path") else u.get("path")
            value = u.val if hasattr(u, "val") else u.get("val")
            if isinstance(path, str) and prefix and isinstance(prefix, str) and "interface[" not in path:
                path = f"{prefix.rstrip('/')}/{path.lstrip('/')}"
            iface, leaf = parse_interface_path(path)
            if not iface or leaf is None or value is None:
                continue

            async with self._lock:
                acc = self._accumulators.setdefault(iface, _IfaceAccumulator(if_descr=iface))
                self._dirty = True
                if leaf == "in-octets":
                    acc.in_octets = _as_int(value)
                    if acc.in_octets is not None:
                        self._counter_dirty.setdefault(iface, set()).add("in")
                elif leaf == "out-octets":
                    acc.out_octets = _as_int(value)
                    if acc.out_octets is not None:
                        self._counter_dirty.setdefault(iface, set()).add("out")
                elif leaf == "in-errors":
                    acc.in_errors = _as_int(value)
                elif leaf == "out-errors":
                    acc.out_errors = _as_int(value)
                elif leaf in ("high-speed", "port-speed"):
                    speed = parse_speed_bps(leaf, value)
                    # high-speed wins when both are published
                    if speed and (leaf == "high-speed" or acc.speed_bps is None):
                        acc.speed_bps = speed
                elif leaf == "admin-status":
                    acc.admin_status = str(value).lower()
                elif leaf == "oper-status":
                    new_status = str(value).lower()
                    if acc.oper_status and acc.oper_status != new_status and "down" in new_status:
                        down_transitions.append(iface)
                    acc.oper_status = new_status

        # Heartbeat timestamp: at most one DB write per few seconds unless a
        # port just went down (that must raise its alert immediately) --
        # a 1s sample interval across a whole device would otherwise be a
        # commit per update.
        now_mono = time.monotonic()
        if not down_transitions and now_mono - self._last_heartbeat_write < 5:
            return
        self._last_heartbeat_write = now_mono

        db = SessionLocal()
        try:
            device = db.query(Device).filter(Device.id == self.device_id).first()
            if device:
                device.last_gnmi_update_at = datetime.datetime.now(datetime.timezone.utc)
                if down_transitions:
                    from app.models.alert import AlertSeverity, AlertSource
                    from app.services import alert_service

                    for if_name in down_transitions:
                        alert_service.raise_alert(
                            db,
                            device_id=device.id,
                            severity=AlertSeverity.WARNING,
                            source=AlertSource.HEALTH_POLL,
                            category="Interface Down (gNMI)",
                            message=f"gNMI telemetry reported interface {if_name} down on {device.hostname}",
                        )
                db.commit()
        finally:
            db.close()

    async def _flush_loop(self) -> None:
        try:
            while not self._stop.is_set():
                await asyncio.sleep(settings.GNMI_METRIC_FLUSH_INTERVAL_SECONDS)
                await self._flush()
        except asyncio.CancelledError:
            pass

    async def _flush(self, final: bool = False) -> None:
        async with self._lock:
            if not self._accumulators:
                return
            # Nothing streamed since the last flush (session dropped,
            # device silent): writing again would repeat stale counters and
            # derive a false 0 bps rate, so skip until fresh data arrives.
            if not self._dirty and not final:
                return
            self._dirty = False
            # Copies, so updates arriving while the write runs in a worker
            # thread can't mutate what is being written.
            snapshot = {k: dataclasses.replace(v) for k, v in self._accumulators.items()}
            counter_updates = {k: set(v) for k, v in self._counter_dirty.items()}
            self._counter_dirty.clear()

        from app.core import vm_client

        def _write(db: Session) -> None:
            entries = []
            timestamp = datetime.datetime.now(datetime.timezone.utc)
            for iface, acc in snapshot.items():
                octets_total = None
                if acc.in_octets is not None or acc.out_octets is not None:
                    octets_total = (acc.in_octets or 0) + (acc.out_octets or 0)
                in_bps = out_bps = None
                last = self._last_flushed.setdefault(iface, {})
                changed_counters = counter_updates.get(iface, set())
                for direction, current in (("in", acc.in_octets), ("out", acc.out_octets)):
                    rate, baseline = _counter_rate(
                        last.get(direction),
                        current,
                        direction in changed_counters,
                        timestamp,
                    )
                    if baseline is not None:
                        last[direction] = baseline
                    if direction == "in":
                        in_bps = rate
                    else:
                        out_bps = rate
                errors_total = None
                if acc.in_errors is not None or acc.out_errors is not None:
                    errors_total = (acc.in_errors or 0) + (acc.out_errors or 0)
                error_delta = None
                prev_err = self._last_errors.get(iface)
                if errors_total is not None:
                    if prev_err is not None and errors_total >= prev_err:
                        error_delta = errors_total - prev_err
                    self._last_errors[iface] = errors_total
                in_util = out_util = None
                if acc.speed_bps:
                    if in_bps is not None:
                        in_util = max(0.0, min(100.0, round(in_bps / acc.speed_bps * 100, 2)))
                    if out_bps is not None:
                        out_util = max(0.0, min(100.0, round(out_bps / acc.speed_bps * 100, 2)))
                entries.append(
                    {
                        "if_index": iface,
                        "if_descr": acc.if_descr,
                        "octets_total": octets_total,
                        "speed_bps": acc.speed_bps,
                        "errors": errors_total,
                        "error_delta": error_delta,
                        "in_octets": acc.in_octets,
                        "out_octets": acc.out_octets,
                        "in_bps": in_bps,
                        "out_bps": out_bps,
                        "in_utilization_pct": in_util,
                        "out_utilization_pct": out_util,
                        # same convention as the SNMP path: the busier direction
                        "utilization_pct": max((u for u in (in_util, out_util) if u is not None), default=None),
                    }
                )

            if entries:
                device = db.query(Device).filter(Device.id == self.device_id).first()
                if not device:
                    return
                vm_client.write_interface_polls(
                    device_id=self.device_id,
                    hostname=device.hostname,
                    timestamp=timestamp,
                    entries=entries,
                )

        db = SessionLocal()
        try:
            await asyncio.to_thread(_write, db)
        except Exception:
            logger.exception("Failed to flush gNMI metrics for device %s", self.device_id)
            db.rollback()
        finally:
            db.close()


class GnmiSupervisor:
    """Reconciles the running set of _DeviceSubscription tasks against
    Device.supports_gnmi on a poll cadence -- so flagging a device on/off
    from the UI takes effect within GNMI_DEVICE_ROSTER_REFRESH_SECONDS
    without an app restart, the same way SNMP's poll sweep already picks
    up newly-enabled devices on its own next tick."""

    def __init__(self) -> None:
        self._subscriptions: dict[str, tuple[_DeviceSubscription, asyncio.Task]] = {}
        self._interface_overrides: dict[str, tuple[tuple[str, int], ...]] = {}
        self._stop = asyncio.Event()
        self._loop_task: asyncio.Task | None = None

    async def start(self) -> None:
        self._loop_task = asyncio.create_task(self._reconcile_loop())

    async def stop(self) -> None:
        self._stop.set()
        if self._loop_task:
            self._loop_task.cancel()
            await asyncio.gather(self._loop_task, return_exceptions=True)
        for sub, task in self._subscriptions.values():
            sub.stop()
            task.cancel()
        await asyncio.gather(
            *(task for _sub, task in self._subscriptions.values()),
            return_exceptions=True,
        )
        self._subscriptions.clear()
        self._interface_overrides.clear()

    async def _reconcile_loop(self) -> None:
        try:
            while not self._stop.is_set():
                await self._reconcile_once()
                await asyncio.to_thread(self._write_heartbeat)
                await asyncio.sleep(settings.GNMI_DEVICE_ROSTER_REFRESH_SECONDS)
        except asyncio.CancelledError:
            pass

    def _write_heartbeat(self) -> None:
        """Persists this reconcile tick's subscription status so
        GET /gnmi/status (running in the `api` process, a different
        container than this supervisor since the Section 4 key
        re-scoping) can read real status from the DB instead of an
        in-process singleton it no longer shares with the supervisor.
        Best-effort: a DB hiccup here shouldn't take down the reconcile
        loop itself, just leave the heartbeat stale until the next tick
        (which the API route already treats as "not subscribed" -- see
        its staleness check)."""
        now = datetime.datetime.now(datetime.timezone.utc)
        live_status = self.status()
        db = SessionLocal()
        try:
            for device_id_str, active in live_status.items():
                device = db.query(Device).filter(Device.id == device_id_str).first()
                if device is not None:
                    device.gnmi_subscription_active = active
                    device.gnmi_subscription_heartbeat_at = now
            db.commit()
        except Exception:
            logger.exception("gnmi_service: failed to write subscription heartbeat")
            db.rollback()
        finally:
            db.close()

    async def _reconcile_once(self) -> None:
        def _fetch_configuration() -> tuple[set[str], dict[str, dict[str, int]]]:
            db = SessionLocal()
            try:
                enabled = {
                    str(device_id)
                    for (device_id,) in db.query(Device.id).filter(Device.supports_gnmi.is_(True)).all()
                }
                now = datetime.datetime.now(datetime.timezone.utc)
                overrides: dict[str, dict[str, int]] = {}
                for row in db.query(GnmiInterfacePollingOverride).filter(
                    GnmiInterfacePollingOverride.expires_at > now
                ):
                    overrides.setdefault(str(row.device_id), {})[row.if_descr] = row.sample_interval_ms
                return enabled, overrides
            finally:
                db.close()

        enabled_ids, overrides_by_device = await asyncio.to_thread(_fetch_configuration)
        current_ids = set(self._subscriptions.keys())

        for device_id in enabled_ids:
            overrides = overrides_by_device.get(device_id, {})
            signature = tuple(sorted(overrides.items()))
            existing = self._subscriptions.get(device_id)
            if (
                existing is not None
                and self._interface_overrides.get(device_id) == signature
                and not existing[1].done()
            ):
                continue
            if existing is not None:
                old_sub, old_task = self._subscriptions.pop(device_id)
                old_sub.stop()
                old_task.cancel()
                await asyncio.gather(old_task, return_exceptions=True)

            sub = _DeviceSubscription(device_id, overrides)
            task = asyncio.create_task(sub.run())
            self._subscriptions[device_id] = (sub, task)
            self._interface_overrides[device_id] = signature
            logger.info(
                "Started gNMI SUBSCRIBE session for device %s with %d temporary interface overrides",
                device_id,
                len(overrides),
            )

        for device_id in current_ids - enabled_ids:
            sub, task = self._subscriptions.pop(device_id)
            sub.stop()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            self._interface_overrides.pop(device_id, None)
            logger.info("Stopped gNMI SUBSCRIBE session for device %s (supports_gnmi disabled)", device_id)

    def status(self) -> dict[str, bool]:
        """device_id -> whether a subscription task is currently running.
        Used by the /gnmi/status API for a lightweight "is this actually
        streaming" check without querying InterfaceMetric."""
        return {device_id: not task.done() for device_id, (_sub, task) in self._subscriptions.items()}


_supervisor: GnmiSupervisor | None = None


async def start_gnmi_supervisor() -> GnmiSupervisor:
    global _supervisor
    if _supervisor is None:
        _supervisor = GnmiSupervisor()
        await _supervisor.start()
    return _supervisor


async def stop_gnmi_supervisor() -> None:
    global _supervisor
    if _supervisor is not None:
        await _supervisor.stop()
        _supervisor = None


def get_supervisor() -> GnmiSupervisor | None:
    return _supervisor
