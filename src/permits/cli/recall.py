"""Draw, export and record the independent 50-cell manual recall audit."""

from pathlib import Path
from typing import Annotated
from uuid import UUID

import psycopg
import typer

from permits.db.recall import draw_recall, export_recall, import_recall

recall_app = typer.Typer(no_args_is_help=True)


@recall_app.command("draw")
def draw(
    ctx: typer.Context, audit_id: UUID, seed: Annotated[int, typer.Option()]
) -> None:
    """Freeze up to 50 active no_online_source cells at BACKFILL_AS_OF."""
    try:
        with psycopg.connect(
            ctx.obj.database_url.get_secret_value(), connect_timeout=10
        ) as db:
            db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            draw_recall(db, audit_id, ctx.obj.backfill_as_of, seed)
            body = export_recall(db, audit_id)
    except ValueError as error:
        raise typer.BadParameter(str(error)) from None
    typer.echo(body, nl=False)


@recall_app.command("export")
def export(ctx: typer.Context, audit_id: UUID) -> None:
    """Print the frozen CSV sample and any recorded findings."""
    try:
        with psycopg.connect(
            ctx.obj.database_url.get_secret_value(), connect_timeout=10
        ) as db:
            body = export_recall(db, audit_id)
    except ValueError as error:
        raise typer.BadParameter(str(error)) from None
    typer.echo(body, nl=False)


@recall_app.command("import")
def import_csv(
    ctx: typer.Context,
    path: Annotated[Path, typer.Argument(exists=True, dir_okay=False)],
) -> None:
    """Record completed reviews once and send found leads to verification."""
    try:
        with psycopg.connect(
            ctx.obj.database_url.get_secret_value(), connect_timeout=10
        ) as db:
            count = import_recall(db, path.read_text(), ctx.obj)
    except (OSError, ValueError) as error:
        raise typer.BadParameter(str(error)) from None
    typer.echo(f"Recorded {count} recall findings")
