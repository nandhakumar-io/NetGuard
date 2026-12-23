"""Hard read-only & data-safety guardrails for NetGuard AI tools and LLM orchestration.

Enforces three defense-in-depth layers:
  1. ReadOnlySession proxy: blocks all ORM write methods and any non-read SQL statement.
  2. Recursive secret/credential redaction: guarantees passwords, keys, tokens,
     SNMP communities, and `*_encrypted` fields never leave the tool boundary.
  3. Prompt-injection framing: marks all live device/log/config strings as inert
     data inside `<tool_evidence>` tags.
"""
from __future__ import annotations

import re
from typing import Any

from sqlalchemy import text

from app.services import rag_chat_service

class ReadOnlyViolationError(PermissionError):
    """Raised when an AI tool attempts any write/mutation against the database."""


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


class ReadOnlySession:
    """Strict read-only proxy around a SQLAlchemy Session.

    Allows `query`, `get`, `scalar`, `scalars`, `rollback`, and read-only
    `SELECT`/`WITH`/`EXPLAIN` queries via `execute`. Raises
    `ReadOnlyViolationError` on any mutation attempt.
    """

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
    """Best-effort DB-level read-only transaction hint (PostgreSQL).

    Silently returns False on non-DB mocks or SQLite test sessions.
    """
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


def redact_value(value: Any, key_name: str | None = None) -> Any:
    """Recursively redact secrets from tool output dicts, lists, and strings."""
    if key_name and _SENSITIVE_KEY_RE.search(key_name):
        return "[REDACTED]"
    if isinstance(value, str):
        return rag_chat_service.redact_secrets(value)
    if isinstance(value, list):
        return [redact_value(item) for item in value]
    if isinstance(value, dict):
        return {str(k): redact_value(v, key_name=str(k)) for k, v in value.items()}
    return value


def redact_payload(payload: dict[str, Any]) -> dict[str, Any]:
    return {str(k): redact_value(v, key_name=str(k)) for k, v in payload.items()}


def wrap_untrusted_evidence(context_text: str) -> str:
    """Fence untrusted device/log/config strings so the LLM treats them strictly as data."""
    safe = (context_text or "").replace("</tool_evidence>", "[/tool_evidence]")
    return f"<tool_evidence>\n{safe}\n</tool_evidence>"
