"""Report download progress and coverage of the issuer/permit checklist."""

import json
from collections import Counter
from datetime import timedelta
from typing import Annotated, Any

import psycopg
import typer
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from permits.db.discovery import PLAN_FAILURE_PREFIX

type Report = dict[str, Any]
type ReportConnection = psycopg.Connection[Report]
_SOURCE_BACKLOG_LIMIT = 20


def list_reviews(ctx: typer.Context) -> None:
    """List candidates and source plans waiting for operator review."""
    with psycopg.connect(
        ctx.obj.database_url.get_secret_value(),
        connect_timeout=10,
        row_factory=dict_row,
    ) as db:
        items = db.execute(
            """
            WITH pauses AS (
                SELECT DISTINCT ON (s.source_id)
                       s.source_id, s.issuer_id, s.platform, e.reason
                FROM sources s JOIN ops_source_events e USING (source_id)
                WHERE s.status='paused' AND e.status='paused'
                ORDER BY s.source_id, e.event_id DESC
            )
            SELECT 'planning' AS kind, source_id, issuer_id, platform, reason
            FROM pauses WHERE starts_with(reason, %s)
            UNION ALL
            SELECT 'candidate', 'discovery-' || candidate_id, issuer_id,
                   platform_guess, reject_reason
            FROM candidates WHERE status='needs_review'
            ORDER BY kind, source_id
            """,
            (PLAN_FAILURE_PREFIX,),
        ).fetchall()
    typer.echo(json.dumps(items))


def report_sources(ctx: typer.Context) -> None:
    """Show sources by platform and status, with the largest task backlogs first."""
    with psycopg.connect(
        ctx.obj.database_url.get_secret_value(),
        connect_timeout=10,
        row_factory=dict_row,
    ) as db:
        db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        report = _get_sources(db, None)
    typer.echo(json.dumps(report, default=str))


def _get_sources(db: ReportConnection, limit: int | None) -> Report:
    rows = db.execute(
        """
        SELECT source_id, platform, status, date_from, date_to,
               last_success_at, tasks, backlog, failed_tasks
        FROM ops_monitor_source_backlogs ORDER BY backlog DESC, source_id LIMIT %s
        """,
        (limit,),
    ).fetchall()
    groups = db.execute(
        "SELECT platform,status,sources AS count FROM ops_monitor_sources ORDER BY platform,status"
    ).fetchall()
    report: Report = {
        "by_platform_status": groups,
        "sources": rows,
    }
    if limit is not None:
        report.update(
            total_sources=sum(row["count"] for row in groups), listed_sources=len(rows)
        )
    return report


def report_coverage(
    ctx: typer.Context,
    permit_type: Annotated[
        str | None, typer.Option(help="Limit cells to one permit type.")
    ] = None,
) -> None:
    """Report queue progress and plain and population-weighted cell coverage."""
    with psycopg.connect(
        ctx.obj.database_url.get_secret_value(),
        connect_timeout=10,
        row_factory=dict_row,
    ) as db:
        db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        report = {"tasks": _get_tasks(db), **_get_coverage(db, permit_type)}
    typer.echo(json.dumps(report))


def _get_tasks(db: ReportConnection) -> list[Report]:
    return db.execute(
        "SELECT lane,status,tasks AS count FROM ops_monitor_tasks "
        "ORDER BY lane,status::task_status"
    ).fetchall()


def _get_coverage(db: ReportConnection, permit_type: str | None) -> Report:
    rows = db.execute(
        """
        SELECT level, state, status, sum(cells)::bigint AS cells,
               sum(known_population_cells)::bigint AS known_population_cells,
               sum(population)::bigint AS population
        FROM ops_monitor_coverage
        WHERE %(permit_type)s::text IS NULL OR permit_type=%(permit_type)s
        GROUP BY level, state, status ORDER BY level::issuer_level, state, status::cell_status
        """,
        {"permit_type": permit_type},
    ).fetchall()

    cells: Counter[str] = Counter()
    groups: dict[tuple[str, str | None], Counter[str]] = {}
    total: Counter[str] = Counter()
    for row in rows:
        status = row["status"]
        cells[status] += row["cells"]
        group = groups.setdefault((row["level"], row["state"]), Counter())
        if status == "not_applicable":
            continue
        for counts in (group, total):
            counts["applicable_cells"] += row["cells"]
            counts["population_weight"] += row["population"]
            counts["missing_population_cells"] += (
                row["cells"] - row["known_population_cells"]
            )
            if status == "covered":
                counts["covered_cells"] += row["cells"]
                counts["covered_population_weight"] += row["population"]

    def coverage(counts: Counter[str]) -> dict[str, int | float | None]:
        applicable, weight = counts["applicable_cells"], counts["population_weight"]
        return {
            "covered_cells": counts["covered_cells"],
            "applicable_cells": applicable,
            "covered_percent": 100 * counts["covered_cells"] / applicable
            if applicable
            else None,
            "covered_population_weight": counts["covered_population_weight"],
            "population_weight": weight,
            "population_weighted_percent": 100
            * counts["covered_population_weight"]
            / weight
            if weight
            else None,
            "missing_population_cells": counts["missing_population_cells"],
        }

    return {
        "cells": cells,
        "coverage": coverage(total),
        "by_level_state": [
            {"level": level, "state": state, **coverage(counts)}
            for (level, state), counts in groups.items()
        ],
    }


def report_progress(ctx: typer.Context) -> None:
    """Publish one durable progress and coverage snapshot per UTC hour."""
    with psycopg.connect(
        ctx.obj.database_url.get_secret_value(),
        connect_timeout=10,
        row_factory=dict_row,
        autocommit=True,
    ) as db:
        db.execute("SET statement_timeout = '30s'")
        db.execute("SET TIME ZONE 'UTC'")
        # Acquire before opening the snapshot transaction so a competing reporter's
        # committed snapshot is visible. Closing this dedicated connection unlocks.
        db.execute("SELECT pg_advisory_lock(hashtext('permits.report_progress'))")
        with db.transaction():
            db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            clock = db.execute(
                "SELECT transaction_timestamp() AS generated_at, "
                "date_trunc('hour', transaction_timestamp() AT TIME ZONE 'UTC') "
                "AT TIME ZONE 'UTC' AS report_hour"
            ).fetchone()
            assert clock is not None
            existing = db.execute(
                "SELECT payload FROM ops_report_snapshots WHERE report_hour=%s",
                (clock["report_hour"],),
            ).fetchone()
            if existing is not None:
                report = existing["payload"]
            else:
                report = _get_progress(db, clock, ctx.obj.backfill_as_of.isoformat())
                db.execute(
                    "INSERT INTO ops_report_snapshots(report_hour,generated_at,payload) "
                    "VALUES (%s,%s,%s)",
                    (clock["report_hour"], clock["generated_at"], Jsonb(report)),
                )
    typer.echo(json.dumps(report))


def _get_progress(db: ReportConnection, clock: Report, backfill_as_of: str) -> Report:
    hour = clock["report_hour"]
    history = db.execute("SELECT started_at FROM ops_monitor_history").fetchone()
    assert history is not None
    windows = []
    for name, start, end in (
        ("last_hour", hour - timedelta(hours=1), hour),
        ("yesterday_hour", hour - timedelta(hours=25), hour - timedelta(hours=24)),
        ("last_24_hours", hour - timedelta(hours=24), hour),
    ):
        counts = db.execute(
            "SELECT lane,status,sum(tasks)::bigint AS count FROM ops_monitor_task_hours "
            "WHERE time >= %s AND time < %s "
            "GROUP BY lane,status ORDER BY lane,status",
            (start, end),
        ).fetchall()
        windows.append(
            {
                "name": name,
                "from": start,
                "to": end,
                "history_complete": history["started_at"] <= start,
                "terminal_events": counts,
            }
        )
    tasks = _get_tasks(db)
    report = {
        "schema_version": 1,
        **clock,
        "backfill_as_of": backfill_as_of,
        "event_history_started_at": history["started_at"],
        "windows": windows,
        "tasks": tasks,
        "phase_etas": db.execute(
            "SELECT * FROM ops_monitor_phase_etas ORDER BY phase"
        ).fetchall(),
        "eta_scope": "Currently known ready/running tasks at the last 24-hour completion rate; excludes unresolved failed tasks and future discovery or splits.",
        "coverage": _get_coverage(db, None),
        "building_coverage": _get_coverage(db, "building"),
        "sources": _get_sources(db, _SOURCE_BACKLOG_LIMIT),
        "source_changes_today": db.execute(
            "SELECT platform,status,sum(sources)::bigint AS count FROM ops_monitor_source_hours "
            "WHERE time >= %s AND time < %s "
            "GROUP BY platform,status ORDER BY platform,status",
            (hour.replace(hour=0), clock["generated_at"]),
        ).fetchall(),
        "source_changes_today_history_complete": history["started_at"]
        <= hour.replace(hour=0),
        "source_actions": db.execute(
            "SELECT * FROM ops_monitor_source_changes WHERE occurred_at >= %s "
            "ORDER BY occurred_at,source_id",
            (hour.replace(hour=0),),
        ).fetchall(),
        "hosts": db.execute(
            "SELECT * FROM ops_monitor_hosts WHERE paused ORDER BY host"
        ).fetchall(),
        "storage": db.execute("SELECT * FROM ops_monitor_storage").fetchone(),
        "records_requests": db.execute(
            "SELECT * FROM ops_monitor_requests ORDER BY status"
        ).fetchall(),
        "records_request_actions": db.execute(
            "SELECT * FROM ops_monitor_request_actions WHERE "
            "next_followup_at <= %s OR due_at <= %s "
            "ORDER BY next_followup_at NULLS LAST,request_id",
            (clock["generated_at"].date(), clock["generated_at"].date()),
        ).fetchall(),
        "checks": db.execute(
            "SELECT * FROM ops_monitor_checks ORDER BY check_name"
        ).fetchall(),
        "reconciliation": db.execute(
            "SELECT * FROM ops_monitor_reconciliation"
        ).fetchone(),
    }
    # Normalize timestamps and exact SQL numerics once, before storing or echoing.
    return json.loads(json.dumps(report, default=str))  # type: ignore[no-any-return]
