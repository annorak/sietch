"""Isolate open null-date slices without rewriting terminal task history."""

from alembic import op

revision = "0023_undated_task_scope"
down_revision = "0022_issuer_inventory"


def upgrade() -> None:
    op.execute("""
        UPDATE tasks t SET scope='item' FROM sources s
        WHERE s.source_id=t.source_id AND s.platform IN ('socrata','arcgis')
          AND t.kind='undated' AND t.scope='source'
          AND t.status IN ('ready','running')
    """)


def downgrade() -> None:
    # Earlier queues already support item scope. Keep corrected failure boundaries.
    pass
