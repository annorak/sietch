"""Operator commands."""

from pathlib import Path
from typing import Annotated

import typer
from pydantic import ValidationError
from pydantic_settings.exceptions import SettingsError

app = typer.Typer(no_args_is_help=True)


@app.callback()
def cli() -> None:
    """Operate the permit backfill services."""


@app.command()
def doctor() -> None:
    """Check database, storage, catalog, and public egress connectivity."""
    from permits.cli.doctor import run_doctor
    from permits.core.config import load_settings

    try:
        settings = load_settings()
    except ValidationError as error:
        for item in error.errors(include_input=False, include_context=False):
            field = ".".join(str(part) for part in item["loc"]) or "settings"
            typer.echo(f"FAIL configuration {field}: {item['msg']}", err=True)
        raise typer.Exit(1) from None
    except SettingsError:
        typer.echo("FAIL configuration: could not parse environment settings", err=True)
        raise typer.Exit(1) from None
    if not run_doctor(settings):
        raise typer.Exit(1)


@app.command()
def load_taxonomy(
    path: Annotated[
        Path, typer.Option(exists=True, dir_okay=False, readable=True)
    ] = Path("config/taxonomy.yaml"),
) -> None:
    """Upsert the reviewed permit types by code."""
    from permits.core.config import load_settings
    from permits.db.taxonomy import upsert_permit_types

    count = upsert_permit_types(path, load_settings().database_url.get_secret_value())
    typer.echo(f"Loaded {count} permit types")


@app.command()
def commit(
    once: Annotated[
        bool,
        typer.Option("--once", help="Recover pending batches and claim one new batch."),
    ] = False,
) -> None:
    """Publish staged fetches to raw.fetches until staging is empty."""
    from functools import partial

    import psycopg

    from permits.core.config import load_settings
    from permits.db.repositories import Repositories
    from permits.iceberg.catalog import Catalog
    from permits.iceberg.committer import commit_once
    from permits.storage.staging import Staging

    settings = load_settings()
    with psycopg.connect(
        settings.database_url.get_secret_value(), autocommit=True, connect_timeout=10
    ) as connection:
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
def reconcile() -> None:
    """Report missing raw objects and orphans. Exit 1 when objects are missing."""
    from contextlib import closing

    from permits.cli.doctor import create_s3_client
    from permits.core.config import load_settings
    from permits.iceberg.reconcile import reconcile as compare_objects

    settings = load_settings()
    with closing(create_s3_client(settings)) as client:
        report = compare_objects(settings, client)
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


def main() -> None:
    """Run the permits CLI."""
    app()
