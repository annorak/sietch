"""Track sends abandoned before response headers arrive."""

from alembic import op

revision = "0004_host_send_gate"
down_revision = "0003_draft_request_metadata"


def upgrade() -> None:
    op.execute(
        "ALTER TABLE hosts ADD COLUMN request_in_flight boolean NOT NULL DEFAULT false"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE hosts DROP COLUMN request_in_flight")
