"""Add modern vendors, Wi-Fi 6E/7 6GHz wireless fields, and cloud/AWS device columns

Revision ID: 0125
Revises: 0124
Create Date: 2026-12-15
"""
from __future__ import annotations

import sqlalchemy as sa

from alembic import op
from migration_helpers import add_column_if_missing, create_index_if_missing

revision = "0125"
down_revision = "0124"
branch_labels = None
depends_on = None

_NEW_VENDORS = ("meraki", "mist", "aws", "aruba", "ubiquiti", "fortinet", "paloalto")


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        with bind.engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            for vendor_val in _NEW_VENDORS:
                conn.execute(sa.text(f"ALTER TYPE devicevendor ADD VALUE IF NOT EXISTS '{vendor_val}'"))

    # Cloud-managed & AWS network device fields on devices
    add_column_if_missing("devices", sa.Column("supports_cloud_api", sa.Boolean(), nullable=False, server_default="false"))
    add_column_if_missing("devices", sa.Column("supports_ssm", sa.Boolean(), nullable=False, server_default="false"))
    add_column_if_missing("devices", sa.Column("cloud_provider", sa.String(), nullable=True))
    add_column_if_missing("devices", sa.Column("cloud_region", sa.String(), nullable=True))
    add_column_if_missing("devices", sa.Column("cloud_account_id", sa.String(), nullable=True))
    add_column_if_missing("devices", sa.Column("cloud_resource_id", sa.String(), nullable=True))
    add_column_if_missing("devices", sa.Column("api_endpoint", sa.String(), nullable=True))
    add_column_if_missing("devices", sa.Column("api_token_encrypted", sa.Text(), nullable=True))
    create_index_if_missing("ix_devices_cloud_provider", "devices", ["cloud_provider"])
    create_index_if_missing("ix_devices_cloud_resource_id", "devices", ["cloud_resource_id"])

    # Wi-Fi 6E/7 6GHz & cloud controller AP metadata on wireless_aps
    add_column_if_missing("wireless_aps", sa.Column("band_6g_clients", sa.Integer(), nullable=True))
    add_column_if_missing("wireless_aps", sa.Column("channel_6g", sa.Integer(), nullable=True))
    add_column_if_missing("wireless_aps", sa.Column("tx_power_6g", sa.Integer(), nullable=True))
    add_column_if_missing("wireless_aps", sa.Column("noise_6g", sa.Integer(), nullable=True))
    add_column_if_missing("wireless_aps", sa.Column("channel_util_6g", sa.Integer(), nullable=True))
    add_column_if_missing("wireless_aps", sa.Column("rf_profile", sa.String(), nullable=True))
    add_column_if_missing("wireless_aps", sa.Column("external_id", sa.String(), nullable=True))


def downgrade() -> None:
    pass
