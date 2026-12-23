"""Rule-based configuration compliance checks (read-only).

Evaluates each device's latest backed-up running configuration (from
``ConfigSnapshot``) against security hygiene rules for Juniper Junos,
Cisco IOS/IOS-XE/NX-OS, and Arista EOS. Produces a 0-100 compliance score
per device plus fleet-wide pass/fail statistics.
"""
from __future__ import annotations

import re
from typing import Any, Callable

from sqlalchemy.orm import Session

from app.models.device import Device
from app.models.snapshot import ConfigSnapshot
from app.services import snapshot_service


def _check_telnet_disabled(cfg: str, vendor: str) -> tuple[bool, str]:
    low = cfg.lower()
    if "juniper" in vendor:
        # Match active `set system services telnet` or `telnet;` block
        if re.search(r"^\s*set\s+system\s+services\s+telnet\b", low, re.M) or re.search(r"services\s*\{[^}]*\btelnet\b", low, re.S):
            if not re.search(r"deactivate\s+system\s+services\s+telnet", low):
                return False, "Telnet service is enabled (use SSH instead)."
        return True, "Telnet is not enabled."
    if re.search(r"transport\s+input\s+[^\n]*\btelnet\b", low):
        return False, "VTY line permits unencrypted Telnet (`transport input telnet`)."
    if re.search(r"transport\s+input\s+all\b", low):
        return False, "VTY line uses `transport input all` (allows Telnet)."
    return True, "Telnet is disabled on VTY lines."


def _check_http_mgmt_disabled(cfg: str, vendor: str) -> tuple[bool, str]:
    low = cfg.lower()
    if "juniper" in vendor:
        if re.search(r"^\s*set\s+system\s+services\s+web-management\s+http\b", low, re.M):
            if not re.search(r"deactivate\s+system\s+services\s+web-management\s+http", low):
                return False, "Unencrypted J-Web HTTP management is enabled."
        return True, "HTTP management is not enabled."
    if re.search(r"^\s*ip\s+http\s+server\s*$", low, re.M) and not re.search(r"^\s*no\s+ip\s+http\s+server\s*$", low, re.M):
        return False, "Unencrypted HTTP server is enabled (`ip http server`)."
    return True, "Unencrypted HTTP management is disabled."


def _check_no_weak_snmp(cfg: str, vendor: str) -> tuple[bool, str]:
    low = cfg.lower()
    weak_names = ("public", "private", "cisco", "admin", "read", "write", "default")
    for name in weak_names:
        if re.search(rf"snmp-server\s+community\s+[\"']?{name}[\"']?(\s|$)", low):
            return False, f"Weak/default SNMP community `{name}` found."
        if re.search(rf"set\s+snmp\s+community\s+[\"']?{name}[\"']?(\s|$)", low):
            return False, f"Weak/default Junos SNMP community `{name}` found."
    return True, "No common weak/default SNMP community strings detected."


def _check_ntp_configured(cfg: str, vendor: str) -> tuple[bool, str]:
    low = cfg.lower()
    if re.search(r"^\s*(ntp\s+server|set\s+system\s+ntp\s+server)\b", low, re.M) or re.search(r"\bntp\s*\{[^}]*\bserver\b", low, re.S):
        return True, "NTP server is configured."
    return False, "No NTP server configured (timestamps and logs may drift)."


def _check_syslog_configured(cfg: str, vendor: str) -> tuple[bool, str]:
    low = cfg.lower()
    if re.search(r"^\s*(logging\s+(host\s+)?\d+\.\d+\.\d+\.\d+|logging\s+host|set\s+system\s+syslog\s+host)\b", low, re.M) or re.search(r"\bsyslog\s*\{[^}]*\bhost\b", low, re.S):
        return True, "Remote syslog host is configured."
    return False, "No remote syslog server configured."


def _check_ssh_enabled(cfg: str, vendor: str) -> tuple[bool, str]:
    low = cfg.lower()
    if "juniper" in vendor:
        if re.search(r"set\s+system\s+services\s+ssh\b", low) or re.search(r"services\s*\{[^}]*\bssh\b", low, re.S):
            return True, "SSH management service is configured."
        return False, "SSH service not explicitly configured."
    if re.search(r"ip\s+ssh\s+version\s+2", low):
        return True, "SSH version 2 is enabled."
    if re.search(r"transport\s+input\s+[^\n]*\bssh\b", low):
        return False, "SSH is allowed, but `ip ssh version 2` was not detected."
    return False, "SSH v2 management not explicitly configured."


def _check_no_open_admin_vlan(cfg: str, vendor: str) -> tuple[bool, str]:
    low = cfg.lower()
    # Flag overly permissive ACLs / firewall filters on mgmt or default VLAN 1 SVI with IP
    if re.search(r"interface\s+vlan\s*1\b[^\n]*\n(?:[^\n]*\n){0,4}\s*ip\s+address\s+\d", low):
        return False, "Management IP appears assigned to default VLAN 1."
    if re.search(r"permit\s+ip\s+any\s+any", low) and ("vty" in low or "mgmt" in low or "admin" in low):
        return False, "Overly permissive `permit any any` rule detected near management/admin config."
    return True, "No obvious default VLAN 1 or open `any any` management exposure found."


def _check_banner_present(cfg: str, vendor: str) -> tuple[bool, str]:
    low = cfg.lower()
    if re.search(r"(banner\s+(motd|login)|set\s+system\s+login\s+message|login\s*\{[^}]*message)", low, re.S):
        return True, "Login warning banner is configured."
    return False, "No login warning banner configured."


_RULES: list[tuple[str, str, str, int, Callable[[str, str], tuple[bool, str]]]] = [
    ("telnet_disabled", "Telnet Disabled", "critical", 20, _check_telnet_disabled),
    ("no_weak_snmp", "No Weak SNMP Community", "critical", 20, _check_no_weak_snmp),
    ("http_mgmt_disabled", "HTTP Management Disabled", "high", 15, _check_http_mgmt_disabled),
    ("ssh_enabled", "SSH v2 Configured", "high", 15, _check_ssh_enabled),
    ("no_open_admin_vlan", "Restricted Admin VLAN / ACL", "high", 10, _check_no_open_admin_vlan),
    ("ntp_configured", "NTP Configured", "medium", 8, _check_ntp_configured),
    ("syslog_configured", "Remote Syslog Configured", "medium", 8, _check_syslog_configured),
    ("banner_present", "Login Banner Present", "low", 4, _check_banner_present),
]


def evaluate_config_text(config_text: str, vendor: str) -> dict[str, Any]:
    vendor_norm = (vendor or "").lower()
    findings: list[dict[str, Any]] = []
    earned = 0
    total_weight = sum(r[3] for r in _RULES)
    passed_count = 0

    for rule_id, title, severity, weight, fn in _RULES:
        ok, message = fn(config_text, vendor_norm)
        if ok:
            earned += weight
            passed_count += 1
        findings.append(
            {
                "rule_id": rule_id,
                "title": title,
                "severity": severity,
                "weight": weight,
                "passed": ok,
                "message": message,
            }
        )

    score = round((earned / total_weight) * 100) if total_weight else 100
    return {
        "score": score,
        "passed": passed_count,
        "failed": len(_RULES) - passed_count,
        "total_rules": len(_RULES),
        "findings": findings,
    }


def evaluate_device_compliance(db: Session, device: Device) -> dict[str, Any]:
    latest = (
        db.query(ConfigSnapshot)
        .filter(ConfigSnapshot.device_id == device.id)
        .order_by(ConfigSnapshot.seq.desc())
        .first()
    )
    vendor_str = device.vendor.value if hasattr(device.vendor, "value") else str(device.vendor or "")
    if latest is None:
        return {
            "device_id": str(device.id),
            "hostname": device.hostname,
            "ip_address": device.ip_address,
            "vendor": vendor_str,
            "has_backup": False,
            "score": None,
            "passed": 0,
            "failed": 0,
            "total_rules": len(_RULES),
            "snapshot_at": None,
            "findings": [],
        }

    try:
        plain = snapshot_service.decrypt_config(latest.running_config_encrypted)
    except Exception:
        return {
            "device_id": str(device.id),
            "hostname": device.hostname,
            "ip_address": device.ip_address,
            "vendor": vendor_str,
            "has_backup": False,
            "score": None,
            "passed": 0,
            "failed": 0,
            "total_rules": len(_RULES),
            "snapshot_at": latest.created_at.isoformat() if latest.created_at else None,
            "findings": [],
        }

    ev = evaluate_config_text(plain or "", vendor_str)
    return {
        "device_id": str(device.id),
        "hostname": device.hostname,
        "ip_address": device.ip_address,
        "vendor": vendor_str,
        "has_backup": True,
        "snapshot_at": latest.created_at.isoformat() if latest.created_at else None,
        **ev,
    }


def get_fleet_compliance_summary(db: Session, *, tenant_id=None) -> dict[str, Any]:
    q = db.query(Device)
    if tenant_id is not None:
        q = q.filter(Device.tenant_id == tenant_id)
    devices = q.order_by(Device.hostname.asc()).all()

    evaluated: list[dict[str, Any]] = []
    failing_by_rule: dict[str, dict[str, Any]] = {}
    for d in devices:
        res = evaluate_device_compliance(db, d)
        evaluated.append(res)
        for f in res.get("findings") or []:
            if not f["passed"]:
                rid = f["rule_id"]
                if rid not in failing_by_rule:
                    failing_by_rule[rid] = {
                        "rule_id": rid,
                        "title": f["title"],
                        "severity": f["severity"],
                        "failing_devices": 0,
                    }
                failing_by_rule[rid]["failing_devices"] += 1

    scored = [e for e in evaluated if e["score"] is not None]
    avg_score = round(sum(e["score"] for e in scored) / len(scored)) if scored else None
    lowest = sorted(scored, key=lambda e: e["score"])[:20]

    top_failures = sorted(
        failing_by_rule.values(),
        key=lambda r: ({"critical": 4, "high": 3, "medium": 2, "low": 1}.get(r["severity"], 0), r["failing_devices"]),
        reverse=True,
    )

    return {
        "total_devices": len(devices),
        "evaluated_devices": len(scored),
        "without_backup": len(devices) - len(scored),
        "fleet_score": avg_score,
        "passing_devices": sum(1 for e in scored if e["score"] >= 80),
        "failing_devices": sum(1 for e in scored if e["score"] < 80),
        "top_failing_rules": top_failures,
        "devices": lowest,
    }
