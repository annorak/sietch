"""Expose daily retained raw object totals from the last complete inventory."""

from alembic import op

revision = "0010_storage_daily"
down_revision = "0009_operations"


def upgrade() -> None:
    op.execute("""
        ALTER TABLE ops_reconciliations ADD COLUMN storage_daily jsonb;
        CREATE VIEW ops_storage_daily AS
        SELECT d.day, d.objects, d.bytes
        FROM (SELECT storage_daily FROM ops_reconciliations
              WHERE storage_daily IS NOT NULL ORDER BY checked_at DESC LIMIT 1) latest,
             jsonb_to_recordset(latest.storage_daily) AS d(day date, objects bigint, bytes bigint);
    """)


def downgrade() -> None:
    op.execute("""
        DROP VIEW ops_storage_daily;
        ALTER TABLE ops_reconciliations DROP COLUMN storage_daily;
    """)
