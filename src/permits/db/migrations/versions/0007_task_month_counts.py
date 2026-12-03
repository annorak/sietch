"""Retain validated monthly record counts after staging is committed."""

from alembic import op

revision = "0007_task_month_counts"
down_revision = "0006_bulk_file_validators"


def upgrade() -> None:
    op.execute("ALTER TABLE tasks ADD COLUMN month_counts jsonb")
    op.execute("CREATE INDEX tasks_source_status ON tasks (source_id, status)")


def downgrade() -> None:
    op.execute("DROP INDEX tasks_source_status")
    op.execute("ALTER TABLE tasks DROP COLUMN month_counts")
