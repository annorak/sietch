"""Inspect and recover tasks without erasing fetch history or active claims."""

import json
from datetime import date
from typing import Annotated, Literal

import psycopg
import typer
from psycopg.rows import dict_row

from permits.cli.recovery import recover_tasks
from permits.core.models import Outcome

tasks_app = typer.Typer(no_args_is_help=True)
TaskStatus = Literal["ready", "running", "done", "dead", "blocked", "split"]


@tasks_app.command("list")
def list_tasks(
    ctx: typer.Context,
    source: Annotated[str | None, typer.Option()] = None,
    status: Annotated[TaskStatus | None, typer.Option()] = None,
    outcome: Annotated[Outcome | None, typer.Option(case_sensitive=False)] = None,
    limit: Annotated[int, typer.Option(min=1, max=10000)] = 100,
) -> None:
    """Print recent matching task rows as JSON."""
    with psycopg.connect(
        ctx.obj.database_url.get_secret_value(),
        connect_timeout=10,
        row_factory=dict_row,
    ) as db:
        rows = db.execute(
            "SELECT * FROM tasks WHERE (%s::text IS NULL OR source_id=%s) "
            "AND (%s::text IS NULL OR status::text=%s) "
            "AND (%s::text IS NULL OR outcome=%s) ORDER BY task_id DESC LIMIT %s",
            (
                source,
                source,
                status,
                status,
                outcome.value if outcome else None,
                outcome.value if outcome else None,
                limit,
            ),
        ).fetchall()
    typer.echo(json.dumps(rows, default=str, sort_keys=True))


@tasks_app.command("show")
def show(ctx: typer.Context, task_id: Annotated[int, typer.Argument(min=1)]) -> None:
    """Print one task with its diagnostic fields."""
    with psycopg.connect(
        ctx.obj.database_url.get_secret_value(),
        connect_timeout=10,
        row_factory=dict_row,
    ) as db:
        row = db.execute("SELECT * FROM tasks WHERE task_id=%s", (task_id,)).fetchone()
    if row is None:
        raise typer.BadParameter(f"Unknown task {task_id}")
    typer.echo(json.dumps(row, default=str, sort_keys=True))


@tasks_app.command("retry")
def retry(
    ctx: typer.Context,
    task_id: Annotated[int | None, typer.Argument(min=1)] = None,
    source: Annotated[str | None, typer.Option()] = None,
    outcome: Annotated[Outcome | None, typer.Option(case_sensitive=False)] = None,
) -> None:
    """Retry dead tasks, preserving running work and source holds."""
    if (task_id is None) == (source is None):
        raise typer.BadParameter("Supply one task ID or --source")
    if source is not None and outcome is None:
        raise typer.BadParameter("Bulk retry requires --source and --outcome")
    _recover(
        ctx,
        task_id=task_id,
        source_id=source,
        outcome=outcome.value if outcome else None,
    )


@tasks_app.command("reopen")
def reopen(
    ctx: typer.Context,
    source: Annotated[str, typer.Option()],
    date_from: Annotated[date | None, typer.Option("--from")] = None,
    date_to: Annotated[date | None, typer.Option("--to")] = None,
    all_tasks: Annotated[bool, typer.Option("--all")] = False,
) -> None:
    """Reopen terminal work; retain split parents, active claims and raw history."""
    if all_tasks == (date_from is not None or date_to is not None):
        raise typer.BadParameter("Choose --all or an ordered --from/--to range")
    if not all_tasks and (date_from is None or date_to is None):
        raise typer.BadParameter("Supply both --from and --to")
    if date_from is not None and date_to is not None and date_from > date_to:
        raise typer.BadParameter("--from must not be after --to")
    _recover(ctx, source_id=source, reopen=True, start=date_from, end=date_to)


def _recover(
    ctx: typer.Context,
    *,
    task_id: int | None = None,
    source_id: str | None = None,
    outcome: str | None = None,
    reopen: bool = False,
    start: date | None = None,
    end: date | None = None,
) -> None:
    try:
        with psycopg.connect(
            ctx.obj.database_url.get_secret_value(), connect_timeout=10
        ) as db:
            ids = recover_tasks(
                db,
                task_id=task_id,
                source_id=source_id,
                outcome=outcome,
                reopen=reopen,
                start=start,
                end=end,
            )
    except ValueError as error:
        raise typer.BadParameter(str(error)) from error
    typer.echo(json.dumps({"recovered": len(ids), "task_ids": ids}, sort_keys=True))
