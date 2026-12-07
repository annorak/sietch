"""Plan collection roots inside the transaction that owns the source."""

from dataclasses import dataclass, replace
from datetime import date
from typing import TYPE_CHECKING, Literal

from psycopg import Connection
from psycopg.rows import class_row

from permits.checks.tier1 import refresh_cells
from permits.connectors.registry import build_registry, disabled_platforms
from permits.core.config import load_settings
from permits.core.models import Source
from permits.db.discovery import PLAN_FAILURE_PREFIX, PLANNING_HOLD_SQL

if TYPE_CHECKING:
    from permits.db.queue import Queue


@dataclass(frozen=True)
class PlanResult:
    added: int = 0
    error: str | None = None


def get_source(db: Connection, source_id: str, *, lock: bool = False) -> Source:
    with db.cursor(row_factory=class_row(Source)) as cursor:
        source = cursor.execute(
            "SELECT * FROM sources WHERE source_id=%s"
            + (" FOR UPDATE" if lock else ""),
            (source_id,),
        ).fetchone()
    if source is None:
        raise ValueError(f"Unknown or unverified source {source_id}")
    return source


def is_planning_hold(db: Connection, source_id: str) -> bool:
    return (
        db.execute(
            f"SELECT 1 FROM sources s WHERE s.source_id=%s AND {PLANNING_HOLD_SQL}",
            (source_id, PLAN_FAILURE_PREFIX),
        ).fetchone()
        is not None
    )


def set_event_reason(db: Connection, source_id: str, reason: str) -> None:
    db.execute(
        "UPDATE ops_source_events SET reason=%s, review_accepted=false WHERE event_id=("
        "SELECT max(event_id) FROM ops_source_events WHERE source_id=%s)",
        (reason, source_id),
    )


def _hold_for_review(db: Connection, source: Source, error: Exception) -> PlanResult:
    reason = PLAN_FAILURE_PREFIX + (str(error) or type(error).__name__)
    db.execute(
        "UPDATE sources SET status='paused' WHERE source_id=%s", (source.source_id,)
    )
    set_event_reason(db, source.source_id, reason)
    if source.status == "done":
        refresh_cells(db, source.source_id)
    return PlanResult(error=reason)


def plan_source(
    db: Connection,
    source_id: str,
    queue: "Queue",
    cutoff: date,
    *,
    mode: Literal["initial", "replan", "resume"] = "replan",
) -> PlanResult:
    """Add missing roots, or persist the planning error for an operator."""
    with db.transaction():
        source = get_source(db, source_id, lock=True)
        if mode == "initial" and (
            source.status != "active"
            or db.execute(
                "SELECT 1 FROM tasks WHERE source_id=%s LIMIT 1", (source_id,)
            ).fetchone()
        ):
            return PlanResult()
        if source.status not in {"active", "done"} and not (
            mode == "resume"
            and source.status == "paused"
            and is_planning_hold(db, source_id)
        ):
            raise ValueError(f"Cannot plan {source.status} source {source_id}")
        if source.issuer_id is None:
            raise ValueError(f"Use discovery scheduling for {source_id}")
        connector = build_registry().get(source.platform)
        if connector is None and source.platform in disabled_platforms(load_settings()):
            if mode == "initial":
                return PlanResult()
            raise ValueError(f"Unsupported platform {source.platform}")
        try:
            if connector is None:
                raise ValueError(f"Unsupported platform {source.platform}")
            if source.date_to is not None and source.date_to > cutoff:
                raise ValueError(
                    "Source date_to exceeds BACKFILL_AS_OF; review existing tasks before changing its range"
                )
            source = replace(source, date_to=source.date_to or cutoff)
            specs = connector.plan(source)
        except Exception as error:  # noqa: BLE001
            # Planning is local. Persist its diagnostic, but let storage failures roll back.
            return _hold_for_review(db, source, error)

        try:
            with db.transaction():
                if mode == "resume":
                    db.execute(
                        "UPDATE sources SET status='active' WHERE source_id=%s",
                        (source_id,),
                    )
                added = queue.enqueue(source, specs, reopen_done=True)
        except (ValueError, TypeError) as error:
            return _hold_for_review(db, source, error)
        db.execute(
            "UPDATE sources SET date_to=%s WHERE source_id=%s",
            (source.date_to, source_id),
        )
        if added and source.status == "done":
            refresh_cells(db, source_id)
        return PlanResult(added=added)
