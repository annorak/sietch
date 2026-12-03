"""Declare, verify, plan and inspect sources; replay only their archived responses."""

import json
from contextlib import closing
from dataclasses import asdict
from typing import Annotated

import psycopg
import typer
from psycopg.rows import dict_row
from pydantic import TypeAdapter

from permits.cli.source_operations import (
    add_source,
    get_source,
    plan_source,
    set_source_paused,
    verify_source,
)
from permits.connectors.registry import (
    LISTING_CONFIGS,
    build_registry,
    parse_listing_config,
)
from permits.core.config import Settings
from permits.core.models import FetchRecord, Task
from permits.core.source_registry import RegistryEntry
from permits.db.queue import Queue
from permits.fetch.errors import ShapeError
from permits.fetch.replay import ReplayFetcher, read_raw_body
from permits.storage.client import create_s3_client

sources_app = typer.Typer(no_args_is_help=True)


def _connect(ctx: typer.Context) -> psycopg.Connection:
    return psycopg.connect(ctx.obj.database_url.get_secret_value(), connect_timeout=10)


def _queue(ctx: typer.Context, db: psycopg.Connection) -> Queue:
    return Queue(
        db,
        max_claim_seconds=ctx.obj.max_claim_seconds,
        backfill_as_of=ctx.obj.backfill_as_of,
    )


@sources_app.command("add")
def add(
    ctx: typer.Context,
    issuer: Annotated[str, typer.Option()],
    platform: Annotated[str, typer.Option()],
    config: Annotated[str, typer.Option(help="Connector configuration as JSON")],
    cells: Annotated[
        str,
        typer.Option(help="Comma-separated permit types or issuer:permit_type pairs"),
    ],
    url: Annotated[str | None, typer.Option()] = None,
    publisher: Annotated[
        str | None, typer.Option(help="Reviewed publishing issuer name")
    ] = None,
    evidence_url: Annotated[
        str | None, typer.Option(help="Official page documenting the files")
    ] = None,
    record_scope: Annotated[
        str | None, typer.Option(help="Reviewed permit record schema and scope")
    ] = None,
    date_coverage: Annotated[str | None, typer.Option()] = None,
) -> None:
    """Save a declaration or correct a rejected unverified declaration; queue its probe."""
    try:
        params = json.loads(config)
        if not isinstance(params, dict):
            raise typer.BadParameter("--config must be a JSON object")
        review_flags = {
            "publisher": publisher,
            "evidence_url": evidence_url,
            "scope": record_scope,
            "date_coverage": date_coverage,
        }
        for field, value in review_flags.items():
            if value is not None:
                review = params.setdefault("bulk_review", {})
                if not isinstance(review, dict):
                    raise typer.BadParameter("bulk_review must be a JSON object")
                review[field] = value
        entry = RegistryEntry.model_validate(
            {
                "issuer_id": issuer,
                "platform": platform,
                "url": url or params.get("url") or params.get("base_url"),
                "config": params,
                "cells": [
                    dict(zip(("issuer_id", "permit_type"), cell.strip().split(":", 1)))
                    if ":" in cell
                    else {"issuer_id": issuer, "permit_type": cell.strip()}
                    for cell in cells.split(",")
                ],
            }
        )
        if platform in LISTING_CONFIGS:
            validated = parse_listing_config(platform, entry.url, entry.config)
            entry.url = validated.url
            entry.config = validated.model_dump(mode="json", exclude_unset=True)
        with _connect(ctx) as db:
            source_id = add_source(db, entry, _queue(ctx, db))
    except ValueError as error:
        raise typer.BadParameter(str(error)) from error
    typer.echo(
        f"{source_id}: declaration saved; verification queued or already recorded. Run a discovery worker, then sources show {source_id}."
    )


@sources_app.command("verify")
def verify(ctx: typer.Context, source_id: str) -> None:
    """Queue or retry the saved declaration's probe; a discovery worker executes it."""
    try:
        with _connect(ctx) as db:
            status = verify_source(db, source_id)
    except ValueError as error:
        raise typer.BadParameter(str(error)) from error
    typer.echo(f"{source_id}: verification {status}")


def _plan(ctx: typer.Context, source_id: str) -> None:
    try:
        with _connect(ctx) as db:
            count = plan_source(db, source_id, _queue(ctx, db), ctx.obj.backfill_as_of)
    except ValueError as error:
        raise typer.BadParameter(str(error)) from error
    typer.echo(f"{source_id}: added {count} missing tasks")


@sources_app.command("plan")
def plan(ctx: typer.Context, source_id: str) -> None:
    """Plan initial tasks without duplicating previous work."""
    _plan(ctx, source_id)


@sources_app.command("replan")
def replan(ctx: typer.Context, source_id: str) -> None:
    """Add only tasks missing from the current connector plan."""
    _plan(ctx, source_id)


def _pause(ctx: typer.Context, source_id: str, paused: bool) -> None:
    try:
        with _connect(ctx) as db:
            status = set_source_paused(
                db,
                source_id,
                paused=paused,
                empty_month_neighbor_threshold=ctx.obj.empty_month_neighbor_threshold,
            )
    except ValueError as error:
        raise typer.BadParameter(str(error)) from error
    typer.echo(f"{source_id}: {status}")


@sources_app.command("pause")
def pause(ctx: typer.Context, source_id: str) -> None:
    """Prevent new task claims; already running work can finish."""
    _pause(ctx, source_id, True)


@sources_app.command("resume")
def resume(ctx: typer.Context, source_id: str) -> None:
    """Resume a paused or repaired broken source without retrying its tasks."""
    _pause(ctx, source_id, False)


@sources_app.command("show")
def show(ctx: typer.Context, source_id: str) -> None:
    """Print source configuration, linked cells and task counts as JSON."""
    try:
        with _connect(ctx) as db:
            try:
                source = get_source(db, source_id)
            except ValueError:
                if (
                    not source_id.startswith("discovery-")
                    or not source_id[10:].isdigit()
                ):
                    raise
                with db.cursor(row_factory=dict_row) as cursor:
                    candidate = cursor.execute(
                        "SELECT * FROM candidates WHERE candidate_id=%s",
                        (int(source_id[10:]),),
                    ).fetchone()
                if candidate is None:
                    raise
                with db.cursor(row_factory=dict_row) as cursor:
                    probes = cursor.execute(
                        "SELECT task_id, status, attempts, next_attempt_at, last_error, params "
                        "FROM tasks WHERE source_id='discovery-verify' "
                        "AND params->>'candidate_id'=%s ORDER BY task_id DESC",
                        (source_id[10:],),
                    ).fetchall()
                typer.echo(
                    json.dumps(
                        {
                            "source_id": source_id,
                            "verification": candidate,
                            "verification_task": probes[0] if probes else None,
                            "verification_tasks": probes,
                        },
                        default=str,
                        sort_keys=True,
                    )
                )
                return
            linked = list(
                db.execute(
                    "SELECT issuer_id, permit_type FROM source_cells WHERE source_id=%s ORDER BY issuer_id, permit_type",
                    (source_id,),
                )
            )
            tasks: dict[str, int] = dict(
                db.execute(
                    "SELECT status, count(*) FROM tasks WHERE source_id=%s GROUP BY status",
                    (source_id,),
                )
            )
            with db.cursor(row_factory=dict_row) as cursor:
                checks = cursor.execute(
                    "SELECT DISTINCT ON (check_name) * FROM completeness_checks "
                    "WHERE source_id=%s ORDER BY check_name, checked_at DESC, check_id DESC",
                    (source_id,),
                ).fetchall()
            typer.echo(
                json.dumps(
                    asdict(source)
                    | {"cells": linked, "tasks": tasks, "checks": checks},
                    default=str,
                    sort_keys=True,
                )
            )
    except ValueError as error:
        raise typer.BadParameter(str(error)) from error


def _archived_records(
    db: psycopg.Connection, settings: Settings, task_id: int
) -> list[FetchRecord]:
    from pyiceberg.exceptions import NoSuchTableError
    from pyiceberg.expressions import EqualTo, Reference
    from pyiceberg.expressions.literals import literal

    from permits.iceberg.catalog import load_iceberg_catalog

    adapter = TypeAdapter(FetchRecord)
    with db.cursor(row_factory=dict_row) as cursor:
        staging = cursor.execute(
            "SELECT * FROM fetch_staging WHERE task_id=%s", (task_id,)
        ).fetchall()
    records = {str(row["fetch_id"]): adapter.validate_python(row) for row in staging}
    if settings.iceberg_catalog == "sql":
        catalog_table = db.execute("SELECT to_regclass('iceberg_tables')").fetchone()
        assert catalog_table is not None
        if catalog_table[0] is None:
            return list(records.values())
    with load_iceberg_catalog(settings, initialize=False) as catalog:
        try:
            table = catalog.load_table(("raw", "fetches"))
        except NoSuchTableError:
            rows = []
        else:
            rows = (
                table.scan(
                    row_filter=EqualTo(
                        term=Reference(name="task_id"), value=literal(task_id)
                    )
                )
                .to_arrow()
                .to_pylist()
            )
    for row in rows:
        for field in ("task_params", "request_params", "response_headers"):
            if row[field] is not None:
                row[field] = json.loads(row[field])
        record = adapter.validate_python(row)
        records[str(record.fetch_id)] = record
    return list(records.values())


@sources_app.command("replay")
def replay(
    ctx: typer.Context, source_id: str, task: Annotated[int, typer.Option(min=1)]
) -> None:
    """Run a connector on saved raw responses without changing queue or manifest."""
    try:
        with _connect(ctx) as db, db.cursor(row_factory=dict_row) as cursor:
            row = cursor.execute(
                "SELECT t.*, to_jsonb(s) AS source FROM tasks t JOIN sources s USING (source_id) WHERE t.task_id=%s AND t.source_id=%s",
                (task, source_id),
            ).fetchone()
            if row is None:
                raise ValueError("Task does not belong to this source")
            saved_task = TypeAdapter(Task).validate_python(row)
            records = _archived_records(db, ctx.obj, task)
        connector = build_registry().get(saved_task.source.platform)
        if connector is None:
            raise ValueError(f"Unsupported platform {saved_task.source.platform}")
        with (
            closing(create_s3_client(ctx.obj)) as client,
            closing(
                ReplayFetcher(
                    records,
                    lambda digest: read_raw_body(client, ctx.obj.s3_bucket, digest),
                )
            ) as fetch,
        ):
            result = connector.run(saved_task, fetch)
        typer.echo(json.dumps(asdict(result), default=str, sort_keys=True))
    except (ValueError, ShapeError) as error:
        raise typer.BadParameter(str(error)) from error
