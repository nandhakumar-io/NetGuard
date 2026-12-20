"""Lightweight persistent settings for Scheduled Drift Monitoring & Scheduled Backups.

Stored in data/maintenance_schedules.json so operators can toggle schedules and
adjust cadence (daily / weekly / interval hours) from the UI without requiring a
database migration or container restart.
"""
from __future__ import annotations

import datetime
import json
import os
import tempfile
import threading
from pathlib import Path
from typing import Any

from app.core.config import settings

_SCHEDULE_PATH = Path("data/backups/.maintenance_schedules.json")
_LOCK = threading.Lock()
_VALID_SECTIONS = ("drift", "backups")
_VALID_FREQUENCIES = ("daily", "weekly", "interval")
_VALID_BASELINES = ("previous_backup", "golden_config")


def _defaults() -> dict[str, Any]:
    return {
        "drift": {
            "enabled": True,
            "frequency": "daily",  # daily | interval | weekly
            "hour_utc": int(settings.DRIFT_SWEEP_HOUR_UTC),
            "interval_hours": 24,
            "baseline": "previous_backup",  # previous_backup | golden_config
            "last_run_at": None,
        },
        "backups": {
            "enabled": True,
            "frequency": "daily",  # daily | weekly | interval
            "hour_utc": 3,
            "interval_hours": 24,
            "include_database": False,
            "retention_days": 30,
            "last_run_at": None,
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
    with _LOCK:
        return dict(_load_all()[section])


def update_schedule(section: str, updates: dict[str, Any]) -> dict[str, Any]:
    _check_section(section)
    with _LOCK:
        data = _load_all()
        cur = data[section]
        for k, v in updates.items():
            # Never allow callers to forge last_run_at or inject unknown keys
            if v is None or k == "last_run_at" or k not in cur:
                continue
            if k in ("enabled", "include_database"):
                if not isinstance(v, bool):
                    raise ValueError(f"{k} must be a boolean")
                cur[k] = v
            elif k == "frequency":
                if v not in _VALID_FREQUENCIES:
                    raise ValueError(f"frequency must be one of {_VALID_FREQUENCIES}")
                cur[k] = v
            elif k == "baseline":
                if v not in _VALID_BASELINES:
                    raise ValueError(f"baseline must be one of {_VALID_BASELINES}")
                cur[k] = v
            elif k == "hour_utc":
                cur[k] = max(0, min(23, int(v)))
            elif k == "interval_hours":
                cur[k] = max(1, min(720, int(v)))
            elif k == "retention_days":
                cur[k] = max(1, min(365, int(v)))
        data[section] = cur
        _save_all(data)
        return dict(cur)


def mark_run(section: str) -> None:
    _check_section(section)
    with _LOCK:
        data = _load_all()
        data[section]["last_run_at"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
        _save_all(data)
