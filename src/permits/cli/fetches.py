"""Inspect staged and committed fetch provenance without changing either ledger."""

import json
from collections.abc import Iterator
from dataclasses import asdict
from datetime import datetime
from heapq import nlargest
from typing import Annotated

import psycopg
import typer
from psycopg.rows import dict_row
from pydantic import TypeAdapter
from pyiceberg.exceptions import NoSuchTableError
from pyiceberg.expressions import AlwaysTrue, And, BooleanExpression, EqualTo, Reference
from pyiceberg.expressions.literals import literal

from permits.core.config import Settings
from permits.core.models import FetchRecord, Origin


def read_fetches(
    db: psycopg.Connection,
    settings: Settings,
    *,
    task: int | None = None,
    source: str | None = None,
    issuer: str | None = None,
    origin: Origin | None = None,
    limit: int | None = None,
) -> list[FetchRecord]:
    """Merge provenance by fetch ID, including batches awaiting staging cleanup."""
    from permits.iceberg.catalog import load_iceberg_catalog

    filters = {
        key: value
        for key, value in {
            "task_id": task,
            "source_id": source,
            "issuer_id": issuer,
            "origin": origin,
        }.items()
        if value is not None
    }
    where = " AND ".join(f"{key}=%s" for key in filters) or "true"
    sql = f"SELECT * FROM fetch_staging WHERE {where} ORDER BY fetched_at DESC, fetch_id DESC"
    params = list(filters.values())
    if limit is not None:
        sql += " LIMIT %s"
        params.append(limit)
    adapter = TypeAdapter(FetchRecord)
    with db.cursor(row_factory=dict_row) as cursor:
        staged = cursor.execute(sql, params).fetchall()
    records = {str(row["fetch_id"]): adapter.validate_python(row) for row in staged}

    def order(row: FetchRecord) -> tuple[datetime, str]:
        return row.fetched_at, str(row.fetch_id)

    if settings.iceberg_catalog == "sql":
        catalog_table = db.execute("SELECT to_regclass('iceberg_tables')").fetchone()
        assert catalog_table is not None
        if catalog_table[0] is None:
            return sorted(records.values(), key=order, reverse=limit is not None)[
                :limit
            ]
    predicate: BooleanExpression = AlwaysTrue()
    for field, value in filters.items():
        predicate = And(
            predicate, EqualTo(term=Reference(name=field), value=literal(value))
        )
    with load_iceberg_catalog(settings, initialize=False) as catalog:
        try:
            table = catalog.load_table(("raw", "fetches"))
        except NoSuchTableError:
            committed: list[FetchRecord] = []
        else:

            def rows() -> Iterator[FetchRecord]:
                with table.scan(row_filter=predicate).to_arrow_batch_reader() as reader:
                    for batch in reader:
                        for row in batch.to_pylist():
                            yield adapter.validate_python(
                                row
                                | {
                                    field: json.loads(row[field])
                                    if row[field] is not None
                                    else None
                                    for field in (
                                        "task_params",
                                        "request_params",
                                        "response_headers",
                                    )
                                }
                            )

            committed = (
                list(rows()) if limit is None else nlargest(limit, rows(), key=order)
            )
    for record in committed:
        records[str(record.fetch_id)] = record
    return sorted(records.values(), key=order, reverse=limit is not None)[:limit]


def fetches(
    ctx: typer.Context,
    task: Annotated[int | None, typer.Option(min=1)] = None,
    source: Annotated[str | None, typer.Option()] = None,
    issuer: Annotated[str | None, typer.Option()] = None,
    origin: Annotated[Origin | None, typer.Option()] = None,
    limit: Annotated[int, typer.Option(min=1, max=10000)] = 100,
) -> None:
    """Print newest matching provenance, staged and committed."""
    with psycopg.connect(
        ctx.obj.database_url.get_secret_value(), connect_timeout=10
    ) as db:
        records = read_fetches(
            db,
            ctx.obj,
            task=task,
            source=source,
            issuer=issuer,
            origin=origin,
            limit=limit,
        )
    typer.echo(
        json.dumps([asdict(row) for row in records], default=str, sort_keys=True)
    )
