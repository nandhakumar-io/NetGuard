"""Install-wide, database-backed Device Gateway settings."""

import uuid

from sqlalchemy import CheckConstraint, Column, DateTime, Integer, String, func
from sqlalchemy.dialects.postgresql import UUID

from app.core.database import Base

SETTINGS_ROW_ID = uuid.UUID("76b574db-6e22-4aeb-ae51-6ee43d1c95ac")
MAX_CONFIGURABLE_POLL_CONCURRENCY = 32


class DeviceGatewaySettings(Base):
    __tablename__ = "device_gateway_settings"
    __table_args__ = (
        CheckConstraint(
            f"max_concurrent_polls >= 1 AND max_concurrent_polls <= {MAX_CONFIGURABLE_POLL_CONCURRENCY}",
            name="ck_device_gateway_settings_poll_concurrency",
        ),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=lambda: SETTINGS_ROW_ID)
    max_concurrent_polls = Column(
        Integer,
        nullable=False,
        default=MAX_CONFIGURABLE_POLL_CONCURRENCY,
        server_default=str(MAX_CONFIGURABLE_POLL_CONCURRENCY),
    )
    updated_by = Column(String, nullable=True)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
