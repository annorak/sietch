"""Run source completeness checks on demand."""

import json
from dataclasses import asdict
from pathlib import Path
from typing import Annotated

import psycopg
import typer

from permits.checks.tier1 import run_tier1
from permits.checks.tier2 import load_bps_seed, run_tier2

checks_app = typer.Typer(no_args_is_help=True)


@checks_app.callback()
def checks() -> None:
    """Inspect the evidence that a source is complete."""


@checks_app.command("run")
def run(
    ctx: typer.Context,
    source: Annotated[str | None, typer.Option(help="Check one source ID.")] = None,
    tier: Annotated[
        int, typer.Option(min=1, max=2, help="Run Tier 1 or Tier 2 checks.")
    ] = 1,
    bps_seed: Annotated[
        Path | None, typer.Option(help="Annual BPS CSV: issuer_id,year,housing_units.")
    ] = None,
) -> None:
    """Record evidence for each source and exit nonzero if any check fails."""
    if tier == 1 and bps_seed is not None:
        raise typer.BadParameter(
            "--bps-seed requires --tier 2", param_hint="--bps-seed"
        )
    settings = ctx.obj
    seed = load_bps_seed(bps_seed) if tier == 2 else None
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
            results = (
                run_tier1(
                    db,
                    source_id,
                    empty_month_neighbor_threshold=settings.empty_month_neighbor_threshold,
                )
                if tier == 1
                else run_tier2(db, source_id, settings, bps_seed=seed)
            )
            typer.echo(
                json.dumps(
                    {
                        "source_id": source_id,
                        "tier": tier,
                        "checks": [asdict(c) for c in results],
                    }
                )
            )
            passed = passed and all(c.passed for c in results)
    if not passed:
        raise typer.Exit(1)
