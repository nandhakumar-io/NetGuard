import uuid

from sqlalchemy import Boolean, Column, DateTime, Integer, String, Text, func
from sqlalchemy.dialects.postgresql import UUID

from app.core.database import Base


class RetentionPolicy(Base):
    """One row per data kind ("device_metrics" | "terminal_recordings"):
    retention, compression, off-site and schedule settings. See
    app.services.retention_archive_service.
    """

    __tablename__ = "retention_policies"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    kind = Column(String, nullable=False, unique=True)

    enabled = Column(Boolean, nullable=False, default=False)
    frequency = Column(String, nullable=False, default="daily")  # "daily" | "weekly" | "interval"
    hour_utc = Column(Integer, nullable=False, default=2)
    interval_hours = Column(Integer, nullable=False, default=24)
    day_of_week = Column(Integer, nullable=False, default=0)  # 0 = Monday

    compression = Column(String, nullable=False, default="gzip")  # "gzip" | "zip"
    compress_local = Column(Boolean, nullable=False, default=True)
    compress_after_days = Column(Integer, nullable=False, default=7)

    archive_enabled = Column(Boolean, nullable=False, default=False)  # push off-site
    destination_ids = Column(Text, nullable=True)  # JSON list; NULL = every enabled destination

    purge_enabled = Column(Boolean, nullable=False, default=False)
    retention_days = Column(Integer, nullable=False, default=90)
    require_archive_before_purge = Column(Boolean, nullable=False, default=True)

    last_exported_until = Column(DateTime(timezone=True), nullable=True)  # device_metrics watermark
    last_run_at = Column(DateTime(timezone=True), nullable=True)
    last_run_status = Column(String, nullable=True)
    last_error = Column(Text, nullable=True)

    updated_by = Column(String, nullable=True)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())