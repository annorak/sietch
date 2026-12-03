"""Run Tier 1 completeness checks on demand."""

import json
from dataclasses import asdict
from typing import Annotated

import psycopg
import typer

from permits.checks.tier1 import run_tier1

checks_app = typer.Typer(no_args_is_help=True)


@checks_app.callback()
def checks() -> None:
    """Inspect the evidence that a source is complete."""


@checks_app.command("run")
def run(
    ctx: typer.Context,
    source: Annotated[str | None, typer.Option(help="Check one source ID.")] = None,
    tier: Annotated[
        int, typer.Option(min=1, max=1, help="Run the four Tier 1 checks.")
    ] = 1,
) -> None:
    """Record evidence for each source and exit nonzero if any check fails."""
    settings = ctx.obj
    passed = True
    with psycopg.connect(
        settings.database_url.get_secret_value(), autocommit=True, connect_timeout=10
    ) as db:
        sources = db.execute(
            "SELECT source_id FROM sources WHERE issuer_id IS NOT NULL "
            "AND (%(id)s::text IS NULL OR source_id=%(id)s) ORDER BY source_id",
            {"id": source},
        ).fetchall()
        if source is not None and not sources:
            raise typer.BadParameter(
                f"Unknown permit source {source}", param_hint="--source"
            )
        for (source_id,) in sources:
            checks = run_tier1(
                db,
                source_id,
                empty_month_neighbor_threshold=settings.empty_month_neighbor_threshold,
            )
            typer.echo(
                json.dumps(
                    {
                        "source_id": source_id,
                        "tier": tier,
                        "checks": [asdict(c) for c in checks],
                    }
                )
            )
            passed = passed and all(c.passed for c in checks)
    if not passed:
        raise typer.Exit(1)
