"""Operator commands."""

from pathlib import Path
from typing import Annotated, Literal

import typer
from pydantic import ValidationError
from pydantic_settings.exceptions import SettingsError

from permits.cli.cells import cells_app, report_cells
from permits.cli.checks import checks_app
from permits.cli.discover import discover_app
from permits.cli.fetches import fetches
from permits.cli.hosts import hosts_app
from permits.cli.issuers import issuers_app
from permits.cli.manual import manual_app
from permits.cli.recall import recall_app
from permits.cli.reports import (
    report_coverage,
    report_progress,
    report_sources,
)
from permits.cli.requests import requests_app
from permits.cli.review import review_app
from permits.cli.signoff import report_signoff
from permits.cli.sources import sources_app
from permits.cli.tasks import tasks_app

app = typer.Typer(no_args_is_help=True)
app.add_typer(manual_app, name="manual")
app.add_typer(recall_app, name="recall")
app.add_typer(requests_app, name="requests")
app.add_typer(issuers_app, name="issuers")
app.add_typer(cells_app, name="cells")
app.add_typer(discover_app, name="discover")
app.add_typer(checks_app, name="checks")
app.add_typer(sources_app, name="sources")
app.add_typer(tasks_app, name="tasks")
app.add_typer(hosts_app, name="hosts")
app.command("fetches")(fetches)
app.add_typer(review_app, name="review")


@app.callback()
def cli(ctx: typer.Context) -> None:
    """Operate the permit backfill services."""

    from permits.core.config import load_settings

    try:
        ctx.obj = load_settings()
    except ValidationError as error:
        for item in error.errors(include_input=False, include_context=False):
            field = ".".join(str(part) for part in item["loc"]) or "settings"
            typer.echo(f"FAIL configuration {field}: {item['msg']}", err=True)
        raise typer.Exit(1) from None
    except SettingsError:
        typer.echo("FAIL configuration: could not parse environment settings", err=True)
        raise typer.Exit(1) from None


@app.command()
def doctor(
    ctx: typer.Context,
    s3_only: Annotated[
        bool,
        typer.Option(
            "--s3-only", help="Check S3 permissions with the current identity."
        ),
    ] = False,
) -> None:
    """Check database, storage, catalog, and public egress connectivity."""
    from permits.cli.doctor import run_doctor

    if not run_doctor(ctx.obj, s3_only=s3_only):
        raise typer.Exit(1)


@app.command()
def load_taxonomy(
    ctx: typer.Context,
    path: Annotated[
        Path, typer.Option(exists=True, dir_okay=False, readable=True)
    ] = Path("config/taxonomy.yaml"),
) -> None:
    """Upsert the reviewed permit types by code."""
    from permits.db.taxonomy import upsert_permit_types

    count = upsert_permit_types(path, ctx.obj.database_url.get_secret_value())
    typer.echo(f"Loaded {count} permit types")


@app.command()
def commit(
    ctx: typer.Context,
    once: Annotated[
        bool,
        typer.Option("--once", help="Recover pending batches and claim one new batch."),
    ] = False,
    verbose: Annotated[
        bool,
        typer.Option(
            "--verbose", help="Print the committer session ID for lock diagnosis."
        ),
    ] = False,
) -> None:
    """Publish staged fetches to raw.fetches until staging is empty."""
    from functools import partial

    import psycopg

    from permits.db.repositories import Repositories
    from permits.iceberg.catalog import Catalog
    from permits.iceberg.committer import commit_once
    from permits.storage.staging import Staging

    settings = ctx.obj
    with psycopg.connect(
        settings.database_url.get_secret_value(), autocommit=True, connect_timeout=10
    ) as connection:
        if verbose:
            typer.echo(
                f"Committer Postgres PID: {connection.info.backend_pid}", err=True
            )
        open_manifest = partial(Catalog.from_settings, settings)
        staging = Staging(connection)
        repositories = Repositories(connection)
        total = 0
        while True:
            count = commit_once(staging, open_manifest, repositories)
            total += count
            if once or count == 0:
                break
    typer.echo(f"Finalized {total} staged {'fetch' if total == 1 else 'fetches'}")


@app.command()
def reconcile(
    ctx: typer.Context,
    publish: Annotated[
        bool,
        typer.Option(help="Publish inventory totals and discrepancies for monitoring."),
    ] = False,
) -> None:
    """Report missing raw objects and orphans. Exit 1 when objects are missing."""
    from contextlib import closing
    from datetime import UTC, datetime

    from permits.cli.metrics import publish_reconciliation
    from permits.iceberg.reconcile import reconcile as compare_objects
    from permits.storage.client import create_s3_client

    settings = ctx.obj
    started = datetime.now(UTC)
    with closing(create_s3_client(settings)) as client:
        report = compare_objects(settings, client, include_storage=publish)
    if publish:
        publish_reconciliation(settings, started, report)
    for key in report.missing_keys:
        typer.echo(f"missing {key}")
    for key in report.orphan_keys:
        typer.echo(f"orphan {key}")
    typer.echo(
        f"Missing objects: {report.missing_objects}. Orphans: {report.orphan_objects}."
    )
    if report.report_uri:
        typer.echo(f"Report: {report.report_uri}")
    if report.missing_objects:
        raise typer.Exit(1)


@app.command()
def metrics(ctx: typer.Context) -> None:
    """Serve Prometheus queue and reconciliation metrics on METRICS_PORT."""
    from permits.cli.metrics import serve

    serve(ctx.obj)


@app.command()
def worker(
    ctx: typer.Context,
    lane: Annotated[
        Literal["http", "browser", "discovery"] | None, typer.Option()
    ] = None,
) -> None:
    """Process ready tasks in one lane until the worker is drained."""
    from permits.cli.worker import serve

    serve(ctx.obj, lane or ctx.obj.lane)


@app.command()
def reap(ctx: typer.Context) -> None:
    """Release expired task leases once."""
    from functools import partial

    import psycopg

    from permits.checks.tier1 import run_tier1
    from permits.db.queue import Queue

    settings = ctx.obj
    with psycopg.connect(
        settings.database_url.get_secret_value(), autocommit=True, connect_timeout=10
    ) as db:
        count = Queue(
            db,
            max_claim_seconds=settings.max_claim_seconds,
            finder_budgets=settings.finder_budgets,
            on_source_finished=partial(
                run_tier1,
                empty_month_neighbor_threshold=settings.empty_month_neighbor_threshold,
            ),
        ).reap()
    typer.echo(f"Reaped {count} expired leases")


report_app = typer.Typer()
app.add_typer(report_app, name="report")
report_app.command("cells")(report_cells)
report_app.command("sources")(report_sources)
report_app.command("coverage")(report_coverage)
report_app.command("progress")(report_progress)
report_app.command("signoff")(report_signoff)


def main() -> None:
    """Run the permits CLI."""
    app()
