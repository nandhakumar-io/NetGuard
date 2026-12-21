from app.core.database import Base  # noqa: F401
from app.models.alert import Alert, AlertSeverity, AlertSource  # noqa: F401
from app.models.alert_ignore_rule import AlertIgnoreRule  # noqa: F401
from app.models.alert_rule import (  # noqa: F401
    AlertRule,
    AlertRuleMetric,
    AlertRuleOperator,
)
from app.models.alert_runbook import AlertRunbook  # noqa: F401
from app.models.alert_snooze import AlertSnooze  # noqa: F401
from app.models.approval_chain import ChangeRequestApprovalStage  # noqa: F401
from app.models.approval_delegate import ApprovalDelegate  # noqa: F401
from app.models.archive_job import ArchiveJob  # noqa: F401
from app.models.audit_log import AuditLog  # noqa: F401
from app.models.backup_destination import BackupDestination  # noqa: F401
from app.models.backup_job import BackupJob  # noqa: F401
from app.models.blockchain_evidence import (  # noqa: F401
    AnchorStatus,
    BlockchainEvidence,
    EvidenceType,
)
from app.models.change_request import (  # noqa: F401
    ChangePriority,
    ChangeRequest,
    ChangeStatus,
)
from app.models.compliance_baseline import ComplianceBaseline  # noqa: F401
from app.models.config_drift import (  # noqa: F401
    ConfigDrift,
    DriftBaseline,
    DriftSeverity,
    DriftStatus,
)
from app.models.config_template import (  # noqa: F401
    ConfigTemplate,
    ConfigTemplateVersion,
)
from app.models.dashboard_preference import DashboardPreference  # noqa: F401
from app.models.deployment import (  # noqa: F401
    Deployment,
    DeploymentStatus,
    HealthCheckResult,
)
from app.models.device import (  # noqa: F401
    Device,
    DeviceLifecycleState,
    DeviceStatus,
    DeviceVendor,
    SnmpVersion,
)
from app.models.device_gateway_settings import DeviceGatewaySettings  # noqa: F401
from app.models.device_group import DeviceGroup  # noqa: F401
from app.models.device_metric import DeviceMetric  # noqa: F401
from app.models.device_status_history import DeviceStatusHistory  # noqa: F401
from app.models.discovered_neighbor import DiscoveredNeighbor  # noqa: F401
from app.models.escalation_policy import (  # noqa: F401
    EscalationChannel,
    EscalationPolicy,
    EscalationSeverityScope,
)
from app.models.firmware_upgrade import (  # noqa: F401
    FirmwareUpgrade,
    FirmwareUpgradeStatus,
)
from app.models.flow_record import FlowRecord  # noqa: F401
from app.models.git_repo_config import (  # noqa: F401
    GitRepoConfig,
    GitSyncDirection,
    GitSyncStatus,
)
from app.models.gnmi_interface_poll_override import (  # noqa: F401
    GnmiInterfacePollingOverride,
)
from app.models.golden_config import GoldenConfig  # noqa: F401
from app.models.health_color import HealthColor  # noqa: F401
from app.models.incident import Incident, IncidentTimelineEvent  # noqa: F401
from app.models.interface_alert_config import InterfaceAlertConfig  # noqa: F401
from app.models.interface_metric import InterfaceMetric  # noqa: F401
from app.models.interface_status import (  # noqa: F401
    InterfaceOperStatus,
    InterfaceStatus,
)
from app.models.jit_elevation import JitElevation, JitElevationStatus  # noqa: F401
from app.models.maintenance_window import (  # noqa: F401
    MaintenanceScope,
    MaintenanceWindow,
)
from app.models.network_discovery import (  # noqa: F401
    DiscoveredHost,
    DiscoveryIgnoreRule,
    DiscoveryScan,
    DiscoveryScanStatus,
    DiscoverySchedule,
)
from app.models.network_ops import (  # noqa: F401
    FhrpGroupState,
    MacAddressEntry,
    OpticalTransceiverReading,
    PoeSwitchStatus,
)
from app.models.notification import (  # noqa: F401
    Notification,
    NotificationEventType,
    NotificationSeverity,
)
from app.models.notification_settings import NotificationSettings  # noqa: F401
from app.models.on_call_schedule import (  # noqa: F401
    OnCallRotationType,
    OnCallSchedule,
)
from app.models.path_trace import (  # noqa: F401
    HopStatus,
    PathHop,
    PathTrace,
    PathTraceStatus,
)
from app.models.physical_location import PhysicalLocation  # noqa: F401
from app.models.protocol_operation import ProtocolName, ProtocolOperation  # noqa: F401
from app.models.push_subscription import (  # noqa: F401
    PushDeliveryAttempt,
    PushProvider,
    PushSubscription,
)
from app.models.recurring_maintenance_schedule import (  # noqa: F401
    RecurringMaintenanceSchedule,
)
from app.models.refresh_token import RefreshToken  # noqa: F401
from app.models.retention_policy import RetentionPolicy  # noqa: F401
from app.models.snapshot import ConfigSnapshot  # noqa: F401
from app.models.subnet import (  # noqa: F401
    IPAddressState,
    IPReservation,
    Subnet,
    SubnetScannedHost,
)
from app.models.syslog_destination import (  # noqa: F401
    SyslogDestination,
    SyslogProtocol,
)
from app.models.syslog_message import SyslogMessage, SyslogSeverity  # noqa: F401
from app.models.tenant import Tenant  # noqa: F401
from app.models.terminal_session_recording import TerminalSessionRecording  # noqa: F401
from app.models.topology_snapshot import TopologySnapshot  # noqa: F401
from app.models.user import User, UserRole  # noqa: F401
from app.models.webhook import WebhookEndpoint, WebhookType  # noqa: F401
