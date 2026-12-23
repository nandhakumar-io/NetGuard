"""Read-only Infrastructure RAG Chat service.

Retrieves tenant-scoped evidence across NetGuard's live database (devices,
interfaces, LLDP/CDP topology neighbors, alerts, incidents, config snapshots,
config drift, syslogs, change requests, IPAM subnets, wireless APs, and audit
logs), redacts all secrets before leaving the trust boundary, and optionally
synthesizes an answer via Anthropic, Ollama, OpenAI-compatible, or Bedrock.

If no LLM provider key/server is configured (or if the LLM call fails),
gracefully falls back to a structured, grounded summary from the retrieved
evidence so the chat works immediately out of the box.
"""
from __future__ import annotations

import logging
import re
import uuid
from dataclasses import dataclass
from typing import Any

import httpx
from sqlalchemy import desc
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.alert import Alert
from app.models.audit_log import AuditLog
from app.models.change_request import ChangeRequest
from app.models.config_drift import ConfigDrift
from app.models.device import Device, DeviceStatus
from app.models.discovered_neighbor import DiscoveredNeighbor
from app.models.incident import Incident
from app.models.interface_status import InterfaceOperStatus, InterfaceStatus
from app.models.snapshot import ConfigSnapshot
from app.models.subnet import Subnet
from app.models.syslog_message import SyslogMessage
from app.models.wireless import WirelessAP
from app.services.snapshot_service import decrypt_config

logger = logging.getLogger("netguard.rag_chat")

_STOPWORDS = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "by", "can", "do", "does",
    "for", "from", "how", "i", "in", "is", "it", "me", "my", "of", "on", "or",
    "our", "show", "tell", "that", "the", "this", "to", "what", "when",
    "where", "which", "who", "why", "with", "about", "any", "all", "have",
})

_SECRET_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"(?im)(encrypted-password\s+)(\"[^\"]*\"|\S+)"), r"\1[REDACTED]"),
    (re.compile(r"(?im)(pre-shared-key\s+(?:ascii-text|hexadecimal)?\s*)(\"[^\"]*\"|\S+)"), r"\1[REDACTED]"),
    (re.compile(r"(?im)(snmp-server\s+community\s+)(\S+)"), r"\1[REDACTED]"),
    (re.compile(r"(?im)(community\s+)(\"[^\"]*\"|\S+)(\s+authorization)"), r"\1[REDACTED]\3"),
    (re.compile(r"(?im)(authentication-key\s+|privacy-key\s+|secret\s+(?:0|5|7|8|9)?\s*)(\"[^\"]*\"|\S+)"), r"\1[REDACTED]"),
    (re.compile(r"(?im)(password\s+(?:0|5|7)?\s*)(\"[^\"]*\"|\S+)"), r"\1[REDACTED]"),
    (re.compile(r"(?im)(bearer\s+|api[_-]?key\s*[:=]\s*|token\s*[:=]\s*)([A-Za-z0-9._\-/+]{8,})"), r"\1[REDACTED]"),
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"), "[REDACTED PRIVATE KEY]"),
]


def redact_secrets(text: str) -> str:
    if not text:
        return ""
    cleaned = text
    for pat, repl in _SECRET_PATTERNS:
        cleaned = pat.sub(repl, cleaned)
    return cleaned


def _tokenize(text: str) -> list[str]:
    raw = re.findall(r"[A-Za-z0-9._:/-]{2,}", (text or "").lower())
    seen: set[str] = set()
    tokens: list[str] = []
    for tok in raw:
        if tok in _STOPWORDS or tok in seen:
            continue
        seen.add(tok)
        tokens.append(tok)
    return tokens[:24]


def _score_text(text: str, tokens: list[str], boost: float = 0.0) -> float:
    if not text:
        return 0.0
    low = text.lower()
    score = boost
    for tok in tokens:
        if tok in low:
            score += 3.0 if len(tok) >= 5 else 1.5
    return score


@dataclass
class RagSource:
    source_type: str
    title: str
    summary: str
    url: str | None = None
    score: float = 0.0
    metadata: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_type": self.source_type,
            "title": self.title,
            "summary": self.summary,
            "url": self.url,
            "score": round(self.score, 2),
            "metadata": self.metadata or {},
        }


_LOCAL_LLM_CONFIG_PATH = "data/backups/.local_llm_config.json"


def _default_local_llm_config() -> dict[str, Any]:
    return {
        "provider": "ollama" if (settings.RAG_LLM_PROVIDER or "").strip().lower() == "ollama" else "none",
        "base_url": settings.OLLAMA_BASE_URL or "http://host.docker.internal:11434",
        "model": settings.OLLAMA_MODEL or "",
        "num_ctx": int(settings.OLLAMA_NUM_CTX or 8192),
        "timeout_seconds": float(settings.OLLAMA_TIMEOUT_SECONDS or 60.0),
    }


def get_local_llm_config() -> dict[str, Any]:
    import json
    from pathlib import Path

    cfg = _default_local_llm_config()
    path = Path(_LOCAL_LLM_CONFIG_PATH)
    if path.exists():
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                cfg["provider"] = str(saved.get("provider") or cfg["provider"]).strip().lower()
                cfg["base_url"] = str(saved.get("base_url") or cfg["base_url"]).strip()
                cfg["model"] = str(saved.get("model") if saved.get("model") is not None else cfg["model"]).strip()
                cfg["num_ctx"] = int(saved.get("num_ctx") or cfg["num_ctx"])
                cfg["timeout_seconds"] = float(saved.get("timeout_seconds") or cfg["timeout_seconds"])
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to read %s: %s", _LOCAL_LLM_CONFIG_PATH, exc)
    return cfg


def _validate_llm_base_url(base_url: str) -> str:
    import ipaddress
    from urllib.parse import urlparse

    url_base = (base_url or "").strip().rstrip("/")
    if not url_base:
        raise ValueError("Base URL is required.")
    parsed = urlparse(url_base)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("Base URL must be a valid http:// or https:// URL.")
    host = parsed.hostname.lower()
    if host in ("metadata.google.internal", "metadata"):
        raise ValueError("Metadata endpoint URLs are not allowed.")
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_link_local or ip.is_multicast or ip.is_unspecified:
            raise ValueError("Link-local, multicast, or unspecified IP addresses are not allowed.")
    except ValueError as exc:
        if "not allowed" in str(exc):
            raise
    return url_base


def save_local_llm_config(
    *,
    provider: str,
    base_url: str,
    model: str,
    num_ctx: int = 8192,
    timeout_seconds: float = 60.0,
) -> dict[str, Any]:
    import json
    import os
    import tempfile
    from pathlib import Path

    clean_provider = (provider or "none").strip().lower()
    if clean_provider not in ("ollama", "local_openai", "none"):
        raise ValueError("provider must be 'ollama', 'local_openai', or 'none'")

    clean_url = (base_url or "").strip().rstrip("/")
    if clean_provider != "none":
        clean_url = _validate_llm_base_url(clean_url)

    cfg = {
        "provider": clean_provider,
        "base_url": clean_url,
        "model": (model or "").strip(),
        "num_ctx": max(1024, min(int(num_ctx or 8192), 131072)),
        "timeout_seconds": max(5.0, min(float(timeout_seconds or 60.0), 300.0)),
    }
    path = Path(_LOCAL_LLM_CONFIG_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".llm_", suffix=".tmp", dir=str(path.parent))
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


def test_local_llm_connection(*, provider: str, base_url: str) -> dict[str, Any]:
    """Ping a local LLM server (Ollama or OpenAI-compatible like LM Studio/vLLM)
    with no API key required, and return the list of available models."""
    import time

    clean_provider = (provider or "ollama").strip().lower()
    try:
        url_base = _validate_llm_base_url(base_url)
    except ValueError as exc:
        return {"ok": False, "models": [], "error": str(exc), "latency_ms": None}

    t0 = time.monotonic()
    try:
        if clean_provider == "ollama":
            resp = httpx.get(f"{url_base}/api/tags", timeout=8.0)
            resp.raise_for_status()
            data = resp.json()
            models = [m.get("name") for m in (data.get("models") or []) if m.get("name")]
        else:
            # OpenAI-compatible local server (LM Studio, vLLM, llama.cpp, LocalAI)
            endpoint = f"{url_base}/models" if url_base.endswith("/v1") else f"{url_base}/v1/models"
            headers = {"Authorization": f"Bearer {settings.OPENAI_API_KEY}"} if settings.OPENAI_API_KEY else {}
            resp = httpx.get(endpoint, headers=headers, timeout=8.0)
            resp.raise_for_status()
            data = resp.json()
            models = [m.get("id") for m in (data.get("data") or []) if m.get("id")]
        latency_ms = round((time.monotonic() - t0) * 1000)
        return {"ok": True, "models": models, "error": None, "latency_ms": latency_ms}
    except Exception as exc:  # noqa: BLE001
        latency_ms = round((time.monotonic() - t0) * 1000)
        return {"ok": False, "models": [], "error": str(exc), "latency_ms": latency_ms}


def _active_provider() -> tuple[str, str | None, bool]:
    cfg = get_local_llm_config()
    provider = cfg["provider"]
    if provider == "ollama":
        return "ollama", cfg["model"] or None, bool(cfg["base_url"] and cfg["model"])
    if provider == "local_openai":
        return "local_openai", cfg["model"] or None, bool(cfg["base_url"] and cfg["model"])
    return "none", None, False


def get_rag_status() -> dict[str, Any]:
    cfg = get_local_llm_config()
    provider, model, ready = _active_provider()
    note = None
    if not ready:
        note = (
            "Running in grounded Retrieval Mode (no external API keys required). "
            "Click 'Local LLM' above to attach Ollama, LM Studio, or vLLM for AI-assisted troubleshooting."
        )
    return {
        "enabled": bool(settings.RAG_CHAT_ENABLED),
        "llm_ready": ready,
        "provider": provider,
        "model": model,
        "base_url": cfg["base_url"],
        "note": note,
        "supported_sources": [
            "device",
            "topology_link",
            "interface_status",
            "alert",
            "incident",
            "config_drift",
            "config_snapshot",
            "syslog",
            "change_request",
            "subnet",
            "wireless_ap",
            "audit_log",
        ],
    }


def _extract_relevant_config_excerpt(config_text: str, tokens: list[str], max_chars: int = 900) -> str:
    redacted = redact_secrets(config_text)
    lines = redacted.splitlines()
    if not lines:
        return ""
    matched_indices: list[int] = []
    for idx, line in enumerate(lines):
        low = line.lower()
        if any(tok in low for tok in tokens):
            matched_indices.append(idx)

    selected: list[int] = []
    seen: set[int] = set()
    if matched_indices:
        for idx in matched_indices[:6]:
            for j in range(max(0, idx - 1), min(len(lines), idx + 3)):
                if j not in seen:
                    seen.add(j)
                    selected.append(j)
    else:
        selected = list(range(min(len(lines), 18)))

    excerpt = "\n".join(lines[i] for i in selected)
    if len(excerpt) > max_chars:
        excerpt = excerpt[: max_chars - 3] + "..."
    return excerpt


def retrieve_infra_context(
    db: Session,
    question: str,
    *,
    tenant_id: uuid.UUID | None = None,
    device_id: uuid.UUID | None = None,
    max_sources: int | None = None,
) -> tuple[dict[str, Any], list[RagSource]]:
    """Query live infrastructure tables with strict tenant scoping and secret redaction."""
    limit = max(1, min(int(max_sources or settings.RAG_MAX_SOURCES), 25))
    tokens = _tokenize(question)
    q_low = (question or "").lower()

    dev_q = db.query(Device)
    if tenant_id is not None:
        dev_q = dev_q.filter(Device.tenant_id == tenant_id)
    devices = dev_q.order_by(Device.hostname).all()
    dev_by_id = {d.id: d for d in devices}
    dev_ids = list(dev_by_id.keys())

    online_cnt = sum(1 for d in devices if d.status == DeviceStatus.ONLINE)
    offline_cnt = sum(1 for d in devices if d.status == DeviceStatus.OFFLINE)
    degraded_cnt = sum(1 for d in devices if d.status == DeviceStatus.DEGRADED)
    unstable_cnt = sum(1 for d in devices if d.flagged_unstable)

    def _scope_by_device(query, model_cls):
        if tenant_id is None:
            return query
        if not dev_ids:
            return query.filter(False)
        return query.filter(model_cls.device_id.in_(dev_ids))

    open_alerts = (
        _scope_by_device(
            db.query(Alert).filter(
                Alert.resolved.is_(False),
                Alert.ignored_by_rule_id.is_(None),
            ),
            Alert,
        )
        .order_by(desc(Alert.last_seen_at), desc(Alert.created_at))
        .limit(40)
        .all()
    )
    recent_alerts = (
        _scope_by_device(db.query(Alert), Alert)
        .order_by(desc(Alert.last_seen_at), desc(Alert.created_at))
        .limit(40)
        .all()
    )

    open_drifts = (
        _scope_by_device(db.query(ConfigDrift), ConfigDrift)
        .order_by(desc(ConfigDrift.detected_at))
        .limit(25)
        .all()
    )
    neighbors = (
        _scope_by_device(db.query(DiscoveredNeighbor), DiscoveredNeighbor)
        .order_by(desc(DiscoveredNeighbor.discovered_at))
        .limit(60)
        .all()
    )
    if_statuses = (
        _scope_by_device(db.query(InterfaceStatus), InterfaceStatus)
        .order_by(desc(InterfaceStatus.changed_at))
        .limit(50)
        .all()
    )
    syslogs = (
        _scope_by_device(db.query(SyslogMessage), SyslogMessage)
        .order_by(desc(SyslogMessage.received_at))
        .limit(50)
        .all()
    )
    change_reqs = (
        _scope_by_device(db.query(ChangeRequest), ChangeRequest)
        .order_by(desc(ChangeRequest.created_at))
        .limit(25)
        .all()
    )

    # Incidents have alert_ids / root_cause_alert_id; scope via open/recent alerts when tenant-scoped
    incidents_q = db.query(Incident).order_by(desc(Incident.detected_at)).limit(25)
    incidents = incidents_q.all()
    if tenant_id is not None:
        allowed_alert_ids = {str(a.id) for a in recent_alerts}
        incidents = [
            inc for inc in incidents
            if (inc.root_cause_alert_id and str(inc.root_cause_alert_id) in allowed_alert_ids)
            or any(str(aid) in allowed_alert_ids for aid in (inc.alert_ids or []))
        ]

    subnets = db.query(Subnet).order_by(Subnet.cidr).limit(40).all() if tenant_id is None else []

    wl_q = db.query(WirelessAP)
    if tenant_id is not None:
        wl_q = wl_q.filter(WirelessAP.controller_device_id.in_(dev_ids)) if dev_ids else wl_q.filter(False)
    wireless_aps = wl_q.order_by(WirelessAP.ap_name).limit(40).all()

    audit_q = db.query(AuditLog)
    if tenant_id is not None:
        audit_q = audit_q.filter(AuditLog.tenant_id == tenant_id)
    audit_logs = audit_q.order_by(desc(AuditLog.created_at)).limit(30).all()

    fleet_summary = {
        "devices_total": len(devices),
        "devices_online": online_cnt,
        "devices_offline": offline_cnt,
        "devices_degraded": degraded_cnt,
        "devices_unstable": unstable_cnt,
        "open_alerts": len(open_alerts),
        "open_incidents": sum(1 for i in incidents if getattr(i.status, "value", i.status) not in ("resolved", "closed")),
        "recent_drifts": len(open_drifts),
        "topology_links": len(neighbors),
        "subnets": len(subnets),
        "wireless_aps": len(wireless_aps),
    }

    candidates: list[RagSource] = []

    # 1. Devices
    asking_health = any(k in q_low for k in ("offline", "down", "degraded", "unstable", "status", "health", "device", "switch", "router", "inventory", "all"))
    matched_device_ids: set[uuid.UUID] = set()
    for d in devices:
        loc = " / ".join(p for p in (d.block, d.data_center, d.rack, d.site) if p) or "Unassigned"
        status_val = d.status.value if hasattr(d.status, "value") else str(d.status)
        vendor_val = d.vendor.value if hasattr(d.vendor, "value") else str(d.vendor)
        summary = (
            f"{d.hostname} ({d.ip_address}) | vendor={vendor_val} model={d.model or '-'} "
            f"os={d.os_version or '-'} | status={status_val}"
            f"{' [UNSTABLE]' if d.flagged_unstable else ''} | location={loc}"
            + (f" | snmp_error={d.last_snmp_poll_error}" if d.last_snmp_poll_error else "")
        )
        boost = 0.0
        if device_id and d.id == device_id:
            boost += 12.0
        if d.hostname.lower() in q_low or d.ip_address in q_low:
            boost += 10.0
            matched_device_ids.add(d.id)
        if asking_health and (status_val in ("offline", "degraded") or d.flagged_unstable or d.last_snmp_poll_error):
            boost += 3.5
        elif asking_health:
            boost += 1.0
        sc = _score_text(summary, tokens, boost=boost)
        if sc > 0:
            candidates.append(
                RagSource(
                    source_type="device",
                    title=f"Device {d.hostname} ({d.ip_address})",
                    summary=summary,
                    url=f"/devices/{d.id}",
                    score=sc,
                    metadata={"device_id": str(d.id), "status": status_val},
                )
            )

    # 2. Alerts
    asking_alerts = any(k in q_low for k in ("alert", "critical", "warning", "issue", "problem", "error", "fault", "flap", "down"))
    for a in recent_alerts:
        dev = dev_by_id.get(a.device_id)
        host = dev.hostname if dev else str(a.device_id)
        sev = a.severity.value if hasattr(a.severity, "value") else str(a.severity)
        state = "resolved" if a.resolved else "open"
        summary = f"[{sev.upper()} / {state}] {host}: {a.category} — {redact_secrets(a.message)} (seen {a.occurrence_count}x)"
        boost = 0.0
        if a.device_id in matched_device_ids or (device_id and a.device_id == device_id):
            boost += 5.0
        if not a.resolved and asking_alerts:
            boost += 4.0 if sev == "critical" else 2.5
        sc = _score_text(summary, tokens, boost=boost)
        if sc > 0:
            candidates.append(
                RagSource(
                    source_type="alert",
                    title=f"Alert ({sev}): {host} — {a.category}",
                    summary=summary,
                    url="/alerts",
                    score=sc,
                    metadata={"alert_id": str(a.id), "severity": sev, "resolved": a.resolved},
                )
            )

    # 3. Topology Links (LLDP/CDP)
    asking_topo = any(k in q_low for k in ("topology", "link", "neighbor", "lldp", "cdp", "connected", "uplink", "port", "interface", "cable"))
    for n in neighbors:
        dev = dev_by_id.get(n.device_id)
        host = dev.hostname if dev else str(n.device_id)
        summary = (
            f"{host}:{n.local_port} <-> {n.neighbor_name or '?'}:"
            f"{n.neighbor_port or '?'} ({n.protocol or 'LLDP'}, mode={n.port_mode or '-'}, vlan={n.vlan or '-'})"
        )
        boost = 0.0
        if n.device_id in matched_device_ids or (n.neighbor_device_id and n.neighbor_device_id in matched_device_ids):
            boost += 6.0
        if device_id and (n.device_id == device_id or n.neighbor_device_id == device_id):
            boost += 7.0
        if asking_topo:
            boost += 2.0
        sc = _score_text(summary, tokens, boost=boost)
        if sc > 0:
            candidates.append(
                RagSource(
                    source_type="topology_link",
                    title=f"Link {host}:{n.local_port} ↔ {n.neighbor_name or '?'}",
                    summary=summary,
                    url="/topology",
                    score=sc,
                )
            )

    # 4. Interface Status Transitions
    asking_if = any(k in q_low for k in ("interface", "port", "flap", "down", "link", "xe-", "ge-", "et-", "gi"))
    for ifs in if_statuses:
        dev = dev_by_id.get(ifs.device_id)
        host = dev.hostname if dev else str(ifs.device_id)
        st = ifs.status.value if hasattr(ifs.status, "value") else str(ifs.status)
        summary = f"{host} {ifs.if_descr}: {st} (changed at {ifs.changed_at.isoformat() if ifs.changed_at else '?'})"
        boost = 4.0 if (ifs.device_id in matched_device_ids or (device_id and ifs.device_id == device_id)) else 0.0
        if asking_if and st == InterfaceOperStatus.DOWN.value:
            boost += 2.5
        sc = _score_text(summary, tokens, boost=boost)
        if sc > 0:
            candidates.append(
                RagSource(
                    source_type="interface_status",
                    title=f"Interface {host} {ifs.if_descr} ({st})",
                    summary=summary,
                    url=f"/devices/{ifs.device_id}",
                    score=sc,
                )
            )

    # 5. Config Drift
    asking_drift = any(k in q_low for k in ("drift", "config", "changed", "diff", "compliance", "baseline"))
    for dr in open_drifts:
        dev = dev_by_id.get(dr.device_id)
        host = dev.hostname if dev else str(dr.device_id)
        sev = dr.severity.value if hasattr(dr.severity, "value") else str(dr.severity)
        st = dr.status.value if hasattr(dr.status, "value") else str(dr.status)
        snippet = redact_secrets((dr.ai_summary or dr.cli_diff or dr.diff_text or "")[:400])
        summary = f"{host} drift [{sev}/{st}] +{dr.added_lines}/-{dr.removed_lines} lines: {snippet}"
        boost = 4.0 if (dr.device_id in matched_device_ids or (device_id and dr.device_id == device_id)) else 0.0
        if asking_drift:
            boost += 3.0
        sc = _score_text(summary, tokens, boost=boost)
        if sc > 0:
            candidates.append(
                RagSource(
                    source_type="config_drift",
                    title=f"Config Drift: {host} ({sev})",
                    summary=summary,
                    url="/drift",
                    score=sc,
                )
            )

    # 6. Config Snapshots (decrypt latest per matched device or top few devices, always redacted)
    target_snap_ids = list(matched_device_ids)
    if device_id and device_id not in target_snap_ids:
        target_snap_ids.insert(0, device_id)
    if not target_snap_ids and any(k in q_low for k in ("config", "vlan", "bgp", "ospf", "acl", "snmp", "ntp", "ssh", "interface", "routing")):
        target_snap_ids = dev_ids[:5]
    for did in target_snap_ids[:5]:
        snap = (
            db.query(ConfigSnapshot)
            .filter(ConfigSnapshot.device_id == did)
            .order_by(desc(ConfigSnapshot.created_at), desc(ConfigSnapshot.seq))
            .first()
        )
        if not snap:
            continue
        dev = dev_by_id.get(did)
        host = dev.hostname if dev else str(did)
        try:
            plain_cfg = decrypt_config(snap.running_config_encrypted)
        except Exception:  # noqa: BLE001
            continue
        excerpt = _extract_relevant_config_excerpt(plain_cfg, tokens)
        if excerpt:
            sc = _score_text(excerpt, tokens, boost=5.0 if did in matched_device_ids or did == device_id else 1.5)
            candidates.append(
                RagSource(
                    source_type="config_snapshot",
                    title=f"Running Config: {host} (v{snap.version})",
                    summary=excerpt,
                    url=f"/devices/{did}",
                    score=sc,
                )
            )

    # 7. Syslogs
    asking_syslog = any(k in q_low for k in ("syslog", "log", "error", "auth", "login", "bgp", "ospf", "trap", "flap"))
    for sl in syslogs:
        dev = dev_by_id.get(sl.device_id) if sl.device_id else None
        host = dev.hostname if dev else (sl.reported_hostname or sl.source_ip)
        sev = sl.severity.name if hasattr(sl.severity, "name") else str(sl.severity)
        summary = f"[{sev}] {host} ({sl.tag or '-'}): {redact_secrets(sl.message[:300])}"
        boost = 3.5 if (sl.device_id and sl.device_id in matched_device_ids) else 0.0
        if asking_syslog:
            boost += 1.5
        sc = _score_text(summary, tokens, boost=boost)
        if sc > 0:
            candidates.append(
                RagSource(
                    source_type="syslog",
                    title=f"Syslog ({sev}): {host}",
                    summary=summary,
                    url="/syslog",
                    score=sc,
                )
            )

    # 8. Incidents, Change Requests, Subnets, Wireless APs, Audit Logs
    for inc in incidents:
        st = inc.status.value if hasattr(inc.status, "value") else str(inc.status)
        sev = inc.severity.value if hasattr(inc.severity, "value") else str(inc.severity)
        summary = f"[{sev}/{st}] {inc.title}: {redact_secrets((inc.root_cause_summary or inc.summary or '')[:300])}"
        sc = _score_text(summary, tokens, boost=2.5 if st not in ("resolved", "closed") else 0.5)
        if sc > 0:
            candidates.append(
                RagSource(source_type="incident", title=f"Incident: {inc.title}", summary=summary, url="/incidents", score=sc)
            )

    for cr in change_reqs:
        dev = dev_by_id.get(cr.device_id)
        host = dev.hostname if dev else str(cr.device_id)
        st = cr.status.value if hasattr(cr.status, "value") else str(cr.status)
        summary = f"CR for {host} [{st}] risk={cr.risk_score}: {redact_secrets((cr.description or '')[:260])}"
        sc = _score_text(summary, tokens, boost=3.0 if cr.device_id in matched_device_ids else 1.0)
        if sc > 0:
            candidates.append(
                RagSource(source_type="change_request", title=f"Change Request: {host} ({st})", summary=summary, url="/change-requests", score=sc)
            )

    for sub in subnets:
        summary = f"{sub.cidr} ({sub.name or '-'}, vlan={sub.vlan_id or '-'}, site={sub.site or '-'}): {sub.description or ''}"
        sc = _score_text(summary, tokens, boost=1.5 if any(k in q_low for k in ("subnet", "ipam", "cidr", "vlan", "ip")) else 0.0)
        if sc > 0:
            candidates.append(
                RagSource(source_type="subnet", title=f"Subnet {sub.cidr}", summary=summary, url="/ipam", score=sc)
            )

    for ap in wireless_aps:
        summary = f"AP {ap.ap_name or ap.id} ({ap.vendor}, ip={ap.ap_ip_address or ap.management_ip or '-'}, clients={ap.client_count or 0}, site={ap.site or '-'})"
        sc = _score_text(summary, tokens, boost=1.5 if any(k in q_low for k in ("ap", "wifi", "wireless", "ssid", "client")) else 0.0)
        if sc > 0:
            candidates.append(
                RagSource(source_type="wireless_ap", title=f"Wireless AP: {ap.ap_name or ap.id}", summary=summary, url="/wireless", score=sc)
            )

    asking_audit = any(k in q_low for k in ("audit", "who", "user", "login", "failed", "rejected", "history", "activity"))
    for al in audit_logs:
        summary = f"{al.created_at.isoformat() if al.created_at else '?'} | {al.actor} | {al.action} ({al.result}) on {al.device_hostname or '-'}: {redact_secrets((al.detail or '')[:200])}"
        sc = _score_text(summary, tokens, boost=2.0 if asking_audit else 0.0)
        if sc > 0:
            candidates.append(
                RagSource(source_type="audit_log", title=f"Audit: {al.action} ({al.result})", summary=summary, url="/audit-log", score=sc)
            )

    candidates.sort(key=lambda s: s.score, reverse=True)
    return fleet_summary, candidates[:limit]


def _build_llm_messages(
    question: str,
    fleet_summary: dict[str, Any],
    sources: list[RagSource],
    history: list[dict[str, str]] | None = None,
) -> tuple[str, list[dict[str, str]]]:
    system_prompt = (
        "You are NetGuard Infra Assistant, a read-only network operations & security copilot. "
        "Answer the user's question strictly using the provided LIVE INFRASTRUCTURE CONTEXT. "
        "Cite source titles in square brackets (e.g. [Device nmc-core1 (172.16.100.194)]). "
        "If the context does not contain enough information to answer definitively, say what is missing "
        "and never invent IP addresses, interface names, or device states."
    )

    lines = [f"FLEET SUMMARY: {fleet_summary}", "", "RETRIEVED SOURCES:"]
    budget = max(2000, int(settings.RAG_MAX_CONTEXT_CHARS))
    used = 0
    for idx, src in enumerate(sources, start=1):
        block = f"[{idx}] ({src.source_type}) {src.title}\n{src.summary}\n"
        if used + len(block) > budget:
            break
        lines.append(block)
        used += len(block)

    messages: list[dict[str, str]] = []
    for item in (history or [])[-6:]:
        role = item.get("role")
        content = (item.get("content") or "").strip()
        if role in ("user", "assistant") and content:
            messages.append({"role": role, "content": content[:1500]})

    messages.append({
        "role": "user",
        "content": "LIVE INFRASTRUCTURE CONTEXT:\n" + "\n".join(lines) + f"\nQUESTION:\n{question}",
    })
    return system_prompt, messages


def _call_llm_chat(system_prompt: str, messages: list[dict[str, str]]) -> str:
    cfg = get_local_llm_config()
    provider, model, ready = _active_provider()
    if not ready or not model:
        raise RuntimeError("No local LLM server configured")

    base_url = cfg["base_url"].rstrip("/")
    timeout = float(cfg.get("timeout_seconds") or 60.0)

    if provider == "ollama":
        url = f"{base_url}/api/chat"
        payload = {
            "model": model,
            "stream": False,
            "options": {"num_ctx": int(cfg.get("num_ctx") or 8192)},
            "messages": [{"role": "system", "content": system_prompt}, *messages],
        }
        resp = httpx.post(url, json=payload, timeout=timeout)
        resp.raise_for_status()
        return (resp.json().get("message", {}).get("content") or "").strip()

    if provider == "local_openai":
        endpoint = f"{base_url}/chat/completions" if base_url.endswith("/v1") else f"{base_url}/v1/chat/completions"
        payload = {
            "model": model,
            "temperature": 0.2,
            "messages": [{"role": "system", "content": system_prompt}, *messages],
        }
        resp = httpx.post(endpoint, json=payload, timeout=timeout)
        resp.raise_for_status()
        choices = resp.json().get("choices") or []
        return (choices[0].get("message", {}).get("content") or "").strip() if choices else ""

    raise RuntimeError(f"Unsupported local LLM provider '{provider}'")


def _build_retrieval_fallback(fleet_summary: dict[str, Any], sources: list[RagSource], note: str | None) -> str:
    header = (
        f"Live Fleet Snapshot: {fleet_summary['devices_total']} device(s) "
        f"({fleet_summary['devices_online']} online, {fleet_summary['devices_offline']} offline, "
        f"{fleet_summary['devices_degraded']} degraded), "
        f"{fleet_summary['open_alerts']} open alert(s), "
        f"{fleet_summary['open_incidents']} open incident(s), "
        f"{fleet_summary['recent_drifts']} recent drift(s), "
        f"{fleet_summary['topology_links']} topology link(s)."
    )
    if not sources:
        body = "No matching records were found for that query in your tenant scope."
    else:
        bullets = "\n".join(f"- **[{s.title}]** — {s.summary}" for s in sources[:8])
        body = f"Top matching infrastructure evidence:\n{bullets}"
    footer = f"\n\n_{note}_" if note else ""
    return f"{header}\n\n{body}{footer}"


def answer_infra_question(
    db: Session,
    question: str,
    *,
    history: list[dict[str, str]] | None = None,
    tenant_id: uuid.UUID | None = None,
    device_id: uuid.UUID | None = None,
    max_sources: int | None = None,
) -> dict[str, Any]:
    fleet_summary, sources = retrieve_infra_context(
        db,
        question,
        tenant_id=tenant_id,
        device_id=device_id,
        max_sources=max_sources,
    )
    provider, model, ready = _active_provider()
    llm_used = False
    llm_error: str | None = None
    answer = ""

    if ready:
        system_prompt, messages = _build_llm_messages(question, fleet_summary, sources, history=history)
        try:
            answer = _call_llm_chat(system_prompt, messages)
            llm_used = bool(answer)
        except Exception as exc:  # noqa: BLE001
            logger.warning("RAG LLM synthesis failed (%s): %s", provider, exc)
            llm_error = f"Local LLM ({provider}) failed ({exc}); showing grounded retrieval results."

    if not llm_used:
        fallback_note = llm_error or (
            "Showing grounded Retrieval Mode results. Click 'Local LLM' in the header to attach Ollama, LM Studio, or vLLM (no API key needed)."
        )
        answer = _build_retrieval_fallback(fleet_summary, sources, fallback_note)

    return {
        "answer": answer,
        "sources": [s.to_dict() for s in sources],
        "fleet_summary": fleet_summary,
        "llm_used": llm_used,
        "provider": provider if ready else "retrieval",
        "model": model if llm_used else None,
        "llm_error": llm_error,
    }
