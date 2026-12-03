"""Operate durable host budgets and holds shared by every worker."""

import json
from collections.abc import Callable
from typing import Annotated

import psycopg
import typer
from psycopg.rows import dict_row

from permits.db.hosts import Hosts

hosts_app = typer.Typer(no_args_is_help=True)


@hosts_app.command("list")
def list_hosts(ctx: typer.Context) -> None:
    """Print current host budgets, pause ages and incident notes."""
    with psycopg.connect(
        ctx.obj.database_url.get_secret_value(),
        connect_timeout=10,
        row_factory=dict_row,
    ) as db:
        rows = db.execute("SELECT * FROM hosts ORDER BY host").fetchall()
    typer.echo(json.dumps(rows, default=str, sort_keys=True))


@hosts_app.command("set-rate")
def set_rate(
    ctx: typer.Context,
    host: str,
    min_interval_ms: Annotated[int, typer.Option(min=1)],
) -> None:
    """Set the minimum interval without shortening an existing cooldown."""
    _change(ctx, lambda hosts: hosts.set_rate(host, min_interval_ms=min_interval_ms))
    typer.echo(f"{host}: set-rate")


@hosts_app.command("pause")
def pause(
    ctx: typer.Context,
    host: str,
    hours: Annotated[int | None, typer.Option(min=1, max=8760)] = None,
    reason: Annotated[str | None, typer.Option()] = None,
) -> None:
    """Pause indefinitely for complaints/legal notices, or for --hours."""
    _change(ctx, lambda hosts: hosts.pause(host, hours=hours, reason=reason))
    typer.echo(f"{host}: paused")


@hosts_app.command("resume")
def resume(
    ctx: typer.Context,
    host: str,
    reason: Annotated[str | None, typer.Option()] = None,
) -> None:
    """Release a reviewed hold while preserving the request cooldown."""
    _change(ctx, lambda hosts: hosts.resume(host, reason=reason))
    typer.echo(f"{host}: resumed")


def _change(ctx: typer.Context, change: Callable[[Hosts], None]) -> None:
    try:
        with psycopg.connect(
            ctx.obj.database_url.get_secret_value(), connect_timeout=10
        ) as db:
            change(Hosts(db))
    except ValueError as error:
        raise typer.BadParameter(str(error)) from error
