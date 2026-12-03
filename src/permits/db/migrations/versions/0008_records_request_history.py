"""Persist request contacts, approvals and receipt coverage."""

from alembic import op

revision = "0008_records_request_history"
down_revision = "0007_task_month_counts"


def upgrade() -> None:
    op.execute("""
        ALTER TABLE records_requests
            ADD COLUMN muckrock_submission_started_at timestamptz,
            ADD COLUMN approved_by text,
            ADD COLUMN appeal_deadline date,
            ALTER COLUMN next_followup_at SET DEFAULT (
                current_date + CASE extract(isodow FROM current_date)::int
                    WHEN 6 THEN 6 WHEN 7 THEN 5 ELSE 7 END
            ),
            DROP CONSTRAINT records_requests_filing_metadata,
            ADD CONSTRAINT records_requests_filing_metadata CHECK (
                status IN ('draft', 'closed') OR
                (law IS NOT NULL AND channel IS NOT NULL AND requester IS NOT NULL)
            );
        UPDATE records_requests SET next_followup_at = updated_at::date +
            CASE extract(isodow FROM updated_at::date)::int
                WHEN 6 THEN 6 WHEN 7 THEN 5 ELSE 7 END
            WHERE status = 'draft' AND next_followup_at IS NULL;
        CREATE TABLE records_request_events (
            event_id bigserial PRIMARY KEY,
            request_id bigint NOT NULL REFERENCES records_requests,
            kind text NOT NULL,
            operator text NOT NULL CHECK (btrim(operator) <> ''),
            note text NOT NULL,
            details jsonb NOT NULL DEFAULT '{}',
            created_at timestamptz NOT NULL DEFAULT now()
        );
        CREATE INDEX records_request_events_request ON records_request_events
            (request_id, event_id);
        CREATE TABLE records_request_receipts (
            receipt_id bigserial PRIMARY KEY,
            request_id bigint NOT NULL REFERENCES records_requests,
            permit_type text NOT NULL REFERENCES permit_types,
            covers_from date,
            covers_to date,
            complete boolean NOT NULL,
            CHECK ((covers_from IS NULL AND covers_to IS NULL) OR
                   (covers_from IS NOT NULL AND covers_to IS NOT NULL
                    AND covers_from <= covers_to))
        );
        CREATE INDEX records_request_receipts_request ON records_request_receipts
            (request_id, permit_type);
        CREATE INDEX records_requests_followup ON records_requests(next_followup_at)
            WHERE status <> 'closed';
    """)


def downgrade() -> None:
    # Preserve cancelled, never-filed drafts. Version 0007's constraint applies
    # to future writes but would reject these existing terminal rows.
    op.execute("""
        DROP INDEX records_requests_followup;
        DROP TABLE records_request_receipts, records_request_events;
        ALTER TABLE records_requests
            DROP CONSTRAINT records_requests_filing_metadata,
            ADD CONSTRAINT records_requests_filing_metadata CHECK (
                status = 'draft' OR
                (law IS NOT NULL AND channel IS NOT NULL AND requester IS NOT NULL)
            ) NOT VALID,
            DROP COLUMN muckrock_submission_started_at,
            DROP COLUMN approved_by,
            DROP COLUMN appeal_deadline,
            ALTER COLUMN next_followup_at DROP DEFAULT;
    """)
