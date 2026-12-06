"""Share robots policies between workers by origin."""

from alembic import op

revision = "0013_robots_cache"
down_revision = "0012_task_scope"


def upgrade() -> None:
    op.execute("""
        CREATE TABLE robots_cache (
            origin text PRIMARY KEY,
            body bytea,
            fetched_at timestamptz NOT NULL,
            lifetime_s numeric NOT NULL CHECK (lifetime_s > 0)
        )
    """)


def downgrade() -> None:
    op.execute("DROP TABLE robots_cache")
