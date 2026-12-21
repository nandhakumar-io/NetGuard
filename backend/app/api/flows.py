"""Traffic Analysis API -- NetFlow/sFlow/IPFIX-derived top talkers, top
conversations, protocol breakdown, bandwidth-over-time, and exporter
status. See app.services.flow_service for ingestion + query logic.

Known limitation: for NetFlow v9 / IPFIX exporters, only common standard
fields (addresses, ports, protocol, bytes/packets, AS numbers,
interfaces, timestamps) are decoded -- vendor-specific extension fields
are skipped, so an exporter that leans heavily on vendor extensions
still shows correct basic 5-tuple/byte-count data here, just nothing
beyond that. See app.services.flow_service's module docstring for
detail.
"""
import uuid
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app.core import vm_client
from app.core.database import get_db
from app.core.deps import get_current_user, get_tenant_scope
from app.models.device import Device
from app.models.user import User
from app.schemas.flow import (
    BandwidthAnomaly,
    BandwidthPoint,
    FlowExporter,
    FlowRecordRead,
    InterfaceFlowRecordRead,
    ProtocolShare,
    TopConversation,
    TopPort,
    TopTalker,
    TrafficSummary,
)
from app.services import flow_service

router = APIRouter(prefix="/flows", tags=["traffic-analysis"])


@router.get("/records", response_model=list[FlowRecordRead])
def get_link_flow_records(
    source_ip: str = Query(..., min_length=2, max_length=45),
    target_ip: str = Query(..., min_length=2, max_length=45),
    minutes: int = Query(15, ge=1, le=1440),
    limit: int = Query(100, ge=1, le=500),
    protocol: str | None = Query(None, max_length=16),
    port: int | None = Query(None, ge=1, le=65535),
    db: Session = Depends(get_db),
    _user: User = Depends(get_current_user),
):
    """Recent NetFlow/IPFIX/sFlow summaries for traffic between link endpoints.

    These are exporter-reported flow records, not raw packet payloads.
    """
    try:
        return flow_service.link_flow_records(
            db,
            source_ip=source_ip,
            target_ip=target_ip,
            minutes=minutes,
            limit=limit,
            protocol=protocol,
            port=port,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get(
    "/devices/{device_id}/interfaces/records",
    response_model=list[InterfaceFlowRecordRead],
)
def get_interface_flow_records(
    device_id: uuid.UUID,
    if_descr: str = Query(..., min_length=1, max_length=128),
    minutes: int = Query(15, ge=1, le=1440),
    limit: int = Query(200, ge=1, le=500),
    protocol: str | None = Query(None, max_length=16),
    port: int | None = Query(None, ge=1, le=65535),
    direction: Literal["all", "inbound", "outbound"] = Query("all"),
    db: Session = Depends(get_db),
    _user: User = Depends(get_current_user),
    tenant_id: uuid.UUID | None = Depends(get_tenant_scope),
):
    """Recent flow and sampled-packet summaries attributed to an interface.

    Requires NetFlow/IPFIX/sFlow export with input/output interface indexes;
    this is not a raw packet capture.
    """
    device_query = db.query(Device).filter(Device.id == device_id)
    if tenant_id is not None:
        device_query = device_query.filter(Device.tenant_id == tenant_id)
    device = device_query.first()
    if device is None:
        raise HTTPException(status_code=404, detail="Device not found")

    matching_indices = {
        int(row["if_index"])
        for row in vm_client.latest_interface_metrics(device.id)
        if row.get("if_descr") == if_descr and str(row.get("if_index", "")).isdigit()
    }
    try:
        return flow_service.interface_flow_records(
            db,
            device_id=device.id,
            interface_indices=matching_indices,
            minutes=minutes,
            limit=limit,
            protocol=protocol,
            port=port,
            direction=direction,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/top-talkers", response_model=list[TopTalker])
def get_top_talkers(
    minutes: int = Query(60, ge=1, le=10080),
    limit: int = Query(10, ge=1, le=50),
    db: Session = Depends(get_db),
    _user: User = Depends(get_current_user),
):
    return flow_service.top_talkers(db, minutes=minutes, limit=limit)


@router.get("/top-conversations", response_model=list[TopConversation])
def get_top_conversations(
    minutes: int = Query(60, ge=1, le=10080),
    limit: int = Query(10, ge=1, le=50),
    host: str | None = Query(None, description="Restrict to conversations involving this IP (drill-down from a talker)"),
    db: Session = Depends(get_db),
    _user: User = Depends(get_current_user),
):
    return flow_service.top_conversations(db, minutes=minutes, limit=limit, host=host)


@router.get("/top-ports", response_model=list[TopPort])
def get_top_ports(
    minutes: int = Query(60, ge=1, le=10080),
    limit: int = Query(10, ge=1, le=50),
    db: Session = Depends(get_db),
    _user: User = Depends(get_current_user),
):
    return flow_service.top_ports(db, minutes=minutes, limit=limit)


@router.get("/anomalies", response_model=list[BandwidthAnomaly])
def get_anomalies(
    recent_minutes: int = Query(15, ge=1, le=180),
    baseline_minutes: int = Query(360, ge=15, le=10080),
    db: Session = Depends(get_db),
    _user: User = Depends(get_current_user),
):
    """Hosts whose recent traffic rate is a spike against their own
    recent baseline. Same detector the dashboard's timeline pulls from
    (app.services.flow_service.detect_bandwidth_anomalies), exposed
    directly here so Traffic Analysis can show it without needing to
    remember to check the dashboard.
    """
    return flow_service.detect_bandwidth_anomalies(
        db, recent_minutes=recent_minutes, baseline_minutes=baseline_minutes
    )


@router.get("/protocol-breakdown", response_model=list[ProtocolShare])
def get_protocol_breakdown(
    minutes: int = Query(60, ge=1, le=10080),
    db: Session = Depends(get_db),
    _user: User = Depends(get_current_user),
):
    return flow_service.protocol_breakdown(db, minutes=minutes)


@router.get("/bandwidth-timeseries", response_model=list[BandwidthPoint])
def get_bandwidth_timeseries(
    minutes: int = Query(60, ge=1, le=10080),
    bucket_minutes: int = Query(5, ge=1, le=60),
    db: Session = Depends(get_db),
    _user: User = Depends(get_current_user),
):
    return flow_service.bandwidth_timeseries(db, minutes=minutes, bucket_minutes=bucket_minutes)


@router.get("/exporters", response_model=list[FlowExporter])
def get_exporters(
    minutes: int = Query(60, ge=1, le=10080),
    db: Session = Depends(get_db),
    _user: User = Depends(get_current_user),
):
    return flow_service.exporters(db, minutes=minutes)


@router.get("/summary", response_model=TrafficSummary)
def get_traffic_summary(
    minutes: int = Query(60, ge=1, le=10080),
    db: Session = Depends(get_db),
    _user: User = Depends(get_current_user),
):
    """Single call for the Traffic Analysis page's initial load -- avoids
    5 separate round trips before the page has anything to show.
    """
    return TrafficSummary(
        window_minutes=minutes,
        top_talkers=flow_service.top_talkers(db, minutes=minutes, limit=10),
        top_conversations=flow_service.top_conversations(db, minutes=minutes, limit=10),
        protocol_breakdown=flow_service.protocol_breakdown(db, minutes=minutes),
        bandwidth_timeseries=flow_service.bandwidth_timeseries(db, minutes=minutes),
        exporters=flow_service.exporters(db, minutes=minutes),
        top_ports=flow_service.top_ports(db, minutes=minutes, limit=10),
        anomalies=flow_service.detect_bandwidth_anomalies(db),
    )
