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


def main() -> None:
    """Run the permits CLI."""
    app()
