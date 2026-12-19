"""Add FHRP/PoE/Optical DOM/MAC tracker tables, confirm_timer_minutes, and op_state_diff

Revision ID: 0126
Revises: 0125
Create Date: 2026-12-18
"""
from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op
from migration_helpers import (
    add_column_if_missing,
    create_index_if_missing,
    create_table_if_missing,
)

revision = "0126"
down_revision = "0125"
branch_labels = None
depends_on = None


def upgrade() -> None:
    add_column_if_missing(
        "change_requests",
        sa.Column("confirm_timer_minutes", sa.Integer(), nullable=True),
    )
    add_column_if_missing(
        "deployments",
        sa.Column(
            "op_state_diff",
            sa.JSON().with_variant(postgresql.JSONB, "postgresql"),
            nullable=True,
        ),
    )

    create_table_if_missing(
        "fhrp_group_states",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("tenants.id"), nullable=True),
        sa.Column("device_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("devices.id"), nullable=False),
        sa.Column("protocol", sa.String(16), nullable=False),
        sa.Column("if_index", sa.String(32), nullable=False),
        sa.Column("group_id", sa.String(32), nullable=False),
        sa.Column("state", sa.String(32), nullable=False),
        sa.Column("virtual_ip", sa.String(64), nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default="false"),
        sa.Column("polled_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    create_index_if_missing("ix_fhrp_group_states_device_id", "fhrp_group_states", ["device_id"])
    create_index_if_missing("ix_fhrp_group_states_virtual_ip", "fhrp_group_states", ["virtual_ip"])

    create_table_if_missing(
        "poe_switch_statuses",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("tenants.id"), nullable=True),
        sa.Column("device_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("devices.id"), nullable=False),
        sa.Column("pse_index", sa.String(32), nullable=False),
        sa.Column("consumption_mw", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("usage_threshold_percent", sa.Integer(), nullable=True),
        sa.Column("powered_port_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("polled_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    create_index_if_missing("ix_poe_switch_statuses_device_id", "poe_switch_statuses", ["device_id"])

    create_table_if_missing(
        "optical_transceiver_readings",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("tenants.id"), nullable=True),
        sa.Column("device_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("devices.id"), nullable=False),
        sa.Column("sensor_index", sa.String(64), nullable=False),
        sa.Column("interface_name", sa.String(128), nullable=False),
        sa.Column("tx_power_dbm", sa.Float(), nullable=True),
        sa.Column("rx_power_dbm", sa.Float(), nullable=True),
        sa.Column("temperature_c", sa.Float(), nullable=True),
        sa.Column("bias_ma", sa.Float(), nullable=True),
        sa.Column("voltage_v", sa.Float(), nullable=True),
        sa.Column("status", sa.String(16), nullable=False, server_default="ok"),
        sa.Column("polled_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    create_index_if_missing("ix_optical_transceiver_readings_device_id", "optical_transceiver_readings", ["device_id"])

    create_table_if_missing(
        "mac_address_entries",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("tenants.id"), nullable=True),
        sa.Column("device_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("devices.id"), nullable=False),
        sa.Column("mac_address", sa.String(32), nullable=False),
        sa.Column("ip_address", sa.String(64), nullable=True),
        sa.Column("vlan_id", sa.Integer(), nullable=True),
        sa.Column("if_index", sa.String(32), nullable=True),
        sa.Column("interface_name", sa.String(128), nullable=True),
        sa.Column("is_trunk", sa.Boolean(), nullable=False, server_default="false"),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    create_index_if_missing("ix_mac_address_entries_device_id", "mac_address_entries", ["device_id"])
    create_index_if_missing("ix_mac_address_entries_mac_address", "mac_address_entries", ["mac_address"])
    create_index_if_missing("ix_mac_address_entries_ip_address", "mac_address_entries", ["ip_address"])


def downgrade() -> None:
    pass
