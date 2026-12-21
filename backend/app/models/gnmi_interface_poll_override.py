import uuid

from sqlalchemy import (
    Column,
    DateTime,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import UUID

from app.core.database import Base


class GnmiInterfacePollingOverride(Base):
    """Temporary per-interface gNMI counter sampling override."""

    __tablename__ = "gnmi_interface_poll_overrides"
    __table_args__ = (
        UniqueConstraint("device_id", "if_descr", name="uq_gnmi_interface_poll_device_if_descr"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    device_id = Column(UUID(as_uuid=True), ForeignKey("devices.id", ondelete="CASCADE"), nullable=False, index=True)
    if_descr = Column(String(128), nullable=False)
    sample_interval_ms = Column(Integer, nullable=False)
    expires_at = Column(DateTime(timezone=True), nullable=False, index=True)
    requested_by = Column(String, nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())
