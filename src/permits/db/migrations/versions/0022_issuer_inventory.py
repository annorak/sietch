"""Expose issuer counts independently of the generated cell checklist."""

from alembic import op

revision = "0022_issuer_inventory"
down_revision = "0021_recall_audits"


def upgrade() -> None:
    op.execute("""
        CREATE VIEW ops_monitor_issuers AS
        SELECT state_code::text AS state, count(*) AS issuers
        FROM issuers WHERE level <> 'federal'
        GROUP BY state_code
    """)


def downgrade() -> None:
    op.execute("DROP VIEW ops_monitor_issuers")
