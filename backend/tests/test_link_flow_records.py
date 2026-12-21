import datetime
import uuid

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.database import Base
from app.models.flow_record import FlowProtocolVersion, FlowRecord
from app.services.flow_service import interface_flow_records, link_flow_records


@pytest.fixture
def db_session():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    session = sessionmaker(bind=engine)()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def _flow(
    src_ip,
    dst_ip,
    *,
    protocol,
    src_port,
    dst_port,
    received_at,
    device_id=None,
    input_snmp_if=None,
    output_snmp_if=None,
):
    return FlowRecord(
        device_id=device_id,
        exporter_ip="10.0.0.254",
        flow_version=FlowProtocolVersion.NETFLOW_V5,
        src_ip=src_ip,
        dst_ip=dst_ip,
        src_port=src_port,
        dst_port=dst_port,
        ip_protocol=protocol,
        bytes=1200,
        packets=12,
        input_snmp_if=input_snmp_if,
        output_snmp_if=output_snmp_if,
        received_at=received_at,
    )


def test_link_flow_records_filters_both_directions_protocol_port_and_window(db_session):
    now = datetime.datetime.now(datetime.timezone.utc)
    endpoint_a, endpoint_b = "10.1.0.1", "10.1.0.2"
    forward = _flow(endpoint_a, endpoint_b, protocol=6, src_port=51000, dst_port=443, received_at=now)
    reverse = _flow(endpoint_b, endpoint_a, protocol=6, src_port=443, dst_port=51000, received_at=now)
    other_protocol = _flow(endpoint_a, endpoint_b, protocol=17, src_port=51001, dst_port=53, received_at=now)
    unrelated = _flow(endpoint_a, "10.1.0.3", protocol=6, src_port=51002, dst_port=443, received_at=now)
    expired = _flow(
        endpoint_a,
        endpoint_b,
        protocol=6,
        src_port=51003,
        dst_port=443,
        received_at=now - datetime.timedelta(hours=2),
    )
    db_session.add_all([forward, reverse, other_protocol, unrelated, expired])
    db_session.commit()

    records = link_flow_records(db_session, source_ip=endpoint_a, target_ip=endpoint_b, minutes=60)
    assert {record["id"] for record in records} == {forward.id, reverse.id, other_protocol.id}

    filtered = link_flow_records(
        db_session,
        source_ip=endpoint_a,
        target_ip=endpoint_b,
        minutes=60,
        protocol="TCP",
        port=443,
    )
    assert {record["id"] for record in filtered} == {forward.id, reverse.id}


def test_link_flow_records_rejects_unknown_protocol(db_session):
    with pytest.raises(ValueError, match="Unsupported protocol filter"):
        link_flow_records(
            db_session,
            source_ip="10.1.0.1",
            target_ip="10.1.0.2",
            protocol="bogus",
        )


def test_interface_flow_records_filters_by_device_interface_direction_and_protocol(db_session):
    now = datetime.datetime.now(datetime.timezone.utc)
    device_id = uuid.uuid4()
    inbound = _flow(
        "10.1.0.1",
        "10.1.0.2",
        protocol=6,
        src_port=51000,
        dst_port=443,
        received_at=now,
        device_id=device_id,
        input_snmp_if=5,
        output_snmp_if=9,
    )
    outbound = _flow(
        "10.1.0.3",
        "10.1.0.4",
        protocol=17,
        src_port=53000,
        dst_port=53,
        received_at=now,
        device_id=device_id,
        input_snmp_if=8,
        output_snmp_if=5,
    )
    other_device = _flow(
        "10.1.0.5",
        "10.1.0.6",
        protocol=6,
        src_port=51001,
        dst_port=443,
        received_at=now,
        device_id=uuid.uuid4(),
        input_snmp_if=5,
    )
    db_session.add_all([inbound, outbound, other_device])
    db_session.commit()

    records = interface_flow_records(
        db_session,
        device_id=device_id,
        interface_indices={5},
    )
    assert {record["id"] for record in records} == {inbound.id, outbound.id}
    assert {record["direction"] for record in records} == {"inbound", "outbound"}

    filtered = interface_flow_records(
        db_session,
        device_id=device_id,
        interface_indices={5},
        direction="inbound",
        protocol="TCP",
        port=443,
    )
    assert [record["id"] for record in filtered] == [inbound.id]


def test_interface_flow_records_without_numeric_ifindex_returns_empty(db_session):
    assert interface_flow_records(
        db_session,
        device_id=uuid.uuid4(),
        interface_indices=set(),
    ) == []
