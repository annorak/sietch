"""Recover operator-selected tasks and refresh their coverage in one transaction."""

from datetime import date
from typing import Any

from psycopg import Connection
from psycopg.rows import dict_row

from permits.checks.tier1 import refresh_cells


def reopen_ids(
    tasks: list[dict[str, Any]], start: date | None, end: date | None
) -> list[int]:
    """Select terminal work overlapping a range, inheriting dates from ancestors."""
    by_id = {row["task_id"]: row for row in tasks}
    selected = []
    for task in tasks:
        if task["status"] not in {"done", "dead", "blocked"}:
            continue
        if start is None:
            selected.append(task["task_id"])
            continue
        assert end is not None
        ancestor = task
        while "from" not in ancestor["params"] or "to" not in ancestor["params"]:
            parent = ancestor["parent_task_id"]
            if parent not in by_id:
                raise ValueError("Undated tasks require --all rather than a date range")
            ancestor = by_id[parent]
        left = date.fromisoformat(ancestor["params"]["from"])
        right = date.fromisoformat(ancestor["params"]["to"])
        if left <= end and right >= start:
            selected.append(task["task_id"])
    return selected


def recover_tasks(
    db: Connection,
    *,
    task_id: int | None = None,
    source_id: str | None = None,
    outcome: str | None = None,
    reopen: bool = False,
    start: date | None = None,
    end: date | None = None,
) -> list[int]:
    """Reset terminal work once; leave existing claims and stopped sources alone."""
    if (task_id is None) == (source_id is None):
        raise ValueError("Supply one task ID or --source")
    if (start is None) != (end is None):
        raise ValueError("Supply an ordered --from and --to pair")
    if start is not None and end is not None and start > end:
        raise ValueError("Supply an ordered --from and --to pair")
    with db.transaction(), db.cursor(row_factory=dict_row) as cursor:
        if task_id is not None:
            task = cursor.execute(
                "SELECT source_id FROM tasks WHERE task_id=%s", (task_id,)
            ).fetchone()
            if task is None:
                raise ValueError(f"Unknown task {task_id}")
            source_id = task["source_id"]
        source = cursor.execute(
            "SELECT source_id, status, platform FROM sources WHERE source_id=%s FOR UPDATE",
            (source_id,),
        ).fetchone()
        if source is None:
            raise ValueError(f"Unknown source {source_id}")
        source_id = source["source_id"]
        if source["status"] in {"blocked", "gone"}:
            raise ValueError(
                "Blocked or gone sources require access review or rediscovery; use sources resume --reason"
            )
        if source["status"] == "broken":
            raise ValueError("Resume the repaired source before retrying its tasks")
        if source["platform"] == "discovery-verify":
            raise ValueError("Use sources verify to retry a verification task")
        predicate = "source_id=%s AND status='dead'"
        params: list[object] = [source_id]
        if task_id is not None:
            predicate += " AND task_id=%s"
            params.append(task_id)
        if outcome is not None:
            predicate += " AND outcome=%s"
            params.append(outcome)
        if reopen:
            running = cursor.execute(
                "SELECT 1 FROM tasks WHERE source_id=%s AND status='running' LIMIT 1",
                (source_id,),
            ).fetchone()
            if running is not None:
                raise ValueError(
                    "Pause the source and wait for running tasks before reopening"
                )
            predicate = "source_id=%s AND status IN ('done','dead','blocked')"
            params = [source_id]
            if start is not None:
                tasks = cursor.execute(
                    "SELECT task_id,status,params,parent_task_id FROM tasks "
                    "WHERE source_id=%s ORDER BY task_id",
                    (source_id,),
                ).fetchall()
                predicate += " AND task_id=ANY(%s)"
                params.append(reopen_ids(tasks, start, end))
        changed = cursor.execute(
            "UPDATE tasks SET status='ready', attempts=0, next_attempt_at=now(), "
            "worker_id=NULL, lease_until=NULL, claim_deadline=NULL, finished_at=NULL, "
            "outcome=NULL, last_error=NULL, saved_count=NULL, month_counts=NULL, "
            "scope=CASE WHEN kind='undated' AND %s THEN 'item' ELSE scope END, "
            "plain_403_count=0, stopped_by_task_id=NULL, review_accepted=false "
            f"WHERE {predicate} RETURNING task_id",
            [source["platform"] in {"socrata", "arcgis"}, *params],
        ).fetchall()
        ids = sorted(row["task_id"] for row in changed)
        if not ids:
            return []
        cursor.execute(
            "UPDATE sources SET status='active' WHERE source_id=%s AND status='done'",
            (source_id,),
        )
        refresh_cells(db, source["source_id"])
        return ids
