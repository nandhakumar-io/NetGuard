"""Lightweight persistent settings for Scheduled Drift Monitoring & Scheduled Backups.

Stored in data/maintenance_schedules.json so operators can toggle schedules and
adjust cadence (daily / weekly / interval hours) from the UI without requiring a
database migration or container restart.
"""
from __future__ import annotations

import datetime
import fcntl
import json
import os
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from app.core.config import settings

_SCHEDULE_PATH = Path("data/backups/.maintenance_schedules.json")
_LOCK = threading.Lock()
_VALID_SECTIONS = ("drift", "backups")
_VALID_FREQUENCIES = ("daily", "weekly", "interval")
_VALID_BASELINES = ("previous_backup", "golden_config")


@contextmanager
def _schedule_lock():
    _SCHEDULE_PATH.parent.mkdir(parents=True, exist_ok=True)
    with _LOCK:
        with _SCHEDULE_PATH.with_suffix(".lock").open("a", encoding="utf-8") as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _defaults() -> dict[str, Any]:
    return {
        "drift": {
            "enabled": True,
            "frequency": "daily",  # daily | interval | weekly
            "hour_utc": int(settings.DRIFT_SWEEP_HOUR_UTC),
            "interval_hours": 24,
            "baseline": "previous_backup",  # previous_backup | golden_config
            "last_run_at": None,
            "_next_run_at": None,
        },
        "backups": {
            "enabled": True,
            "frequency": "daily",  # daily | weekly | interval
            "hour_utc": 3,
            "interval_hours": 24,
            "include_database": False,
            "include_metrics": False,
            "retention_days": 30,
            "last_run_at": None,
            "_next_run_at": None,
        },
    }


def _check_section(section: str) -> None:
    if section not in _VALID_SECTIONS:
        raise ValueError(f"Unknown schedule section: {section}")


def _load_all() -> dict[str, Any]:
    data = _defaults()
    if _SCHEDULE_PATH.exists():
        try:
            saved = json.loads(_SCHEDULE_PATH.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                for section in _VALID_SECTIONS:
                    if isinstance(saved.get(section), dict):
                        for k, v in saved[section].items():
                            if k in data[section]:
                                data[section][k] = v
        except Exception:  # noqa: BLE001
            pass
    return data


def _save_all(data: dict[str, Any]) -> None:
    _SCHEDULE_PATH.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, indent=2)
    fd, tmp_path = tempfile.mkstemp(prefix=".sched_", suffix=".tmp", dir=str(_SCHEDULE_PATH.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, _SCHEDULE_PATH)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def get_schedule(section: str) -> dict[str, Any]:
    _check_section(section)
    with _schedule_lock():
        return {key: value for key, value in _load_all()[section].items() if not key.startswith("_")}


def _parse_utc(value: str | None) -> datetime.datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=datetime.timezone.utc)
    return parsed.astimezone(datetime.timezone.utc)


def _next_run(config: dict[str, Any], after: datetime.datetime) -> datetime.datetime:
    after = after.astimezone(datetime.timezone.utc)
    if config["frequency"] == "interval":
        return after + datetime.timedelta(hours=int(config["interval_hours"]))

    scheduled = after.replace(hour=int(config["hour_utc"]), minute=0, second=0, microsecond=0)
    if config["frequency"] == "weekly":
        scheduled += datetime.timedelta(days=(-after.weekday()) % 7)
        if scheduled <= after:
            scheduled += datetime.timedelta(days=7)
        return scheduled

    if scheduled <= after:
        scheduled += datetime.timedelta(days=1)
    return scheduled


def _public_schedule(config: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in config.items() if not key.startswith("_")}


def claim_due_schedule(section: str, now: datetime.datetime | None = None) -> dict[str, Any] | None:
    """Claim and advance a due schedule before its work is queued."""
    _check_section(section)
    now = (now or datetime.datetime.now(datetime.timezone.utc)).astimezone(datetime.timezone.utc)
    with _schedule_lock():
        data = _load_all()
        config = data[section]
        if not config["enabled"]:
            return None

        next_run = _parse_utc(config.get("_next_run_at"))
        if next_run is None:
            previous_run = _parse_utc(config.get("last_run_at"))
            config["_next_run_at"] = _next_run(config, previous_run or now).isoformat()
            next_run = _parse_utc(config["_next_run_at"])
        if next_run is None or next_run > now:
            data[section] = config
            _save_all(data)
            return None

        config["last_run_at"] = now.isoformat()
        config["_next_run_at"] = _next_run(config, now).isoformat()
        data[section] = config
        _save_all(data)
        return _public_schedule(config)


def update_schedule(section: str, updates: dict[str, Any]) -> dict[str, Any]:
    _check_section(section)
    with _schedule_lock():
        data = _load_all()
        cur = data[section]
        cadence_changed = False
        for k, v in updates.items():
            # Never allow callers to forge last_run_at or inject unknown keys
            if v is None or k.startswith("_") or k == "last_run_at" or k not in cur:
                continue
            if k in ("enabled", "include_database", "include_metrics"):
                if not isinstance(v, bool):
                    raise ValueError(f"{k} must be a boolean")
                cadence_changed = cadence_changed or (k == "enabled" and cur[k] != v)
                cur[k] = v
            elif k == "frequency":
                if v not in _VALID_FREQUENCIES:
                    raise ValueError(f"frequency must be one of {_VALID_FREQUENCIES}")
                cadence_changed = cadence_changed or cur[k] != v
                cur[k] = v
            elif k == "baseline":
                if v not in _VALID_BASELINES:
                    raise ValueError(f"baseline must be one of {_VALID_BASELINES}")
                cur[k] = v
            elif k == "hour_utc":
                value = max(0, min(23, int(v)))
                cadence_changed = cadence_changed or cur[k] != value
                cur[k] = value
            elif k == "interval_hours":
                value = max(1, min(720, int(v)))
                cadence_changed = cadence_changed or cur[k] != value
                cur[k] = value
            elif k == "retention_days":
                cur[k] = max(1, min(365, int(v)))
        if cadence_changed:
            cur["_next_run_at"] = (
                _next_run(cur, datetime.datetime.now(datetime.timezone.utc)).isoformat() if cur["enabled"] else None
            )
        data[section] = cur
        _save_all(data)
        return _public_schedule(cur)


def mark_run(section: str) -> None:
    _check_section(section)
    with _schedule_lock():
        data = _load_all()
        now = datetime.datetime.now(datetime.timezone.utc)
        config = data[section]
        config["last_run_at"] = now.isoformat()
        config["_next_run_at"] = _next_run(config, now).isoformat() if config["enabled"] else None
        _save_all(data)
