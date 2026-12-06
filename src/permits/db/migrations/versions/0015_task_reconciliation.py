"""Keep independent source and exclusion counts with the completed task."""

from alembic import op

revision = "0015_task_reconciliation"
down_revision = "0014_host_interval"


def upgrade() -> None:
    op.execute("ALTER TABLE tasks ADD COLUMN reconciliation jsonb")


def downgrade() -> None:
    op.execute("ALTER TABLE tasks DROP COLUMN reconciliation")
