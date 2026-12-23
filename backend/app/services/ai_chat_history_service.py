"""Disk-backed AI chat history service (per-user, lazy-loaded, low RAM).

Storage layout (on the persistent writable ``netguard_backups`` volume):
  <HISTORY_ROOT>/<user_dir>/index.json              # Lightweight metadata only
  <HISTORY_ROOT>/<user_dir>/threads/<id>.jsonl      # One JSON message per line

Design goals:
  - Minimal RAM usage: listing threads only reads ``index.json``; message bodies
    stay on disk and are only read when a thread is opened.
  - Survives browser refreshes, tab closes, logouts, and container restarts.
  - Strict per-user isolation and path-traversal protection.
  - Secrets are redacted before writing to disk.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from app.services.ai_tools import safety

_DEFAULT_ROOT = Path("/app/data/backups/.ai_chat_history")
_THREAD_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
_LOCK = threading.Lock()
_MAX_THREADS_PER_USER = 200
_MAX_MESSAGES_PER_THREAD = 500
_MAX_TITLE_LEN = 100


def _history_root() -> Path:
    env = os.environ.get("AI_CHAT_HISTORY_DIR", "").strip()
    return Path(env) if env else _DEFAULT_ROOT


def _user_dir(user_key: str) -> Path:
    digest = hashlib.sha256(str(user_key or "anonymous").encode("utf-8")).hexdigest()[:24]
    base = _history_root() / digest
    (base / "threads").mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(_history_root(), 0o700)
        os.chmod(base, 0o700)
        os.chmod(base / "threads", 0o700)
    except OSError:
        pass
    return base


def _index_path(user_key: str) -> Path:
    return _user_dir(user_key) / "index.json"


def _thread_path(user_key: str, thread_id: str) -> Path:
    safe_id = _validate_thread_id(thread_id)
    return _user_dir(user_key) / "threads" / f"{safe_id}.jsonl"


def _validate_thread_id(thread_id: str) -> str:
    tid = str(thread_id or "").strip()
    if not _THREAD_ID_RE.match(tid):
        raise ValueError("Invalid thread ID.")
    return tid


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, separators=(",", ":"))
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _atomic_write_jsonl(path: Path, items: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            for item in items:
                fh.write(json.dumps(item, ensure_ascii=False, separators=(",", ":")) + "\n")
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _load_index_unlocked(user_key: str) -> list[dict[str, Any]]:
    idx_path = _index_path(user_key)
    if not idx_path.exists():
        return []
    try:
        raw = json.loads(idx_path.read_text(encoding="utf-8"))
        if isinstance(raw, list):
            return [r for r in raw if isinstance(r, dict) and r.get("id")]
    except Exception:
        return []
    return []


def _save_index_unlocked(user_key: str, entries: list[dict[str, Any]]) -> None:
    entries.sort(key=lambda e: int(e.get("updated_at") or 0), reverse=True)
    trimmed = entries[:_MAX_THREADS_PER_USER]
    # Remove orphaned thread files if trimmed
    for dropped in entries[_MAX_THREADS_PER_USER:]:
        tid = dropped.get("id")
        if tid and _THREAD_ID_RE.match(str(tid)):
            try:
                (_user_dir(user_key) / "threads" / f"{tid}.jsonl").unlink(missing_ok=True)
            except OSError:
                pass
    _atomic_write_json(_index_path(user_key), trimmed)


def _sanitize_title(title: str | None, fallback: str = "New chat") -> str:
    clean = " ".join(str(title or "").split()).strip()
    if not clean:
        return fallback
    return clean[:_MAX_TITLE_LEN]


def _sanitize_message(msg: dict[str, Any]) -> dict[str, Any]:
    role = "assistant" if msg.get("role") == "assistant" else "user"
    content = str(msg.get("content") or "")
    redacted_content = safety.redact_value(content)
    if not isinstance(redacted_content, str):
        redacted_content = str(redacted_content)
    now_ms = int(time.time() * 1000)
    out: dict[str, Any] = {
        "id": str(msg.get("id") or f"{now_ms}-{uuid.uuid4().hex[:6]}"),
        "role": role,
        "content": redacted_content,
        "createdAt": int(msg.get("createdAt") or now_ms),
    }
    if role == "assistant":
        if "sources" in msg and isinstance(msg["sources"], list):
            out["sources"] = safety.redact_value(msg["sources"][:25])
        if "llmUsed" in msg:
            out["llmUsed"] = bool(msg["llmUsed"])
        if msg.get("provider"):
            out["provider"] = str(msg["provider"])[:64]
        if msg.get("model") is not None:
            out["model"] = str(msg["model"])[:120] if msg["model"] else None
        if isinstance(msg.get("orchestrator"), dict):
            out["orchestrator"] = safety.redact_payload(msg["orchestrator"])
    return out


def _read_thread_messages_unlocked(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    messages: list[dict[str, Any]] = []
    try:
        with path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                    if isinstance(obj, dict) and obj.get("role") in ("user", "assistant"):
                        messages.append(obj)
                except Exception:
                    continue
    except OSError:
        return []
    return messages


def get_storage_stats(user_key: str) -> dict[str, Any]:
    with _LOCK:
        entries = _load_index_unlocked(user_key)
        threads_dir = _user_dir(user_key) / "threads"
        total_bytes = 0
        try:
            idx = _index_path(user_key)
            if idx.exists():
                total_bytes += idx.stat().st_size
            for f in threads_dir.glob("*.jsonl"):
                try:
                    total_bytes += f.stat().st_size
                except OSError:
                    pass
        except OSError:
            pass
        return {
            "thread_count": len(entries),
            "bytes_on_disk": total_bytes,
            "storage": "disk",
        }


def list_threads(user_key: str, q: str | None = None, limit: int = 100) -> dict[str, Any]:
    with _LOCK:
        entries = _load_index_unlocked(user_key)
        query = (q or "").strip().lower()
        if query:
            matched: list[dict[str, Any]] = []
            for entry in entries:
                title = str(entry.get("title") or "").lower()
                preview = str(entry.get("preview") or "").lower()
                if query in title or query in preview:
                    matched.append(entry)
                    continue
                # Fallback: stream-scan the JSONL file line by line without keeping it in RAM
                tid = entry.get("id")
                if tid and _THREAD_ID_RE.match(str(tid)):
                    tpath = _user_dir(user_key) / "threads" / f"{tid}.jsonl"
                    if tpath.exists():
                        try:
                            with tpath.open("r", encoding="utf-8") as fh:
                                for line in fh:
                                    if query in line.lower():
                                        matched.append(entry)
                                        break
                        except OSError:
                            pass
            entries = matched

        threads_dir = _user_dir(user_key) / "threads"
        total_bytes = 0
        try:
            idx = _index_path(user_key)
            if idx.exists():
                total_bytes += idx.stat().st_size
            for f in threads_dir.glob("*.jsonl"):
                try:
                    total_bytes += f.stat().st_size
                except OSError:
                    pass
        except OSError:
            pass

        return {
            "threads": entries[: max(1, min(limit, _MAX_THREADS_PER_USER))],
            "total": len(entries),
            "bytes_on_disk": total_bytes,
            "storage": "disk",
        }


def create_thread(user_key: str, title: str | None = None, thread_id: str | None = None) -> dict[str, Any]:
    with _LOCK:
        now_ms = int(time.time() * 1000)
        tid = _validate_thread_id(thread_id) if thread_id else f"t-{now_ms}-{uuid.uuid4().hex[:8]}"
        entries = _load_index_unlocked(user_key)
        existing = next((e for e in entries if e.get("id") == tid), None)
        if existing:
            return existing
        entry = {
            "id": tid,
            "title": _sanitize_title(title),
            "created_at": now_ms,
            "updated_at": now_ms,
            "message_count": 0,
            "preview": "",
        }
        tpath = _thread_path(user_key, tid)
        if not tpath.exists():
            _atomic_write_jsonl(tpath, [])
        entries.insert(0, entry)
        _save_index_unlocked(user_key, entries)
        return entry


def get_thread(user_key: str, thread_id: str) -> dict[str, Any] | None:
    safe_id = _validate_thread_id(thread_id)
    with _LOCK:
        entries = _load_index_unlocked(user_key)
        entry = next((e for e in entries if e.get("id") == safe_id), None)
        tpath = _thread_path(user_key, safe_id)
        if entry is None and not tpath.exists():
            return None
        messages = _read_thread_messages_unlocked(tpath)
        if entry is None:
            now_ms = int(time.time() * 1000)
            entry = {
                "id": safe_id,
                "title": "Recovered chat",
                "created_at": now_ms,
                "updated_at": now_ms,
                "message_count": len(messages),
                "preview": "",
            }
        return {
            **entry,
            "message_count": len(messages),
            "messages": messages,
        }


def rename_thread(user_key: str, thread_id: str, title: str) -> dict[str, Any] | None:
    safe_id = _validate_thread_id(thread_id)
    with _LOCK:
        entries = _load_index_unlocked(user_key)
        entry = next((e for e in entries if e.get("id") == safe_id), None)
        if entry is None:
            return None
        entry["title"] = _sanitize_title(title, fallback=entry.get("title") or "New chat")
        entry["updated_at"] = int(time.time() * 1000)
        _save_index_unlocked(user_key, entries)
        return entry


def append_messages(
    user_key: str,
    thread_id: str,
    new_messages: list[dict[str, Any]],
    *,
    replace_existing: bool = False,
) -> dict[str, Any]:
    safe_id = _validate_thread_id(thread_id)
    sanitized = [_sanitize_message(m) for m in new_messages]
    with _LOCK:
        tpath = _thread_path(user_key, safe_id)
        existing_msgs = [] if replace_existing else _read_thread_messages_unlocked(tpath)
        combined = (existing_msgs + sanitized)[-_MAX_MESSAGES_PER_THREAD:]
        _atomic_write_jsonl(tpath, combined)

        now_ms = int(time.time() * 1000)
        entries = _load_index_unlocked(user_key)
        entry = next((e for e in entries if e.get("id") == safe_id), None)
        first_user = next((m.get("content", "") for m in combined if m.get("role") == "user"), "")
        last_content = combined[-1].get("content", "") if combined else ""
        if entry is None:
            entry = {
                "id": safe_id,
                "title": _sanitize_title(first_user[:48] if first_user else "New chat"),
                "created_at": now_ms,
                "updated_at": now_ms,
                "message_count": len(combined),
                "preview": " ".join(str(last_content).split())[:120],
            }
            entries.insert(0, entry)
        else:
            if (not entry.get("title") or entry.get("title") == "New chat") and first_user:
                entry["title"] = _sanitize_title(first_user[:48])
            entry["updated_at"] = now_ms
            entry["message_count"] = len(combined)
            entry["preview"] = " ".join(str(last_content).split())[:120]
        _save_index_unlocked(user_key, entries)
        return entry


def delete_thread(user_key: str, thread_id: str) -> bool:
    safe_id = _validate_thread_id(thread_id)
    with _LOCK:
        entries = _load_index_unlocked(user_key)
        new_entries = [e for e in entries if e.get("id") != safe_id]
        tpath = _thread_path(user_key, safe_id)
        existed = len(new_entries) != len(entries) or tpath.exists()
        try:
            tpath.unlink(missing_ok=True)
        except OSError:
            pass
        if len(new_entries) != len(entries):
            _save_index_unlocked(user_key, new_entries)
        return existed


def clear_all_threads(user_key: str) -> int:
    with _LOCK:
        entries = _load_index_unlocked(user_key)
        threads_dir = _user_dir(user_key) / "threads"
        removed = 0
        for f in threads_dir.glob("*.jsonl"):
            try:
                f.unlink(missing_ok=True)
                removed += 1
            except OSError:
                pass
        _save_index_unlocked(user_key, [])
        return max(removed, len(entries))


def import_threads(user_key: str, raw_threads: list[dict[str, Any]]) -> dict[str, Any]:
    """One-time migration helper from browser localStorage to disk."""
    imported = 0
    for rt in raw_threads[:_MAX_THREADS_PER_USER]:
        if not isinstance(rt, dict):
            continue
        msgs = rt.get("messages")
        if not isinstance(msgs, list) or not msgs:
            continue
        raw_id = str(rt.get("id") or "").strip()
        if not _THREAD_ID_RE.match(raw_id):
            raw_id = f"imp-{int(time.time() * 1000)}-{uuid.uuid4().hex[:6]}"
        # Skip if already imported
        if get_thread(user_key, raw_id) is not None:
            continue
        create_thread(user_key, title=rt.get("title"), thread_id=raw_id)
        append_messages(user_key, raw_id, msgs, replace_existing=True)
        imported += 1
    return {"imported": imported, **get_storage_stats(user_key)}
