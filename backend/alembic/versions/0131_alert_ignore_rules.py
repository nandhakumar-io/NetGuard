"""Add permanent, reversible device-scoped alert ignore rules.

Revision ID: 0131
Revises: 0130
"""
import sqlalchemy as sa

from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0131"
down_revision = "0130"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "alert_ignore_rules",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("device_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("category", sa.String(length=128), nullable=False),
        sa.Column("interface_name", sa.String(length=128), nullable=True),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("enabled", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.Column("created_by", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=True),
        sa.Column("disabled_by", sa.String(), nullable=True),
        sa.Column("disabled_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["device_id"], ["devices.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_alert_ignore_rules_device_id", "alert_ignore_rules", ["device_id"])
    op.create_index("ix_alert_ignore_rules_category", "alert_ignore_rules", ["category"])
    op.create_index("ix_alert_ignore_rules_enabled", "alert_ignore_rules", ["enabled"])
    op.add_column(
        "alerts",
        sa.Column("ignored_by_rule_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.create_foreign_key(
        "fk_alerts_ignored_by_rule_id_alert_ignore_rules",
        "alerts",
        "alert_ignore_rules",
        ["ignored_by_rule_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index("ix_alerts_ignored_by_rule_id", "alerts", ["ignored_by_rule_id"])


def downgrade() -> None:
    op.drop_index("ix_alerts_ignored_by_rule_id", table_name="alerts")
    op.drop_constraint("fk_alerts_ignored_by_rule_id_alert_ignore_rules", "alerts", type_="foreignkey")
    op.drop_column("alerts", "ignored_by_rule_id")
    op.drop_index("ix_alert_ignore_rules_enabled", table_name="alert_ignore_rules")
    op.drop_index("ix_alert_ignore_rules_category", table_name="alert_ignore_rules")
    op.drop_index("ix_alert_ignore_rules_device_id", table_name="alert_ignore_rules")
    op.drop_table("alert_ignore_rules")
