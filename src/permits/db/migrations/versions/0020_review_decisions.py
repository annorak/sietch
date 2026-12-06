"""Retain operator review receipts without replacing the native work records."""

from alembic import op

revision = "0020_review_decisions"
down_revision = "0019_discovery_episodes"


def upgrade() -> None:
    op.execute(
        "ALTER TABLE ops_source_events ADD COLUMN review_accepted boolean NOT NULL DEFAULT false"
    )
    op.execute(
        "ALTER TABLE tasks ADD COLUMN review_accepted boolean NOT NULL DEFAULT false"
    )
    op.execute("""
        CREATE TABLE review_decisions (
            decision_id bigserial PRIMARY KEY,
            kind text NOT NULL CHECK (kind IN ('candidate','source','dead_item','exhausted_cell')),
            subject_id text NOT NULL,
            revision text NOT NULL,
            owner_fingerprint text NOT NULL,
            action text NOT NULL,
            reviewer text NOT NULL CHECK (btrim(reviewer) <> ''),
            decided_at timestamptz NOT NULL DEFAULT statement_timestamp(),
            rationale text NOT NULL CHECK (btrim(rationale) <> ''),
            evidence_urls jsonb NOT NULL,
            time_spent_seconds integer NOT NULL CHECK (time_spent_seconds >= 0),
            correction jsonb NOT NULL,
            snapshot jsonb NOT NULL,
            UNIQUE (kind, subject_id, revision)
        )
    """)


def downgrade() -> None:
    op.execute("DROP TABLE review_decisions")
    op.execute("ALTER TABLE tasks DROP COLUMN review_accepted")
    op.execute("ALTER TABLE ops_source_events DROP COLUMN review_accepted")
