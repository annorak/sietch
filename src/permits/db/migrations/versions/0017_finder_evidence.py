"""Retain finder reports and validated Common Crawl responses across workers."""

from alembic import op

revision = "0017_finder_evidence"
down_revision = "0016_finder_budgets"


def upgrade() -> None:
    op.execute("ALTER TABLE tasks ADD COLUMN finder_report jsonb")
    op.execute("""
        CREATE TABLE finder_response_cache (
            request_key text PRIMARY KEY,
            fetch_id uuid NOT NULL,
            fetched_at timestamptz NOT NULL,
            final_url text NOT NULL,
            status_code int NOT NULL CHECK (status_code BETWEEN 200 AND 299 AND status_code <> 206),
            headers jsonb NOT NULL,
            sha256 text NOT NULL
        )
    """)
    op.execute("""
        CREATE TABLE finder_cache_uses (
            task_id bigint REFERENCES tasks(task_id),
            fetch_id uuid NOT NULL,
            fetched_at timestamptz NOT NULL,
            PRIMARY KEY (task_id, fetch_id)
        )
    """)


def downgrade() -> None:
    op.execute("DROP TABLE finder_cache_uses")
    op.execute("DROP TABLE finder_response_cache")
    op.execute("ALTER TABLE tasks DROP COLUMN finder_report")
