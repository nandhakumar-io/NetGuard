"""Vendor PSIRT & CVE Security Advisory Matching.

Pairs Device.vendor, Device.platform, and Device.os_version against a curated,
offline-capable advisory catalog so network teams immediately see which fleet
devices are exposed to critical OS CVEs (e.g. Cisco IOS-XE WebUI RCE, Junos
J-Web RCE, PAN-OS GlobalProtect, FortiOS SSL-VPN) and what version or ACL
mitigation resolves each finding.
"""
from __future__ import annotations

import dataclasses
import re
from typing import Iterable

from app.models.device import Device


@dataclasses.dataclass(frozen=True)
class SecurityAdvisory:
    cve_id: str
    vendor: str
    platform_keywords: tuple[str, ...]
    affected_prefixes: tuple[str, ...]
    fixed_version: str
    severity: str  # critical | high | medium
    cvss: float
    title: str
    mitigation: str


ADVISORY_CATALOG: tuple[SecurityAdvisory, ...] = (
    SecurityAdvisory(
        cve_id="CVE-2023-20198",
        vendor="cisco",
        platform_keywords=("iosxe", "ios-xe", "catalyst", "c9", "isr", "asr", "xe"),
        affected_prefixes=("16.", "17.1", "17.2", "17.3", "17.4", "17.5", "17.6", "17.7", "17.8", "17.9.1", "17.9.2", "17.9.3"),
        fixed_version="17.9.4a",
        severity="critical",
        cvss=10.0,
        title="Cisco IOS XE Web UI Privilege Escalation & Arbitrary Command Execution",
        mitigation="Disable 'ip http server' and 'ip http secure-server' or restrict via vty/http ACL; upgrade to 17.9.4a+.",
    ),
    SecurityAdvisory(
        cve_id="CVE-2023-20273",
        vendor="cisco",
        platform_keywords=("iosxe", "ios-xe", "catalyst", "c9", "isr", "asr", "xe"),
        affected_prefixes=("16.", "17.3", "17.6", "17.9.1", "17.9.2", "17.9.3"),
        fixed_version="17.9.4a",
        severity="high",
        cvss=7.2,
        title="Cisco IOS XE Web UI Command Injection Vulnerability",
        mitigation="Disable HTTP/HTTPS management UI on untrusted interfaces and upgrade to 17.9.4a+.",
    ),
    SecurityAdvisory(
        cve_id="CVE-2024-20353",
        vendor="cisco",
        platform_keywords=("asa", "ftd"),
        affected_prefixes=("9.12", "9.14", "9.16", "9.18", "9.19", "9.20"),
        fixed_version="9.20.2.10",
        severity="high",
        cvss=8.6,
        title="Cisco ASA and FTD Web Services Denial of Service",
        mitigation="Restrict management/AnyConnect web services exposure and upgrade to fixed release.",
    ),
    SecurityAdvisory(
        cve_id="CVE-2023-36844",
        vendor="juniper",
        platform_keywords=("junos", "srx", "ex", "qfx", "mx"),
        affected_prefixes=("20.4", "21.2", "21.4", "22.1", "22.2", "22.3", "22.4", "23.2"),
        fixed_version="23.2R1-S1",
        severity="critical",
        cvss=9.8,
        title="Juniper Junos OS J-Web Pre-Auth Remote Code Execution Chain",
        mitigation="Disable 'system services web-management' or limit to out-of-band management VRF; upgrade to patched Junos.",
    ),
    SecurityAdvisory(
        cve_id="CVE-2024-21619",
        vendor="juniper",
        platform_keywords=("junos", "evo", "ex", "mx", "qfx", "srx"),
        affected_prefixes=("21.2", "21.4", "22.1", "22.2", "22.3", "22.4", "23.2", "23.4"),
        fixed_version="23.4R2",
        severity="high",
        cvss=7.5,
        title="Juniper Junos OS J-Web / rpd Malformed Packet Handling Vulnerability",
        mitigation="Apply control-plane filter (lo0) and upgrade to 23.4R2+.",
    ),
    SecurityAdvisory(
        cve_id="CVE-2023-24557",
        vendor="arista",
        platform_keywords=("eos", "7050", "7280", "7500"),
        affected_prefixes=("4.27", "4.28", "4.29", "4.30"),
        fixed_version="4.30.3M",
        severity="high",
        cvss=7.5,
        title="Arista EOS BGP EVPN Route Processing Denial of Service",
        mitigation="Enable BGP maximum-prefix limits per peer and upgrade to EOS 4.30.3M+.",
    ),
    SecurityAdvisory(
        cve_id="CVE-2024-21762",
        vendor="fortinet",
        platform_keywords=("fortios", "fortigate"),
        affected_prefixes=("6.0", "6.2", "6.4", "7.0", "7.2", "7.4.0", "7.4.1", "7.4.2"),
        fixed_version="7.4.3",
        severity="critical",
        cvss=9.8,
        title="Fortinet FortiOS SSL-VPN Out-of-Bounds Write RCE",
        mitigation="Disable SSL-VPN portal if unused or upgrade immediately to FortiOS 7.4.3+ / 7.2.7+.",
    ),
    SecurityAdvisory(
        cve_id="CVE-2024-3400",
        vendor="paloalto",
        platform_keywords=("panos", "pan-os", "pa-"),
        affected_prefixes=("10.2", "11.0", "11.1"),
        fixed_version="11.1.2-h3",
        severity="critical",
        cvss=10.0,
        title="Palo Alto PAN-OS GlobalProtect Arbitrary File Creation & Command Injection",
        mitigation="Apply Threat ID 95187 / disable device telemetry if unpatched; upgrade to 11.1.2-h3+.",
    ),
)


def _norm(val: str | None) -> str:
    return re.sub(r"[\s_-]+", "", (val or "")).lower()


def _version_tuple(val: str | None) -> tuple[int, ...]:
    return tuple(int(n) for n in re.findall(r"\d+", val or ""))


def _matches_advisory(device: Device, adv: SecurityAdvisory) -> bool:
    vendor = (device.vendor.value if hasattr(device.vendor, "value") else str(device.vendor or "")).lower()
    if vendor != adv.vendor:
        return False
    os_ver = (device.os_version or "").strip()
    if not os_ver:
        return False

    plat_blob = _norm(f"{device.platform or ''} {device.model or ''} {os_ver}")
    if adv.platform_keywords and not any(k in plat_blob for k in adv.platform_keywords):
        # Allow Cisco IOS-XE match when version starts with 16./17.
        if not (vendor == "cisco" and (os_ver.startswith("16.") or os_ver.startswith("17."))):
            return False

    ver_norm = os_ver.lower()
    if not any(ver_norm.startswith(pfx.lower()) for pfx in adv.affected_prefixes):
        return False

    cur_t = _version_tuple(os_ver)
    fix_t = _version_tuple(adv.fixed_version)
    if cur_t and fix_t and cur_t >= fix_t:
        return False
    return True


def evaluate_device_advisories(device: Device) -> list[dict]:
    matches = []
    for adv in ADVISORY_CATALOG:
        if _matches_advisory(device, adv):
            matches.append({
                "cve_id": adv.cve_id,
                "severity": adv.severity,
                "cvss": adv.cvss,
                "title": adv.title,
                "current_version": device.os_version,
                "fixed_version": adv.fixed_version,
                "mitigation": adv.mitigation,
            })
    matches.sort(key=lambda m: (-m["cvss"], m["cve_id"]))
    return matches


def evaluate_fleet_advisories(devices: Iterable[Device]) -> dict:
    device_reports = []
    total_critical = 0
    total_high = 0
    for d in devices:
        hits = evaluate_device_advisories(d)
        if not hits:
            continue
        crit = sum(1 for h in hits if h["severity"] == "critical")
        high = sum(1 for h in hits if h["severity"] == "high")
        total_critical += crit
        total_high += high
        device_reports.append({
            "device_id": str(d.id),
            "hostname": d.hostname,
            "vendor": d.vendor.value if hasattr(d.vendor, "value") else str(d.vendor),
            "platform": d.platform,
            "os_version": d.os_version,
            "advisories": hits,
        })
    return {
        "vulnerable_device_count": len(device_reports),
        "critical_count": total_critical,
        "high_count": total_high,
        "devices": device_reports,
    }
