from typing import Literal

from pydantic import BaseModel, Field


class RetentionPolicyUpdate(BaseModel):
    """All fields optional; only the ones sent are changed."""

    enabled: bool | None = None
    frequency: Literal["daily", "weekly", "interval"] | None = None
    hour_utc: int | None = Field(default=None, ge=0, le=23)
    interval_hours: int | None = Field(default=None, ge=1, le=720)
    day_of_week: int | None = Field(default=None, ge=0, le=6)
    compression: Literal["gzip", "zip"] | None = None
    compress_local: bool | None = None
    compress_after_days: int | None = Field(default=None, ge=0, le=3650)
    archive_enabled: bool | None = None
    destination_ids: list[str] | None = None  # null/[] = every enabled destination
    purge_enabled: bool | None = None
    retention_days: int | None = Field(default=None, ge=1, le=3650)
    require_archive_before_purge: bool | None = None