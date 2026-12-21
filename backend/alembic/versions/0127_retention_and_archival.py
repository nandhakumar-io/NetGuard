"""retention policies, archive jobs, compressed terminal recordings

Revision ID: 0127
Revises: 0126
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0127"
down_revision = "0126"
branch_labels = None
depends_on = None


def _ts(name, **kw):
    return sa.Column(name, sa.DateTime(timezone=True), nullable=True, **kw)


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    tables = set(inspector.get_table_names())

    if "retention_policies" not in tables:
        op.create_table(
            "retention_policies",
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
            sa.Column("kind", sa.String(), nullable=False, unique=True),
            sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("frequency", sa.String(), nullable=False, server_default="daily"),
            sa.Column("hour_utc", sa.Integer(), nullable=False, server_default="2"),
            sa.Column("interval_hours", sa.Integer(), nullable=False, server_default="24"),
            sa.Column("day_of_week", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("compression", sa.String(), nullable=False, server_default="gzip"),
            sa.Column("compress_local", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("compress_after_days", sa.Integer(), nullable=False, server_default="7"),
            sa.Column("archive_enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("destination_ids", sa.Text(), nullable=True),
            sa.Column("purge_enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("retention_days", sa.Integer(), nullable=False, server_default="90"),
            sa.Column("require_archive_before_purge", sa.Boolean(), nullable=False, server_default=sa.true()),
            _ts("last_exported_until"),
            _ts("last_run_at"),
            sa.Column("last_run_status", sa.String(), nullable=True),
            sa.Column("last_error", sa.Text(), nullable=True),
            sa.Column("updated_by", sa.String(), nullable=True),
            _ts("updated_at", server_default=sa.func.now()),
        )

    if "archive_jobs" not in tables:
        op.create_table(
            "archive_jobs",
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
            sa.Column("kind", sa.String(), nullable=False),
            sa.Column("status", sa.String(), nullable=False, server_default="running"),
            sa.Column("triggered_by", sa.String(), nullable=True),
            _ts("started_at", server_default=sa.func.now()),
            _ts("completed_at"),
            sa.Column("duration_seconds", sa.Integer(), nullable=True),
            sa.Column("compression", sa.String(), nullable=True),
            _ts("window_start"),
            _ts("window_end"),
            sa.Column("item_count", sa.BigInteger(), nullable=True),
            sa.Column("raw_bytes", sa.BigInteger(), nullable=True),
            sa.Column("size_bytes", sa.BigInteger(), nullable=True),
            sa.Column("compressed_count", sa.Integer(), nullable=True),
            sa.Column("purged_count", sa.Integer(), nullable=True),
            sa.Column("file_path", sa.String(), nullable=True),
            sa.Column("offsite_results", sa.Text(), nullable=True),
            sa.Column("error_message", sa.Text(), nullable=True),
        )
        op.create_index("ix_archive_jobs_kind", "archive_jobs", ["kind"])
        op.create_index("ix_archive_jobs_started_at", "archive_jobs", ["started_at"])

    existing = {c["name"] for c in inspector.get_columns("terminal_session_recordings")}
    for column in (
        sa.Column("compressed", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("compressed_bytes", sa.Integer(), nullable=True),
        _ts("archived_at"),
    ):
        if column.name not in existing:
            op.add_column("terminal_session_recordings", column)


def downgrade() -> None:
    for name in ("archived_at", "compressed_bytes", "compressed"):
        op.drop_column("terminal_session_recordings", name)
    op.drop_table("archive_jobs")
    op.drop_table("retention_policies")