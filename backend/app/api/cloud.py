"""Cloud Network Discovery, AWS Integration, and Telemetry Archival API."""
from __future__ import annotations

import datetime as _dt
import uuid

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import get_db
from app.core.deps import get_current_user, get_tenant_scope, require_roles
from app.models.device import Device, DeviceStatus, DeviceVendor
from app.models.flow_record import FlowRecord
from app.models.syslog_message import SyslogMessage
from app.models.user import User, UserRole
from app.schemas.device import DeviceRead
from app.services import (
    audit_service,
    aws_service,
    cloud_network_service,
    credential_service,
)

router = APIRouter(prefix="/cloud", tags=["cloud"])
_cloud_admin = require_roles(UserRole.NETWORK_ADMIN)


def _require_cloud_enabled() -> None:
    if not settings.CLOUD_FEATURES_ENABLED:
        raise HTTPException(
            status_code=404,
            detail="Cloud features are disabled. Set CLOUD_FEATURES_ENABLED=true to enable them.",
        )


class AwsDiscoverRequest(BaseModel):
    region: str | None = None
    include_ec2_appliances: bool = True


class AwsMultiRegionDiscoverRequest(BaseModel):
    regions: list[str] | None = None
    include_ec2_appliances: bool = True


class AwsImportRequest(BaseModel):
    region: str | None = None
    include_ec2_appliances: bool = True
    site: str | None = None


class MerakiDiscoverRequest(BaseModel):
    api_token: str = Field(..., min_length=1)
    network_id: str = Field(..., min_length=1)
    api_endpoint: str = cloud_network_service.MERAKI_DEFAULT_BASE


class MistDiscoverRequest(BaseModel):
    api_token: str = Field(..., min_length=1)
    site_id: str = Field(..., min_length=1)
    api_endpoint: str = cloud_network_service.MIST_DEFAULT_BASE


class TelemetryArchiveRequest(BaseModel):
    category: str = Field(default="flows", pattern="^(flows|syslog)$")
    older_than_days: int = Field(default=7, ge=1, le=365)
    bucket: str | None = None
    limit: int = Field(default=5000, ge=1, le=50000)


@router.get("/capabilities")
def get_cloud_capabilities(_user: User = Depends(get_current_user)):
    """Report which AWS and cloud-network capabilities are configured on this NetGuard instance."""
    return {
        "enabled": bool(settings.CLOUD_FEATURES_ENABLED),
        "aws_sdk_installed": aws_service.is_available(),
        "aws_region": settings.AWS_REGION,
        "secrets_manager_enabled": settings.AWS_SECRETS_MANAGER_ENABLED,
        "secrets_cache_ttl_seconds": settings.AWS_SECRETS_CACHE_TTL_SECONDS,
        "kms_configured": bool(settings.AWS_KMS_KEY_ID),
        "bedrock_configured": settings.RISK_ENGINE_LLM_PROVIDER == "bedrock" and bool(settings.AWS_BEDROCK_MODEL_ID),
        "bedrock_model_id": settings.AWS_BEDROCK_MODEL_ID,
        "eventbridge_configured": bool(settings.AWS_EVENTBRIDGE_BUS_NAME),
        "sns_configured": bool(settings.AWS_SNS_TOPIC_ARN),
        "s3_telemetry_bucket": settings.AWS_TELEMETRY_S3_BUCKET,
        "supported_cloud_vendors": ["aws", "meraki", "mist", "aruba", "ubiquiti"],
    }


@router.post("/aws/discover", dependencies=[Depends(_require_cloud_enabled)])
def discover_aws_network(
    body: AwsDiscoverRequest,
    _user: User = Depends(_cloud_admin),
):
    """Discover AWS VPCs, Transit Gateways, Site-to-Site VPNs, Network Firewalls, and EC2 appliances."""
    try:
        items = aws_service.discover_network_resources(
            region=body.region,
            include_ec2_appliances=body.include_ec2_appliances,
        )
        return {"region": body.region or settings.AWS_REGION, "count": len(items), "resources": items}
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"AWS discovery failed: {exc}") from exc


@router.post("/aws/discover-multi-region", dependencies=[Depends(_require_cloud_enabled)])
def discover_aws_network_multi_region(
    body: AwsMultiRegionDiscoverRequest,
    _user: User = Depends(_cloud_admin),
):
    """Concurrently discover AWS network resources across multiple AWS regions."""
    try:
        items = aws_service.discover_network_resources_multi_region(
            regions=body.regions,
            include_ec2_appliances=body.include_ec2_appliances,
        )
        return {"regions": body.regions or "all-enabled", "count": len(items), "resources": items}
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"AWS multi-region discovery failed: {exc}") from exc


@router.post("/aws/import", response_model=list[DeviceRead], dependencies=[Depends(_require_cloud_enabled)])
def import_aws_network(
    body: AwsImportRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(_cloud_admin),
    tenant_id: uuid.UUID | None = Depends(get_tenant_scope),
):
    """Discover AWS network resources and upsert them as managed NetGuard Devices."""
    try:
        items = aws_service.discover_network_resources(
            region=body.region,
            include_ec2_appliances=body.include_ec2_appliances,
        )
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"AWS discovery failed: {exc}") from exc

    # Preload matching devices in one query to avoid per-item N+1 SELECTs
    res_ids = [item["cloud_resource_id"] for item in items if item.get("cloud_resource_id")]
    hostnames = [item["hostname"] for item in items if item.get("hostname")]
    filters = []
    if res_ids:
        filters.append(Device.cloud_resource_id.in_(res_ids))
    if hostnames:
        filters.append(Device.hostname.in_(hostnames))
    by_res_id: dict[str, Device] = {}
    by_hostname: dict[str, Device] = {}
    if filters:
        for row in db.query(Device).filter(or_(*filters)).all():
            if row.cloud_resource_id:
                by_res_id[row.cloud_resource_id] = row
            if row.hostname:
                by_hostname[row.hostname] = row

    imported: list[Device] = []
    for item in items:
        res_id = item.get("cloud_resource_id")
        existing = (by_res_id.get(res_id) if res_id else None) or by_hostname.get(item["hostname"])

        vendor_str = (item.get("vendor") or "aws").lower()
        try:
            vendor_enum = DeviceVendor(vendor_str)
        except ValueError:
            vendor_enum = DeviceVendor.AWS

        if existing is None:
            existing = Device(
                id=uuid.uuid4(),
                tenant_id=tenant_id or current_user.tenant_id,
                hostname=item["hostname"],
                ip_address=item["ip_address"],
                vendor=vendor_enum,
                platform=item.get("platform"),
                device_type=item.get("device_type"),
                model=item.get("model"),
                site=body.site or f"aws-{item.get('cloud_region')}",
                status=DeviceStatus.ONLINE,
                supports_cloud_api=vendor_enum == DeviceVendor.AWS,
                supports_ssm=bool(item.get("supports_ssm", False)),
                cloud_provider="aws",
                cloud_region=item.get("cloud_region"),
                cloud_account_id=item.get("cloud_account_id"),
                cloud_resource_id=res_id,
            )
            db.add(existing)
            if res_id:
                by_res_id[res_id] = existing
            by_hostname[item["hostname"]] = existing
        else:
            existing.ip_address = item["ip_address"]
            existing.cloud_provider = "aws"
            existing.cloud_region = item.get("cloud_region")
            existing.cloud_account_id = item.get("cloud_account_id")
            existing.cloud_resource_id = res_id
            existing.supports_ssm = bool(item.get("supports_ssm", existing.supports_ssm))
        imported.append(existing)

    db.commit()
    for dev in imported:
        db.refresh(dev)

    audit_service.record_event(
        db,
        actor=current_user.email,
        tenant_id=current_user.tenant_id,
        action="AWS Network Import",
        result="Success",
        detail=f"Imported/updated {len(imported)} AWS network resources in {body.region or settings.AWS_REGION}",
    )
    return [DeviceRead.from_device(d) for d in imported]


@router.post("/meraki/discover", dependencies=[Depends(_require_cloud_enabled)])
def discover_meraki(body: MerakiDiscoverRequest, _user: User = Depends(_cloud_admin)):
    """Discover Cisco Meraki devices and wireless SSIDs for a Meraki network."""
    try:
        return cloud_network_service.discover_meraki_network(
            body.api_token, body.network_id, body.api_endpoint
        )
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Meraki discovery failed: {exc}") from exc


@router.post("/mist/discover", dependencies=[Depends(_require_cloud_enabled)])
def discover_mist(body: MistDiscoverRequest, _user: User = Depends(_cloud_admin)):
    """Discover Juniper Mist APs/switches and WLANs for a Mist site."""
    try:
        return cloud_network_service.discover_mist_site(
            body.api_token, body.site_id, body.api_endpoint
        )
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Mist discovery failed: {exc}") from exc


@router.post("/aws/archive-telemetry", dependencies=[Depends(_require_cloud_enabled)])
def archive_telemetry_to_s3(
    body: TelemetryArchiveRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(_cloud_admin),
):
    """Export aged flow or syslog records to S3 as partitioned gzipped JSONL for Athena."""
    cutoff = _dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(days=body.older_than_days)
    records: list[dict] = []
    if body.category == "flows":
        rows = (
            db.query(FlowRecord)
            .filter(FlowRecord.recorded_at < cutoff)
            .limit(body.limit)
            .all()
        )
        records = [
            {
                "id": str(r.id),
                "device_id": str(r.device_id) if r.device_id else None,
                "exporter_ip": r.exporter_ip,
                "src_ip": r.src_ip,
                "dst_ip": r.dst_ip,
                "src_port": r.src_port,
                "dst_port": r.dst_port,
                "protocol": r.protocol,
                "bytes": r.bytes_count,
                "packets": r.packets_count,
                "recorded_at": r.recorded_at.isoformat() if r.recorded_at else None,
            }
            for r in rows
        ]
    else:
        rows = (
            db.query(SyslogMessage)
            .filter(SyslogMessage.received_at < cutoff)
            .limit(body.limit)
            .all()
        )
        records = [
            {
                "id": str(r.id),
                "device_id": str(r.device_id) if r.device_id else None,
                "source_ip": r.source_ip,
                "severity": r.severity,
                "facility": r.facility,
                "message": r.message,
                "received_at": r.received_at.isoformat() if r.received_at else None,
            }
            for r in rows
        ]

    if not records:
        return {"archived": 0, "s3_uri": None}

    try:
        uri = aws_service.archive_records_to_s3(records, body.category, bucket=body.bucket)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"S3 archive failed: {exc}") from exc

    audit_service.record_event(
        db,
        actor=current_user.email,
        tenant_id=current_user.tenant_id,
        action="AWS S3 Telemetry Archive",
        result="Success",
        detail=f"Archived {len(records)} {body.category} records to {uri}",
    )
    return {"archived": len(records), "s3_uri": uri}


@router.post("/health/poll-batch", dependencies=[Depends(_require_cloud_enabled)])
def poll_cloud_health_batch(
    db: Session = Depends(get_db),
    _user: User = Depends(_cloud_admin),
    tenant_id: uuid.UUID | None = Depends(get_tenant_scope),
):
    """Run concurrent health checks across all cloud-API / AWS devices in scope."""
    q = db.query(Device).filter(Device.supports_cloud_api.is_(True))
    if tenant_id is not None:
        q = q.filter(Device.tenant_id == tenant_id)
    devices = q.all()
    if not devices:
        return {"count": 0, "results": []}

    tokens = {dev.id: credential_service.get_api_token(dev) for dev in devices}
    results = cloud_network_service.poll_cloud_devices_batch(
        devices,
        lambda d: tokens.get(d.id),
        max_workers=int(getattr(settings, "CLOUD_DISCOVERY_MAX_WORKERS", 6)),
    )
    return {"count": len(results), "results": results}

