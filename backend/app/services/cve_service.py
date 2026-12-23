"""Offline / air-gapped CVE & EoL exposure checker.

Matches polled Device.vendor / Device.model / Device.os_version against:
  1. Bundled offline CVE JSON: ``app/data/offline_cve_db.json``
  2. Optional operator-supplied override/extension JSON at
     ``/app/data/backups/custom_cve_db.json`` (so air-gapped teams can drop in
     updated CVE bulletins without rebuilding containers).
  3. Existing ``app.services.eol_service`` for EoL/EoS hardware & OS dates.

Zero external network calls — works 100% offline.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from app.models.device import Device
from app.services import eol_service

_BUNDLED_DB = Path(__file__).resolve().parent.parent / "data" / "offline_cve_db.json"
_CUSTOM_DB_DEFAULT = Path("/app/data/backups/custom_cve_db.json")

_SEV_RANK = {"critical": 4, "high": 3, "medium": 2, "low": 1}


def _norm(val: str | None) -> str:
    return re.sub(r"\s+", "", (val or "")).lower()


def load_cve_database() -> tuple[list[dict[str, Any]], str]:
    entries: list[dict[str, Any]] = []
    source = "bundled"
    if _BUNDLED_DB.exists():
        try:
            raw = json.loads(_BUNDLED_DB.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                entries.extend(e for e in raw if isinstance(e, dict) and e.get("cve_id"))
        except Exception:
            pass

    custom_path = Path(os.environ.get("CUSTOM_CVE_DB_PATH", str(_CUSTOM_DB_DEFAULT)))
    if custom_path.exists():
        try:
            raw_custom = json.loads(custom_path.read_text(encoding="utf-8"))
            if isinstance(raw_custom, list):
                entries.extend(e for e in raw_custom if isinstance(e, dict) and e.get("cve_id"))
                source = "bundled+custom"
        except Exception:
            pass
    return entries, source


def _matches_vendor(device_vendor: str, entry_vendor: str) -> bool:
    dv = _norm(device_vendor)
    ev = _norm(entry_vendor)
    if not dv or not ev:
        return False
    return ev in dv or dv in ev


def _matches_version(os_version: str | None, prefixes: list[str]) -> bool:
    ov = _norm(os_version)
    if not ov or not prefixes:
        return False
    # Strip common leading text like "junos" or "version"
    ov_clean = re.sub(r"^(junos|ios-xe|ios|nx-os|eos|version|ver)[:_-]*", "", ov)
    for pref in prefixes:
        pn = _norm(str(pref))
        if not pn:
            continue
        if ov.startswith(pn) or ov_clean.startswith(pn) or pn in ov_clean:
            return True
    return False


def check_device_exposure(device: Device, cve_db: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    entries = cve_db if cve_db is not None else load_cve_database()[0]
    vendor_str = device.vendor.value if hasattr(device.vendor, "value") else str(device.vendor or "")
    eol = eol_service.check_device_eol(
        vendor=vendor_str,
        model=device.model,
        os_version=device.os_version,
    )

    matched_cves: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for entry in entries:
        cid = str(entry.get("cve_id"))
        if cid in seen_ids:
            continue
        if not _matches_vendor(vendor_str, str(entry.get("vendor") or "")):
            continue
        prefixes = entry.get("affected_prefixes") or []
        if _matches_version(device.os_version, prefixes):
            seen_ids.add(cid)
            matched_cves.append(
                {
                    "cve_id": cid,
                    "severity": str(entry.get("severity") or "medium").lower(),
                    "cvss": entry.get("cvss"),
                    "platform": entry.get("platform"),
                    "summary": entry.get("summary") or "",
                    "fixed_in": entry.get("fixed_in"),
                }
            )

    matched_cves.sort(key=lambda c: (_SEV_RANK.get(c["severity"], 0), float(c.get("cvss") or 0)), reverse=True)
    critical_count = sum(1 for c in matched_cves if c["severity"] == "critical")
    high_count = sum(1 for c in matched_cves if c["severity"] == "high")

    return {
        "device_id": str(device.id),
        "hostname": device.hostname,
        "ip_address": device.ip_address,
        "vendor": vendor_str,
        "model": device.model,
        "os_version": device.os_version,
        "is_eol": eol.is_eol,
        "is_eos": eol.is_eos,
        "eol_platform": eol.platform_label,
        "eos_date": eol.eos_date.isoformat() if eol.eos_date else None,
        "eol_date": eol.eol_date.isoformat() if eol.eol_date else None,
        "recommended_target_version": eol.recommended_target_version,
        "needs_upgrade": eol.needs_upgrade,
        "cve_count": len(matched_cves),
        "critical_cve_count": critical_count,
        "high_cve_count": high_count,
        "cves": matched_cves,
        "at_risk": bool(matched_cves or eol.is_eol or eol.is_eos),
    }


def get_fleet_exposure_summary(db: Session, *, tenant_id=None) -> dict[str, Any]:
    cve_db, source = load_cve_database()
    q = db.query(Device)
    if tenant_id is not None:
        q = q.filter(Device.tenant_id == tenant_id)
    devices = q.order_by(Device.hostname.asc()).all()

    results = [check_device_exposure(d, cve_db) for d in devices]
    affected = [r for r in results if r["at_risk"]]
    affected.sort(
        key=lambda r: (
            r["critical_cve_count"],
            r["high_cve_count"],
            1 if r["is_eol"] else 0,
            1 if r["is_eos"] else 0,
            r["cve_count"],
        ),
        reverse=True,
    )

    return {
        "mode": "offline",
        "database_source": source,
        "database_entries": len(cve_db),
        "total_devices": len(devices),
        "affected_device_count": len(affected),
        "devices_with_cves": sum(1 for r in results if r["cve_count"] > 0),
        "critical_cve_matches": sum(r["critical_cve_count"] for r in results),
        "high_cve_matches": sum(r["high_cve_count"] for r in results),
        "eol_device_count": sum(1 for r in results if r["is_eol"]),
        "eos_device_count": sum(1 for r in results if r["is_eos"]),
        "affected_devices": affected[:50],
    }
