"""temporary per-interface gNMI polling overrides

Revision ID: 0128
Revises: 0127
"""
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0128"
down_revision = "0127"
branch_labels = None
depends_on = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if "gnmi_interface_poll_overrides" not in inspector.get_table_names():
        op.create_table(
            "gnmi_interface_poll_overrides",
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
            sa.Column(
                "device_id",
                postgresql.UUID(as_uuid=True),
                sa.ForeignKey("devices.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("if_descr", sa.String(length=128), nullable=False),
            sa.Column("sample_interval_ms", sa.Integer(), nullable=False),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("requested_by", sa.String(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint("device_id", "if_descr", name="uq_gnmi_interface_poll_device_if_descr"),
        )
    existing_indexes = {index["name"] for index in inspector.get_indexes("gnmi_interface_poll_overrides")}
    if "ix_gnmi_interface_poll_overrides_device_id" not in existing_indexes:
        op.create_index(
            "ix_gnmi_interface_poll_overrides_device_id",
            "gnmi_interface_poll_overrides",
            ["device_id"],
        )
    if "ix_gnmi_interface_poll_overrides_expires_at" not in existing_indexes:
        op.create_index(
            "ix_gnmi_interface_poll_overrides_expires_at",
            "gnmi_interface_poll_overrides",
            ["expires_at"],
        )


def downgrade() -> None:
    op.drop_index("ix_gnmi_interface_poll_overrides_expires_at", table_name="gnmi_interface_poll_overrides")
    op.drop_index("ix_gnmi_interface_poll_overrides_device_id", table_name="gnmi_interface_poll_overrides")
    op.drop_table("gnmi_interface_poll_overrides")
