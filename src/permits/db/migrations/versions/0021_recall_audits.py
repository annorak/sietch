"""Freeze manual recall samples and preserve their independent search findings."""

from alembic import op

revision = "0021_recall_audits"
down_revision = "0020_review_decisions"


def upgrade() -> None:
    op.execute("""
        CREATE TABLE recall_audits (
            audit_id uuid PRIMARY KEY,
            backfill_as_of date NOT NULL,
            drawn_at timestamptz NOT NULL DEFAULT statement_timestamp(),
            seed bigint NOT NULL,
            sampling_version text NOT NULL,
            population_size int NOT NULL CHECK (population_size >= 0)
        )
    """)
    op.execute("""
        CREATE TABLE recall_samples (
            audit_id uuid NOT NULL REFERENCES recall_audits,
            issuer_id text NOT NULL,
            permit_type text NOT NULL,
            snapshot jsonb NOT NULL,
            finding jsonb,
            PRIMARY KEY (audit_id, issuer_id, permit_type)
        )
    """)


def downgrade() -> None:
    op.execute("DROP TABLE recall_samples")
    op.execute("DROP TABLE recall_audits")
