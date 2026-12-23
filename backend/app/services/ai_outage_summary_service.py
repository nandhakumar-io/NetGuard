"""Automated, strictly read-only AI Outage Summary generator & notifier.

When a switch/device flips to OFFLINE, collects affected topology links,
downstream neighbors, down interfaces, recent critical alerts, and reachability
breakdown (Ping/SNMP/NETCONF/SSH), asks the local offline LLM (Qwen3.5-9B) for
a concise failure brief (with deterministic fallback), and sends it as an
alert/notification.

Configurable (enable/disable, sections, custom instructions, cooldown) via
`/ai/outage-summary/config` and persisted atomically to disk.
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from app.models.alert import Alert, AlertSource
from app.models.device import Device
from app.services import alert_service, notification_service, topology_service
from app.services.ai_tools import safety

logger = logging.getLogger("netguard.ai_outage_summary")

_CONFIG_PATH = "data/backups/.ai_outage_config.json"
_cooldown_lock = threading.Lock()
_last_sent: dict[str, float] = {}


def default_config() -> dict[str, Any]:
    return {
        "enabled": True,
        "include_affected_links": True,
        "include_downstream_devices": True,
        "include_protocol_status": True,
        "include_suggested_checks": True,
        "notify_channel": True,
        "attach_to_alert": True,
        "cooldown_minutes": 15,
        "custom_prompt": "",
    }


def get_config() -> dict[str, Any]:
    cfg = default_config()
    path = Path(_CONFIG_PATH)
    if path.exists():
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                for k in cfg:
                    if k in saved and saved[k] is not None:
                        cfg[k] = saved[k]
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to read %s: %s", _CONFIG_PATH, exc)
    cfg["cooldown_minutes"] = max(1, min(int(cfg.get("cooldown_minutes") or 15), 1440))
    cfg["custom_prompt"] = str(cfg.get("custom_prompt") or "")[:1000]
    return cfg


def save_config(updates: dict[str, Any]) -> dict[str, Any]:
    cfg = get_config()
    bool_keys = (
        "enabled",
        "include_affected_links",
        "include_downstream_devices",
        "include_protocol_status",
        "include_suggested_checks",
        "notify_channel",
        "attach_to_alert",
    )
    for k in bool_keys:
        if k in updates and updates[k] is not None:
            cfg[k] = bool(updates[k])
    if "cooldown_minutes" in updates and updates["cooldown_minutes"] is not None:
        cfg["cooldown_minutes"] = max(1, min(int(updates["cooldown_minutes"]), 1440))
    if "custom_prompt" in updates and updates["custom_prompt"] is not None:
        cleaned, _ = safety.sanitize_untrusted_text(str(updates["custom_prompt"]))
        cfg["custom_prompt"] = cleaned[:1000]

    path = Path(_CONFIG_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".outage_", suffix=".tmp", dir=str(path.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(cfg, indent=2))
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    return cfg


def _gather_outage_context(
    db: Session,
    device: Device,
    cfg: dict[str, Any],
    reachability_summary: str,
) -> dict[str, Any]:
    ro_db = safety.ReadOnlySession(db)
    dev_id = str(device.id)
    context: dict[str, Any] = {
        "hostname": device.hostname,
        "ip_address": device.ip_address,
        "vendor": device.vendor.value if hasattr(device.vendor, "value") else str(device.vendor),
        "model": device.model,
        "os_version": device.os_version,
        "site": device.site,
        "device_role": device.device_role or device.device_type,
    }
    if cfg.get("include_protocol_status"):
        context["reachability"] = reachability_summary

    affected_links: list[str] = []
    neighbors: list[str] = []
    if cfg.get("include_affected_links") or cfg.get("include_downstream_devices"):
        try:
            graph = topology_service.build_topology(ro_db)  # type: ignore[arg-type]
            host_by_id = {str(n.id): n.hostname for n in graph.nodes}
            for e in graph.edges:
                src, dst = str(e.source), str(e.target)
                if src == dev_id or dst == dev_id:
                    other_id = dst if src == dev_id else src
                    other_name = host_by_id.get(other_id, other_id)
                    if other_name not in neighbors:
                        neighbors.append(other_name)
                    local_p = getattr(e, "local_port", None) or "?"
                    remote_p = getattr(e, "neighbor_port", None) or "?"
                    affected_links.append(f"{device.hostname}:{local_p} ↔ {other_name}:{remote_p} ({e.link_source})")
        except Exception as exc:  # noqa: BLE001
            logger.debug("Topology lookup skipped for outage summary: %s", exc)

    if cfg.get("include_affected_links"):
        context["affected_links"] = affected_links[:12]
    if cfg.get("include_downstream_devices"):
        context["neighbor_devices"] = neighbors[:15]

    try:
        recent_alerts = (
            ro_db.query(Alert)
            .filter(Alert.device_id == device.id, Alert.resolved.is_(False))
            .order_by(Alert.created_at.desc())
            .limit(6)
            .all()
        )
        context["active_alerts"] = [f"[{a.severity.value}] {a.category}" for a in recent_alerts]
    except Exception:  # noqa: BLE001
        context["active_alerts"] = []

    return safety.redact_payload(context)


def _deterministic_summary(ctx: dict[str, Any], cfg: dict[str, Any]) -> str:
    lines = [f"OUTAGE BRIEF: {ctx.get('hostname')} ({ctx.get('ip_address')}) is unreachable."]
    if cfg.get("include_protocol_status") and ctx.get("reachability"):
        lines.append(f"Reachability: {ctx['reachability']}")
    links = ctx.get("affected_links") or []
    if cfg.get("include_affected_links"):
        lines.append(
            f"Affected links ({len(links)}): " + (", ".join(links[:5]) if links else "none reported in topology")
        )
    nbrs = ctx.get("neighbor_devices") or []
    if cfg.get("include_downstream_devices") and nbrs:
        lines.append(f"Connected neighbors ({len(nbrs)}): " + ", ".join(nbrs[:6]))
    alerts = ctx.get("active_alerts") or []
    if alerts:
        lines.append("Active alerts: " + "; ".join(alerts[:4]))
    if cfg.get("include_suggested_checks"):
        lines.append(
            "Suggested read-only checks: verify upstream power/link LEDs, check adjacent neighbor interface status, and review recent syslogs/CRs."
        )
    return "\n".join(lines)


def generate_outage_summary(
    db: Session,
    device: Device,
    *,
    reachability_summary: str = "",
    config_override: dict[str, Any] | None = None,
) -> dict[str, Any]:
    from app.services import ai_orchestrator

    cfg = config_override if config_override is not None else get_config()
    ctx = _gather_outage_context(db, device, cfg, reachability_summary)

    instructions = [
        "Write a concise, actionable NOC outage brief (max 6-8 lines, plain text/markdown).",
        "Summarize the failure, impacted links, and connected/downstream devices from <tool_evidence> only.",
    ]
    if cfg.get("include_suggested_checks"):
        instructions.append("End with 2-3 brief read-only troubleshooting checks.")
    if cfg.get("custom_prompt"):
        instructions.append(f"Operator preference: {cfg['custom_prompt']}")

    question = " ".join(instructions)
    evidence_text = json.dumps(ctx, indent=2, default=str)
    target = ai_orchestrator._resolve_llm_target()
    llm_answer = ai_orchestrator._call_llm(question, evidence_text, [], target)

    if llm_answer:
        summary_text, warnings = safety.validate_llm_output(llm_answer)
        llm_used = True
    else:
        summary_text = _deterministic_summary(ctx, cfg)
        warnings = []
        llm_used = False

    return {
        "device_id": str(device.id),
        "hostname": device.hostname,
        "summary": summary_text,
        "llm_used": llm_used,
        "model": target["model"] if llm_used else None,
        "affected_links_count": len(ctx.get("affected_links") or []),
        "neighbor_count": len(ctx.get("neighbor_devices") or []),
        "warnings": warnings,
    }


def trigger_for_device_down(
    db: Session,
    device: Device,
    *,
    reachability_summary: str = "",
) -> dict[str, Any] | None:
    """Called when a device transitions to OFFLINE. Respects enabled flag,
    active maintenance windows (device / site / fleet), and cooldown."""
    cfg = get_config()
    if not cfg.get("enabled"):
        return None

    # Auto-mute AI Outage Summaries during planned maintenance windows
    try:
        from app.services import maintenance_window_service

        active_window = maintenance_window_service.find_active_window(db, device.id)
        if active_window is not None:
            logger.info(
                "Skipping AI outage summary for %s: covered by active maintenance window '%s'",
                device.hostname,
                active_window.name,
            )
            return None
    except Exception as exc:  # noqa: BLE001
        logger.debug("Maintenance window check failed for %s: %s", device.hostname, exc)

    key = str(device.id)
    now = time.monotonic()
    cooldown_sec = int(cfg.get("cooldown_minutes") or 15) * 60
    with _cooldown_lock:
        last = _last_sent.get(key)
        if last is not None and now - last < cooldown_sec:
            return None
        _last_sent[key] = now

    result = generate_outage_summary(db, device, reachability_summary=reachability_summary, config_override=cfg)
    summary_text = result["summary"]

    if cfg.get("attach_to_alert"):
        try:
            alert_service.raise_alert(
                db,
                device_id=device.id,
                severity="critical",
                source=AlertSource.HEALTH_POLL,
                category="Device Outage AI Summary",
                message=summary_text[:1500],
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to attach AI outage summary alert: %s", exc)

    if cfg.get("notify_channel"):
        try:
            notification_service.notify(
                event="Device Outage AI Summary",
                message=summary_text[:1500],
                severity="critical",
                device_hostname=device.hostname,
                tenant_id=device.tenant_id,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to dispatch AI outage summary notification: %s", exc)

    return result
