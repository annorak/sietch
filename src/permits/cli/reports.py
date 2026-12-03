"""Report download progress and coverage of the issuer/permit checklist."""

import json
from collections import Counter
from typing import Annotated

import psycopg
import typer
from psycopg.rows import dict_row


def report_sources(ctx: typer.Context) -> None:
    """Show sources by platform and status, with the largest task backlogs first."""
    with psycopg.connect(
        ctx.obj.database_url.get_secret_value(),
        connect_timeout=10,
        row_factory=dict_row,
    ) as db:
        rows = db.execute(
            """
            SELECT s.source_id, s.platform, s.status, s.date_from, s.date_to,
                   s.last_success_at, count(t.task_id) AS tasks,
                   count(*) FILTER (WHERE t.status IN ('ready', 'running')) AS backlog,
                   count(*) FILTER (WHERE t.status IN ('dead', 'blocked')) AS failed_tasks
            FROM sources s LEFT JOIN tasks t USING (source_id)
            WHERE s.issuer_id IS NOT NULL
            GROUP BY s.source_id ORDER BY backlog DESC, s.source_id
            """
        ).fetchall()
    groups = Counter((row["platform"], row["status"]) for row in rows)
    typer.echo(
        json.dumps(
            {
                "by_platform_status": [
                    {"platform": platform, "status": status, "count": count}
                    for (platform, status), count in sorted(groups.items())
                ],
                "sources": rows,
            },
            default=str,
        )
    )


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
        tasks = db.execute(
            "SELECT lane, status, count(*) AS count FROM tasks "
            "GROUP BY lane, status ORDER BY lane, status"
        ).fetchall()
        rows = db.execute(
            """
            SELECT i.level, CASE WHEN i.level='federal' THEN 'US' ELSE i.state_code END AS state,
                   c.status, count(*) AS cells, count(i.population) AS known_population_cells,
                   coalesce(sum(i.population), 0) AS population
            FROM cells c JOIN issuers i USING (issuer_id)
            WHERE c.retired_at IS NULL AND (%(permit_type)s::text IS NULL OR c.permit_type=%(permit_type)s)
            GROUP BY i.level, state, c.status ORDER BY i.level, state, c.status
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

    typer.echo(
        json.dumps(
            {
                "tasks": tasks,
                "cells": cells,
                "coverage": coverage(total),
                "by_level_state": [
                    {"level": level, "state": state, **coverage(counts)}
                    for (level, state), counts in groups.items()
                ],
            }
        )
    )
