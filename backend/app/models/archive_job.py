import uuid

from sqlalchemy import BigInteger, Column, DateTime, Integer, String, Text, func
from sqlalchemy.dialects.postgresql import UUID

from app.core.database import Base


class ArchiveJob(Base):
    """History of retention/archival runs -- see
    app.services.retention_archive_service.
    """

    __tablename__ = "archive_jobs"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    kind = Column(String, nullable=False, index=True)
    status = Column(String, nullable=False, default="running")  # "running" | "completed" | "failed"
    triggered_by = Column(String, nullable=True)

    started_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)
    completed_at = Column(DateTime(timezone=True), nullable=True)
    duration_seconds = Column(Integer, nullable=True)

    compression = Column(String, nullable=True)
    window_start = Column(DateTime(timezone=True), nullable=True)
    window_end = Column(DateTime(timezone=True), nullable=True)

    item_count = Column(BigInteger, nullable=True)  # metric samples or recordings
    raw_bytes = Column(BigInteger, nullable=True)
    size_bytes = Column(BigInteger, nullable=True)
    compressed_count = Column(Integer, nullable=True)
    purged_count = Column(Integer, nullable=True)

    file_path = Column(String, nullable=True)
    offsite_results = Column(Text, nullable=True)  # JSON
    error_message = Column(Text, nullable=True)