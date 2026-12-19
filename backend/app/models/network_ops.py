"""Persisted Day-2 NOC & L1/L2 telemetry tables.

Covers:
  - FhrpGroupState: HSRP / VRRP / GLBP group state per device for
    fleet-wide split-brain and missing-standby detection.
  - PoeSwitchStatus: POWER-ETHERNET-MIB PSE consumption & threshold rows.
  - OpticalTransceiverReading: SFP/QSFP DOM Rx/Tx dBm, temperature, bias.
  - MacAddressEntry: BRIDGE-MIB/Q-BRIDGE-MIB MAC table correlated with ARP
    and LLDP/CDP trunk detection for instant IP/MAC end-host tracking.
"""
import uuid

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    func,
)
from sqlalchemy.dialects.postgresql import UUID

from app.core.database import Base


class FhrpGroupState(Base):
    __tablename__ = "fhrp_group_states"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=True, index=True)
    device_id = Column(UUID(as_uuid=True), ForeignKey("devices.id"), nullable=False, index=True)

    protocol = Column(String(16), nullable=False)  # hsrp | vrrp | glbp
    if_index = Column(String(32), nullable=False)
    group_id = Column(String(32), nullable=False)
    state = Column(String(32), nullable=False)
    virtual_ip = Column(String(64), nullable=True, index=True)
    is_active = Column(Boolean, nullable=False, default=False, server_default="false")

    polled_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)


class PoeSwitchStatus(Base):
    __tablename__ = "poe_switch_statuses"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=True, index=True)
    device_id = Column(UUID(as_uuid=True), ForeignKey("devices.id"), nullable=False, index=True)

    pse_index = Column(String(32), nullable=False)
    consumption_mw = Column(Integer, nullable=False, default=0)
    usage_threshold_percent = Column(Integer, nullable=True)
    powered_port_count = Column(Integer, nullable=False, default=0)

    polled_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)


class OpticalTransceiverReading(Base):
    __tablename__ = "optical_transceiver_readings"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=True, index=True)
    device_id = Column(UUID(as_uuid=True), ForeignKey("devices.id"), nullable=False, index=True)

    sensor_index = Column(String(64), nullable=False)
    interface_name = Column(String(128), nullable=False)
    tx_power_dbm = Column(Float, nullable=True)
    rx_power_dbm = Column(Float, nullable=True)
    temperature_c = Column(Float, nullable=True)
    bias_ma = Column(Float, nullable=True)
    voltage_v = Column(Float, nullable=True)
    status = Column(String(16), nullable=False, default="ok")  # ok | warning | critical

    polled_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)


class MacAddressEntry(Base):
    __tablename__ = "mac_address_entries"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=True, index=True)
    device_id = Column(UUID(as_uuid=True), ForeignKey("devices.id"), nullable=False, index=True)

    mac_address = Column(String(32), nullable=False, index=True)
    ip_address = Column(String(64), nullable=True, index=True)
    vlan_id = Column(Integer, nullable=True)
    if_index = Column(String(32), nullable=True)
    interface_name = Column(String(128), nullable=True)
    is_trunk = Column(Boolean, nullable=False, default=False, server_default="false")

    last_seen_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)
