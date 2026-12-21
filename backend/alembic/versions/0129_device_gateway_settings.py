"""Create runtime settings for Device Gateway SNMP polling

Revision ID: 0129
Revises: 0128
"""
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op
from migration_helpers import create_table_if_missing

revision = "0129"
down_revision = "0128"
branch_labels = None
depends_on = None


def upgrade() -> None:
    create_table_if_missing(
        "device_gateway_settings",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("max_concurrent_polls", sa.Integer(), nullable=False, server_default="32"),
        sa.Column("updated_by", sa.String(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.CheckConstraint(
            "max_concurrent_polls >= 1 AND max_concurrent_polls <= 32",
            name="ck_device_gateway_settings_poll_concurrency",
        ),
    )


def downgrade() -> None:
    op.drop_table("device_gateway_settings")
