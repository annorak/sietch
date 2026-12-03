"""Keep bulk file validators after the committer drains staging."""

from alembic import op

revision = "0006_bulk_file_validators"
down_revision = "0005_issuer_seed_facts"


def upgrade() -> None:
    op.execute("""
        CREATE TABLE bulk_file_validators (
            source_id text NOT NULL REFERENCES sources,
            url text NOT NULL,
            final_url text NOT NULL,
            etag text,
            last_modified text,
            file_format text NOT NULL,
            connector_version text NOT NULL,
            PRIMARY KEY (source_id, url)
        )
    """)


def downgrade() -> None:
    op.execute("DROP TABLE bulk_file_validators")
