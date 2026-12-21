import datetime
import uuid
from typing import Literal

from pydantic import BaseModel


class FlowRecordRead(BaseModel):
    id: uuid.UUID
    exporter_ip: str
    src_ip: str
    dst_ip: str
    src_port: int | None
    dst_port: int | None
    protocol: str
    bytes: int
    packets: int
    sampling_rate: int
    flow_start: datetime.datetime | None
    flow_end: datetime.datetime | None
    received_at: datetime.datetime


class InterfaceFlowRecordRead(FlowRecordRead):
    input_snmp_if: int | None
    output_snmp_if: int | None
    direction: Literal["inbound", "outbound", "both"]


class TopTalker(BaseModel):
    ip_address: str
    bytes: int
    packets: int


class TopConversation(BaseModel):
    src_ip: str
    dst_ip: str
    protocol: str
    bytes: int
    packets: int


class ProtocolShare(BaseModel):
    protocol: str
    bytes: int
    pct: float


class BandwidthPoint(BaseModel):
    timestamp: str
    bytes_per_sec: float


class FlowExporter(BaseModel):
    exporter_ip: str
    flow_version: str
    hostname: str | None
    last_seen: str | None
    flow_count: int


class TopPort(BaseModel):
    port: int | None
    service: str
    protocol: str
    bytes: int
    packets: int
    distinct_hosts: int
    pct: float


class BandwidthAnomaly(BaseModel):
    ip_address: str
    recent_bytes: int
    expected_bytes: int
    multiplier: float
    detected_at: str


class TrafficSummary(BaseModel):
    window_minutes: int
    top_talkers: list[TopTalker]
    top_conversations: list[TopConversation]
    protocol_breakdown: list[ProtocolShare]
    bandwidth_timeseries: list[BandwidthPoint]
    exporters: list[FlowExporter]
    top_ports: list[TopPort]
    anomalies: list[BandwidthAnomaly]
