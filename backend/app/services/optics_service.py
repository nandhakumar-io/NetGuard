"""Optical Transceiver / DOM (Digital Optical Monitoring) SNMP walker & persistence.

Walks standard ENTITY-MIB + ENTITY-SENSOR-MIB (RFC 3433, used by Cisco IOS-XE,
NX-OS, Arista EOS) as well as Juniper JUNIPER-DOM-MIB (`jnxDomCurrentTable`),
converting raw values to dBm / Celsius / mA / Volts and flagging failing optics
before CRC errors and link flaps occur.
"""
from __future__ import annotations

import logging
import math
import re
from datetime import datetime, timezone

from sqlalchemy.orm import Session

from app.models.alert import AlertSeverity, AlertSource
from app.models.device import Device
from app.models.network_ops import OpticalTransceiverReading
from app.services import alert_service
from app.services.snmp_service import SnmpAuthConfig, _walk

logger = logging.getLogger("netguard.optics")

# ENTITY-MIB + ENTITY-SENSOR-MIB (RFC 3433)
_OID_ENT_PHYS_DESCR = "1.3.6.1.2.1.47.1.1.1.1.2"
_OID_SENSOR_TYPE = "1.3.6.1.2.1.99.1.1.1.1"
_OID_SENSOR_SCALE = "1.3.6.1.2.1.99.1.1.1.2"
_OID_SENSOR_PRECISION = "1.3.6.1.2.1.99.1.1.1.3"
_OID_SENSOR_VALUE = "1.3.6.1.2.1.99.1.1.1.4"

# Juniper DOM MIB (jnxDomCurrentEntry)
_OID_JNX_DOM_RX = "1.3.6.1.4.1.2636.3.60.1.1.1.1.5"    # 0.01 dBm
_OID_JNX_DOM_TX = "1.3.6.1.4.1.2636.3.60.1.1.1.1.7"    # 0.01 dBm
_OID_JNX_DOM_TEMP = "1.3.6.1.4.1.2636.3.60.1.1.1.1.8"  # Celsius
_OID_JNX_DOM_BIAS = "1.3.6.1.4.1.2636.3.60.1.1.1.1.6"  # uA
_OID_IF_NAME = "1.3.6.1.2.1.31.1.1.1.1"

# RFC 3433 entPhySensorScale exponents (10**exp)
_SCALE_EXP = {
    "1": -24, "2": -21, "3": -18, "4": -15, "5": -12,
    "6": -9, "7": -6, "8": -3, "9": 0, "10": 3, "11": 6,
}

# Thresholds (standard SFP/SFP+ DOM operational bands)
RX_WARN_LOW_DBM = -18.0
RX_CRIT_LOW_DBM = -24.0
RX_WARN_HIGH_DBM = 1.0
TX_WARN_LOW_DBM = -12.0
TEMP_WARN_C = 70.0
TEMP_CRIT_C = 80.0


def _classify_reading(
    *, rx_dbm: float | None, tx_dbm: float | None, temp_c: float | None
) -> str:
    if (rx_dbm is not None and rx_dbm <= RX_CRIT_LOW_DBM) or (
        temp_c is not None and temp_c >= TEMP_CRIT_C
    ):
        return "critical"
    if (
        (rx_dbm is not None and (rx_dbm <= RX_WARN_LOW_DBM or rx_dbm >= RX_WARN_HIGH_DBM))
        or (tx_dbm is not None and tx_dbm <= TX_WARN_LOW_DBM)
        or (temp_c is not None and temp_c >= TEMP_WARN_C)
    ):
        return "warning"
    return "ok"


def _scale_sensor_value(raw_val: str, scale_code: str | None, precision_str: str | None) -> float | None:
    try:
        val = float(str(raw_val).strip())
        prec = int(str(precision_str).strip()) if precision_str is not None else 0
        exp = _SCALE_EXP.get(str(scale_code).strip(), 0) if scale_code is not None else 0
        return val * (10.0 ** (exp - prec))
    except (ValueError, TypeError):
        return None


def _watts_to_dbm(watts: float | None) -> float | None:
    if watts is None or watts <= 0:
        return None
    return round(10.0 * math.log10(watts * 1000.0), 2)


def _extract_iface_from_sensor_descr(descr: str) -> tuple[str, str | None]:
    """Extracts (interface_name, metric_kind) from sensor descriptions such as
    'Te1/0/1 Receive Power Sensor' or 'Ethernet1/1 DOM Tx Power'."""
    lower = descr.lower()
    kind = None
    if any(k in lower for k in ("rx", "receive")):
        kind = "rx"
    elif any(k in lower for k in ("tx", "transmit")):
        kind = "tx"
    elif "temp" in lower:
        kind = "temp"
    elif "bias" in lower or "current" in lower:
        kind = "bias"
    elif "volt" in lower:
        kind = "voltage"

    m = re.match(r"^([A-Za-z]+[\d/.\-:]+)", descr.strip())
    iface = m.group(1) if m else descr.strip().split(" ")[0]
    return iface, kind


def walk_optical_dom(ip_address: str, auth: SnmpAuthConfig, timeout: float = 3.0) -> list[dict]:
    """Best-effort SNMP walk of optical DOM sensors (Juniper DOM MIB first, then
    RFC 3433 ENTITY-SENSOR-MIB)."""
    readings: list[dict] = []

    # 1. Juniper JUNIPER-DOM-MIB
    try:
        jnx_rx = _walk(ip_address, auth, _OID_JNX_DOM_RX, timeout)
        if jnx_rx:
            jnx_tx = _walk(ip_address, auth, _OID_JNX_DOM_TX, timeout)
            jnx_temp = _walk(ip_address, auth, _OID_JNX_DOM_TEMP, timeout)
            jnx_bias = _walk(ip_address, auth, _OID_JNX_DOM_BIAS, timeout)
            if_names = _walk(ip_address, auth, _OID_IF_NAME, timeout)
            for idx, raw_rx in jnx_rx.items():
                try:
                    rx_dbm = round(float(raw_rx) / 100.0, 2)
                except (ValueError, TypeError):
                    rx_dbm = None
                try:
                    tx_dbm = round(float(jnx_tx[idx]) / 100.0, 2) if idx in jnx_tx else None
                except (ValueError, TypeError):
                    tx_dbm = None
                try:
                    temp_c = round(float(jnx_temp[idx]), 1) if idx in jnx_temp else None
                except (ValueError, TypeError):
                    temp_c = None
                try:
                    bias_ma = round(float(jnx_bias[idx]) / 1000.0, 2) if idx in jnx_bias else None
                except (ValueError, TypeError):
                    bias_ma = None
                iface = if_names.get(idx, f"ifIndex-{idx}")
                readings.append({
                    "sensor_index": str(idx),
                    "interface_name": iface,
                    "rx_power_dbm": rx_dbm,
                    "tx_power_dbm": tx_dbm,
                    "temperature_c": temp_c,
                    "bias_ma": bias_ma,
                    "voltage_v": None,
                    "status": _classify_reading(rx_dbm=rx_dbm, tx_dbm=tx_dbm, temp_c=temp_c),
                })
            return readings
    except Exception:
        logger.debug("optics: Juniper DOM walk failed for %s", ip_address, exc_info=True)

    # 2. RFC 3433 ENTITY-SENSOR-MIB + ENTITY-MIB
    try:
        s_types = _walk(ip_address, auth, _OID_SENSOR_TYPE, timeout)
        if not s_types:
            return []
        s_vals = _walk(ip_address, auth, _OID_SENSOR_VALUE, timeout)
        s_scales = _walk(ip_address, auth, _OID_SENSOR_SCALE, timeout)
        s_precs = _walk(ip_address, auth, _OID_SENSOR_PRECISION, timeout)
        descrs = _walk(ip_address, auth, _OID_ENT_PHYS_DESCR, timeout)

        grouped: dict[str, dict] = {}
        for idx, stype in s_types.items():
            descr = str(descrs.get(idx) or "")
            if not descr:
                continue
            iface, kind = _extract_iface_from_sensor_descr(descr)
            if kind is None:
                continue
            val = _scale_sensor_value(s_vals.get(idx), s_scales.get(idx), s_precs.get(idx))
            if val is None:
                continue
            row = grouped.setdefault(
                iface,
                {
                    "sensor_index": str(idx),
                    "interface_name": iface,
                    "rx_power_dbm": None,
                    "tx_power_dbm": None,
                    "temperature_c": None,
                    "bias_ma": None,
                    "voltage_v": None,
                },
            )
            stype_str = str(stype).strip()
            # entPhySensorType: 14=dBm, 13=watts (some vendors report mW as watts scaled), 8=celsius, 5=amperes, 3/4=volts
            if kind == "rx":
                row["rx_power_dbm"] = round(val, 2) if stype_str == "14" else _watts_to_dbm(val)
            elif kind == "tx":
                row["tx_power_dbm"] = round(val, 2) if stype_str == "14" else _watts_to_dbm(val)
            elif kind == "temp" and stype_str == "8":
                row["temperature_c"] = round(val, 1)
            elif kind == "bias" and stype_str == "5":
                row["bias_ma"] = round(val * 1000.0, 2)
            elif kind == "voltage" and stype_str in ("3", "4"):
                row["voltage_v"] = round(val, 2)

        for row in grouped.values():
            if any(row[k] is not None for k in ("rx_power_dbm", "tx_power_dbm", "temperature_c", "bias_ma", "voltage_v")):
                row["status"] = _classify_reading(
                    rx_dbm=row["rx_power_dbm"],
                    tx_dbm=row["tx_power_dbm"],
                    temp_c=row["temperature_c"],
                )
                readings.append(row)
    except Exception:
        logger.debug("optics: ENTITY-SENSOR walk failed for %s", ip_address, exc_info=True)

    return readings


def sync_device_optics(db: Session, device: Device, auth: SnmpAuthConfig) -> list[dict]:
    """Walks optical DOM telemetry for `device`, persists current readings, and
    raises alerts for warning/critical optical power or transceiver temps."""
    rows = walk_optical_dom(device.ip_address, auth)
    now = datetime.now(timezone.utc)

    db.query(OpticalTransceiverReading).filter(OpticalTransceiverReading.device_id == device.id).delete()
    for r in rows:
        db.add(
            OpticalTransceiverReading(
                tenant_id=device.tenant_id,
                device_id=device.id,
                sensor_index=r["sensor_index"],
                interface_name=r["interface_name"],
                tx_power_dbm=r["tx_power_dbm"],
                rx_power_dbm=r["rx_power_dbm"],
                temperature_c=r["temperature_c"],
                bias_ma=r["bias_ma"],
                voltage_v=r["voltage_v"],
                status=r["status"],
                polled_at=now,
            )
        )
    db.commit()

    degraded = [r for r in rows if r["status"] in ("warning", "critical")]
    if degraded:
        worst = "critical" if any(r["status"] == "critical" for r in degraded) else "warning"
        summary = "; ".join(
            f"{r['interface_name']} (Rx={r['rx_power_dbm']}dBm, Temp={r['temperature_c']}C)"
            for r in degraded[:4]
        )
        alert_service.raise_alert(
            db,
            device_id=device.id,
            severity=AlertSeverity.CRITICAL if worst == "critical" else AlertSeverity.WARNING,
            source=AlertSource.HEALTH_POLL,
            category="Optical DOM Degradation",
            message=f"{device.hostname}: {len(degraded)} transceiver(s) out of spec — {summary}",
        )

    return rows


def list_device_optics(db: Session, device_id) -> list[OpticalTransceiverReading]:
    return (
        db.query(OpticalTransceiverReading)
        .filter(OpticalTransceiverReading.device_id == device_id)
        .order_by(OpticalTransceiverReading.interface_name)
        .all()
    )
