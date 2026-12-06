"""Reserve provider-specific upper prices against run and UTC-day limits."""

from alembic import op

revision = "0018_f5"
down_revision = "0017_finder_evidence"


def upgrade() -> None:
    op.execute("""
        ALTER TABLE finder_budgets ADD COLUMN daily_dollar_limit numeric
            CHECK (daily_dollar_limit >= 0 AND daily_dollar_limit < 'Infinity')
    """)
    op.execute("""
        ALTER TABLE finder_budgets ADD CONSTRAINT f5_requires_daily_cap
            CHECK (finder <> 'finder-search-llm' OR daily_dollar_limit IS NOT NULL)
    """)
    op.execute("""
        CREATE TABLE finder_daily_spend (
            finder text NOT NULL,
            day date NOT NULL,
            dollar_limit numeric NOT NULL CHECK (dollar_limit >= 0 AND dollar_limit < 'Infinity'),
            dollars_used numeric NOT NULL DEFAULT 0 CHECK (dollars_used BETWEEN 0 AND dollar_limit),
            PRIMARY KEY (finder, day)
        )
    """)


def downgrade() -> None:
    op.execute("DROP TABLE finder_daily_spend")
    op.execute("ALTER TABLE finder_budgets DROP CONSTRAINT f5_requires_daily_cap")
    op.execute("ALTER TABLE finder_budgets DROP COLUMN daily_dollar_limit")
