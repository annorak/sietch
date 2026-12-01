"""Allow filing metadata to be supplied when a draft request is filed."""

from alembic import op

revision = "0003_draft_request_metadata"
down_revision = "0002_claim_deadline"


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE records_requests
            ALTER COLUMN law DROP NOT NULL,
            ALTER COLUMN channel DROP NOT NULL,
            ALTER COLUMN requester DROP NOT NULL,
            ADD CONSTRAINT records_requests_filing_metadata CHECK (
                status = 'draft' OR
                (law IS NOT NULL AND channel IS NOT NULL AND requester IS NOT NULL)
            )
        """
    )


def downgrade() -> None:
    op.execute(
        """
        ALTER TABLE records_requests
            ALTER COLUMN law SET NOT NULL,
            ALTER COLUMN channel SET NOT NULL,
            ALTER COLUMN requester SET NOT NULL,
            DROP CONSTRAINT records_requests_filing_metadata
        """
    )
