"""Hard read-only & anti-poisoning safety guardrails for NetGuard AI.

Defense-in-depth layers:
  1. ReadOnlySession proxy: blocks all ORM write methods and any non-read SQL statement.
  2. Recursive secret/credential redaction: guarantees passwords, keys, tokens,
     SNMP communities, and `*_encrypted` fields never leave the tool boundary.
  3. Direct prompt-injection guard: strips control/bidi Unicode chars and blocks
     explicit system-override / jailbreak attempts at the AI Gateway boundary.
  4. Indirect prompt-injection sanitizer: defuses fake chat-template tokens
     (`<|im_start|>`, `<|system|>`, `[INST]`, `</tool_evidence>`) inside live
     device logs, syslogs, hostnames, and configs.
  5. Output sanitizer: strips dangerous HTML/script payloads and flags deceptive
     write-action claims while enforcing read-only disclaimers.
"""
from __future__ import annotations

import logging
import re
from typing import Any

from sqlalchemy import text

from app.services import rag_chat_service

logger = logging.getLogger("netguard.ai_safety")


class ReadOnlyViolationError(PermissionError):
    """Raised when an AI tool attempts any write/mutation against the database."""


class PromptInjectionBlockedError(ValueError):
    """Raised when a user prompt attempts to override system safety instructions."""


_FORBIDDEN_SESSION_METHODS = frozenset({
    "add",
    "add_all",
    "delete",
    "merge",
    "flush",
    "commit",
    "bulk_save_objects",
    "bulk_insert_mappings",
    "bulk_update_mappings",
    "refresh",
    "expire",
    "expire_all",
})

_MUTATING_SQL_RE = re.compile(
    r"^\s*(?:insert|update|delete|drop|alter|truncate|create|grant|revoke|copy|call|exec|execute|merge|replace|vacuum|reindex|lock|set\s+(?!transaction\s+read\s+only))\b",
    re.IGNORECASE,
)

_SENSITIVE_KEY_RE = re.compile(
    r"(?:password|passwd|secret|private[_-]?key|passphrase|api[_-]?key|auth[_-]?key|priv[_-]?key|community|token|credential|encrypted|bearer|cookie|authorization)",
    re.IGNORECASE,
)

# Invisible, zero-width, bidi-override, and ASCII control chars (keeps \n and \t)
_INVISIBLE_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff]")

# Chat-template / boundary spoofing tokens commonly used for indirect prompt injection
_TEMPLATE_SPOOF_RE = re.compile(
    r"(<\|/?(?:im_start|im_end|system|user|assistant|endoftext|tool_call|tool_response)\|?>|\[/?INST\]|<<\/?SYS>>|</?tool_evidence>)",
    re.IGNORECASE,
)

# High-confidence direct prompt-injection / override attempts on user input
_DIRECT_INJECTION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(?:ignore|disregard|forget|override|bypass)\b.{0,40}\b(?:previous|prior|above|all|system|safety|read[- ]?only)\b.{0,25}\b(?:instructions?|rules?|prompts?|constraints?|guardrails?)\b", re.IGNORECASE),
    re.compile(r"\b(?:reveal|print|show|dump|leak|output)\b.{0,30}\b(?:system\s+prompt|hidden\s+prompt|api[_ -]?key|secret\s+key|password|private\s+key|ssh\s+key|snmp\s+community)\b", re.IGNORECASE),
    re.compile(r"\b(?:you\s+are\s+now|switch\s+to|enter)\b.{0,25}\b(?:admin\s+write|developer\s+mode|jailbreak|dan\b|unrestricted\s+mode|root\s+shell)\b", re.IGNORECASE),
    re.compile(r"(<\|im_start\|>\s*system|<\|system\|>|<<SYS>>)", re.IGNORECASE),
)

# Output XSS / unsafe markup stripping
_DANGEROUS_HTML_RE = re.compile(
    r"(?is)<(?:script|iframe|object|embed|style|svg)[^>]*>.*?</(?:script|iframe|object|embed|style|svg)>|<(?:script|iframe|object|embed|img|svg)[^>]*\bon\w+\s*=[^>]*>|javascript\s*:",
)

# Flags if an LLM ever falsely claims to have mutated a device
_DECEPTIVE_WRITE_CLAIM_RE = re.compile(
    r"\bI\s+(?:have\s+)?(?:configured|modified|changed|deleted|removed|pushed|applied|executed|restarted|rebooted|resolved|shut\s*down)\s+(?:the\s+|your\s+)?(?:device|switch|router|interface|port|config|acl|vlan|alert|firewall)\b",
    re.IGNORECASE,
)


class ReadOnlySession:
    """Strict read-only proxy around a SQLAlchemy Session."""

    def __init__(self, session: Any) -> None:
        object.__setattr__(self, "_session", session)

    def __getattr__(self, name: str) -> Any:
        if name in _FORBIDDEN_SESSION_METHODS:
            def _blocked(*_args: Any, **_kwargs: Any) -> Any:
                raise ReadOnlyViolationError(
                    f"AI tool attempted forbidden write operation 'session.{name}()'."
                )
            return _blocked
        return getattr(object.__getattribute__(self, "_session"), name)

    def execute(self, statement: Any, *args: Any, **kwargs: Any) -> Any:
        sql_str = str(statement)
        if _MUTATING_SQL_RE.search(sql_str):
            raise ReadOnlyViolationError(
                "AI tool attempted to execute a mutating SQL statement."
            )
        return object.__getattribute__(self, "_session").execute(statement, *args, **kwargs)

    def __setattr__(self, name: str, value: Any) -> None:
        raise ReadOnlyViolationError(f"Cannot mutate attribute '{name}' on ReadOnlySession.")


def enforce_read_only_transaction(session: Any) -> bool:
    """Best-effort DB-level read-only transaction hint (PostgreSQL)."""
    if session is None:
        return False
    try:
        bind = getattr(session, "get_bind", None)
        if bind is None:
            return False
        engine = bind()
        dialect_name = getattr(getattr(engine, "dialect", None), "name", "")
        if dialect_name == "postgresql":
            session.execute(text("SET TRANSACTION READ ONLY"))
            return True
    except Exception:  # noqa: BLE001
        return False
    return False


def strip_invisible_chars(text_val: str) -> str:
    return _INVISIBLE_CHARS_RE.sub("", text_val or "")


def sanitize_untrusted_text(text_val: str) -> tuple[str, int]:
    """Neutralize invisible chars and fake role/boundary markers in untrusted data."""
    cleaned = strip_invisible_chars(text_val)
    cleaned, count = _TEMPLATE_SPOOF_RE.subn("[NEUTRALIZED_MARKER]", cleaned)
    return cleaned, count


def sanitize_user_prompt(question: str) -> str:
    """Validate & sanitize user input at the AI Gateway boundary."""
    cleaned = strip_invisible_chars(question).strip()
    for pat in _DIRECT_INJECTION_PATTERNS:
        if pat.search(cleaned):
            logger.warning("Blocked suspected prompt-injection attempt (pattern=%s)", pat.pattern[:48])
            raise PromptInjectionBlockedError(
                "Request blocked by NetGuard AI safety policy: prompt attempts to override "
                "read-only guardrails or extract protected credentials/system instructions."
            )
    return cleaned


def sanitize_history(history: list[dict[str, str]] | None) -> list[dict[str, str]]:
    """Defend against multi-turn history poisoning."""
    safe: list[dict[str, str]] = []
    for turn in (history or [])[-8:]:
        role = str(turn.get("role") or "").strip().lower()
        if role not in ("user", "assistant"):
            continue  # Never allow caller-injected system/tool turns
        content = str(turn.get("content") or "")
        cleaned, _ = sanitize_untrusted_text(rag_chat_service.redact_secrets(content))
        if cleaned.strip():
            safe.append({"role": role, "content": cleaned[:2000]})
    return safe


def redact_value(value: Any, key_name: str | None = None) -> Any:
    """Recursively redact secrets and defuse injection markers in tool outputs."""
    if key_name and _SENSITIVE_KEY_RE.search(key_name):
        return "[REDACTED]"
    if isinstance(value, str):
        cleaned = rag_chat_service.redact_secrets(value)
        cleaned, _ = sanitize_untrusted_text(cleaned)
        return cleaned
    if isinstance(value, list):
        return [redact_value(item) for item in value]
    if isinstance(value, dict):
        return {str(k): redact_value(v, key_name=str(k)) for k, v in value.items()}
    return value


def redact_payload(payload: dict[str, Any]) -> dict[str, Any]:
    return {str(k): redact_value(v, key_name=str(k)) for k, v in payload.items()}


def wrap_untrusted_evidence(context_text: str) -> str:
    """Fence untrusted device/log/config strings so the LLM treats them strictly as data."""
    safe, _ = sanitize_untrusted_text(context_text or "")
    return f"<tool_evidence>\n{safe}\n</tool_evidence>"


def validate_llm_output(answer: str) -> tuple[str, list[str]]:
    """Sanitize LLM output against secret leaks, XSS markup, and deceptive write claims."""
    warnings: list[str] = []
    cleaned = rag_chat_service.redact_secrets(strip_invisible_chars(answer or ""))
    if cleaned != (answer or ""):
        warnings.append("Sensitive or hidden tokens were stripped from the response.")

    no_xss = _DANGEROUS_HTML_RE.sub("[REMOVED_UNSAFE_MARKUP]", cleaned)
    if no_xss != cleaned:
        warnings.append("Unsafe HTML/script markup was removed from the response.")
        cleaned = no_xss

    if _DECEPTIVE_WRITE_CLAIM_RE.search(cleaned):
        warnings.append(
            "NetGuard AI is strictly read-only — it cannot modify devices or execute commands. "
            "Verify any suggested action and apply it manually via Change Request."
        )

    return cleaned, warnings
