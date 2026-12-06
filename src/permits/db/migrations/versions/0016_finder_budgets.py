"""Snapshot finder budgets and reserve each physical send before dispatch."""

from alembic import op

revision = "0016_finder_budgets"
down_revision = "0015_task_reconciliation"


def upgrade() -> None:
    op.execute("ALTER TABLE tasks ADD COLUMN finder_run_id uuid")
    op.execute("""
        CREATE TABLE finder_budgets (
            run_id uuid NOT NULL,
            finder text NOT NULL,
            request_limit bigint NOT NULL CHECK (request_limit >= 0),
            dollar_limit numeric NOT NULL CHECK (dollar_limit >= 0 AND dollar_limit < 'Infinity'),
            dollars_per_request numeric NOT NULL
                CHECK (dollars_per_request >= 0 AND dollars_per_request < 'Infinity'),
            requests_used bigint NOT NULL DEFAULT 0 CHECK (requests_used BETWEEN 0 AND request_limit),
            dollars_used numeric NOT NULL DEFAULT 0 CHECK (dollars_used BETWEEN 0 AND dollar_limit),
            PRIMARY KEY (run_id, finder)
        )
    """)
    op.execute("""
        CREATE TABLE finder_send_reservations (
            run_id uuid NOT NULL,
            finder text NOT NULL,
            reservation_id uuid NOT NULL,
            PRIMARY KEY (run_id, finder, reservation_id),
            FOREIGN KEY (run_id, finder) REFERENCES finder_budgets (run_id, finder)
        )
    """)


def downgrade() -> None:
    op.execute("DROP TABLE finder_send_reservations")
    op.execute("DROP TABLE finder_budgets")
    op.execute("ALTER TABLE tasks DROP COLUMN finder_run_id")
