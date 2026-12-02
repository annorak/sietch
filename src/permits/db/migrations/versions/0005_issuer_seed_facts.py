"""Record Phase 1 seed facts and retirement of generated cells."""

from alembic import op

revision = "0005_issuer_seed_facts"
down_revision = "0004_host_send_gate"


def upgrade() -> None:
    op.execute(
        "CREATE UNIQUE INDEX issuers_census_gov_id ON issuers (census_gov_id) "
        "WHERE census_gov_id IS NOT NULL"
    )
    op.execute(
        """
        CREATE TABLE issuer_bps (
            issuer_id text PRIMARY KEY REFERENCES issuers,
            seed_sha256 text NOT NULL CHECK (seed_sha256 ~ '^[0-9a-f]{64}$')
        )
        """
    )
    op.execute(
        """
        CREATE TABLE issuer_permit_types (
            issuer_id text NOT NULL REFERENCES issuers,
            permit_type text NOT NULL REFERENCES permit_types,
            seed_source text NOT NULL,
            PRIMARY KEY (issuer_id, permit_type, seed_source)
        )
        """
    )
    op.execute("ALTER TABLE cells ADD COLUMN retired_at timestamptz")


def downgrade() -> None:
    op.execute("ALTER TABLE cells DROP COLUMN retired_at")
    op.execute("DROP TABLE issuer_permit_types")
    op.execute("DROP TABLE issuer_bps")
    op.execute("DROP INDEX issuers_census_gov_id")
