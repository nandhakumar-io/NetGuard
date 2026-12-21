import uuid

from sqlalchemy import Boolean, Column, DateTime, ForeignKey, String, Text, func
from sqlalchemy.dialects.postgresql import UUID

from app.core.database import Base


class AlertIgnoreRule(Base):
    __tablename__ = "alert_ignore_rules"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    device_id = Column(
        UUID(as_uuid=True),
        ForeignKey("devices.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    category = Column(String(128), nullable=False, index=True)
    interface_name = Column(String(128), nullable=True)
    reason = Column(Text, nullable=False)
    enabled = Column(Boolean, nullable=False, default=True, server_default="true", index=True)
    created_by = Column(String, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    disabled_by = Column(String, nullable=True)
    disabled_at = Column(DateTime(timezone=True), nullable=True)
