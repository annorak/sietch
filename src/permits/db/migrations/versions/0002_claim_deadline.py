"""Bound heartbeats by a fixed deadline for each claim."""

from alembic import op

revision = "0002_claim_deadline"
down_revision = "0001_schema"


def upgrade() -> None:
    op.execute("ALTER TABLE tasks ADD COLUMN claim_deadline timestamptz")
    op.execute("UPDATE tasks SET claim_deadline = lease_until WHERE status = 'running'")


def downgrade() -> None:
    op.execute("ALTER TABLE tasks DROP COLUMN claim_deadline")
