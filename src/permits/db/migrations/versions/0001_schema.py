"""Create the permit backfill tables."""

from pathlib import Path

from alembic import op

revision = "0001_schema"
down_revision = None


def upgrade() -> None:
    sql = Path(__file__).with_suffix(".sql").read_text(encoding="utf-8")
    op.execute(sql, execution_options={"no_parameters": True})


def downgrade() -> None:
    op.execute(
        """
        DROP TABLE completeness_checks, records_requests, fetch_staging, hosts, tasks,
                   source_cells, sources, candidates, cells, permit_types, issuers
        """
    )
    op.execute(
        "DROP TYPE request_status, task_status, source_status, cell_status, issuer_level"
    )
