"""Record whether a database backup includes VictoriaMetrics.

Revision ID: 0132
Revises: 0131
"""
import sqlalchemy as sa

from alembic import op

revision = "0132"
down_revision = "0131"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "backup_jobs",
        sa.Column("includes_metrics", sa.Boolean(), server_default=sa.false(), nullable=False),
    )


def downgrade() -> None:
    op.drop_column("backup_jobs", "includes_metrics")
