import enum
import uuid

from sqlalchemy import (
    JSON,
    Column,
    DateTime,
    Enum,
    ForeignKey,
    Integer,
    String,
    Text,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID

from app.core.database import Base


class DeploymentStatus(str, enum.Enum):
    QUEUED = "queued"
    IN_PROGRESS = "in_progress"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    ROLLED_BACK = "rolled_back"


class Deployment(Base):
    __tablename__ = "deployments"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    change_request_id = Column(UUID(as_uuid=True), ForeignKey("change_requests.id"), nullable=False)
    device_id = Column(UUID(as_uuid=True), ForeignKey("devices.id"), nullable=False)
    snapshot_id = Column(UUID(as_uuid=True), ForeignKey("config_snapshots.id"), nullable=True)

    protocol = Column(String, nullable=False, default="ssh")  # ssh | netconf | restconf | napalm
    status = Column(Enum(DeploymentStatus), nullable=False, default=DeploymentStatus.QUEUED)
    error_message = Column(Text, nullable=True)
    # Pre- vs. post-deployment operational state diff (BGP peers/prefixes, OSPF neighbors)
    op_state_diff = Column(JSON().with_variant(JSONB, "postgresql"), nullable=True)

    started_at = Column(DateTime(timezone=True), nullable=True)
    completed_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class HealthCheckResult(Base):
    __tablename__ = "health_check_results"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    deployment_id = Column(UUID(as_uuid=True), ForeignKey("deployments.id"), nullable=False)

    category = Column(String, nullable=False)  # infrastructure | routing | services | traffic
    check_name = Column(String, nullable=False)  # e.g. "ping", "bgp_neighbor", "dns"
    passed = Column(String, nullable=False)  # "true" / "false" (kept simple for SQLite/Postgres portability)
    detail = Column(Text, nullable=True)

    # Real-Time Health Monitoring (FR-9) actually polls the suite multiple
    # times over a configurable window (see app.services.health_monitor.
    # run_monitoring_window) rather than checking once -- these identify
    # which poll round a given result came from, so the monitoring history
    # for a deployment is reconstructable (round 1 at 0s, round 2 at 15s, ...).
    poll_round = Column(Integer, nullable=False, default=1, server_default="1")
    elapsed_seconds = Column(Integer, nullable=False, default=0, server_default="0")

    checked_at = Column(DateTime(timezone=True), server_default=func.now())


class DeploymentLog(Base):
    __tablename__ = "deployment_logs"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    deployment_id = Column(UUID(as_uuid=True), ForeignKey("deployments.id"), index=True, nullable=False)

    step = Column(String, nullable=False)  # e.g., 'PRE-FLIGHT', 'SNAPSHOT', 'DEPLOY', 'VERIFY', 'ROLLBACK', 'COMPLETE'
    level = Column(String, nullable=False, default="INFO")  # 'INFO', 'ERROR', 'WARN'
    message = Column(Text, nullable=False)

    timestamp = Column(DateTime(timezone=True), server_default=func.now(), index=True)
