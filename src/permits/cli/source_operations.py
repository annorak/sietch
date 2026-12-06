"""Operator source declarations and planning using the existing discovery queue."""

import re
from dataclasses import replace
from datetime import date

from psycopg import Connection
from psycopg.rows import class_row

from permits.connectors.registry import build_registry
from permits.core.config import DEFAULT_EMPTY_MONTH_NEIGHBOR_THRESHOLD
from permits.core.models import Source
from permits.core.source_registry import RegistryEntry
from permits.db.discovery import insert_candidates, verification_task, verifier_source
from permits.db.queue import Queue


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


def add_source(db: Connection, entry: RegistryEntry, queue: Queue) -> str:
    """Save declarations or amend terminal manual candidates without a source row."""
    if entry.platform not in build_registry():
        raise ValueError(f"Unsupported platform {entry.platform}")
    with db.transaction():
        verifier = verifier_source(db)
        get_source(db, verifier.source_id, lock=True)
        publisher = db.execute(
            "SELECT issuer_id FROM issuers WHERE issuer_id=%s FOR UPDATE",
            (entry.issuer_id,),
        ).fetchone()
        if publisher is None:
            raise ValueError(f"Unknown publishing issuer {entry.issuer_id}")
        expected = {(cell.issuer_id, cell.permit_type) for cell in entry.cells}
        cells = set(
            db.execute(
                "SELECT issuer_id, permit_type FROM cells WHERE issuer_id=ANY(%s) "
                "AND retired_at IS NULL",
                (sorted({issuer for issuer, _ in expected}),),
            )
        )
        if missing := expected - cells:
            raise ValueError(f"Unknown or retired cells: {sorted(missing)}")
        row = db.execute(
            "SELECT candidate_id, platform_guess, finder FROM candidates "
            "WHERE issuer_id=%s AND url=%s",
            (entry.issuer_id, entry.url),
        ).fetchone()
        if row is not None:
            candidate_id, platform, finder = row
            probes = db.execute(
                "SELECT task_id, status, params FROM tasks WHERE source_id='discovery-verify' "
                "AND params->>'candidate_id'=%s ORDER BY task_id DESC FOR UPDATE",
                (str(candidate_id),),
            ).fetchall()
            candidate = db.execute(
                "SELECT status FROM candidates WHERE candidate_id=%s FOR UPDATE",
                (candidate_id,),
            ).fetchone()
            assert candidate is not None
            if (
                not probes
                or platform != entry.platform
                or finder != "operator-declaration"
            ):
                raise ValueError(
                    "Existing candidate has different or unrecorded declaration evidence"
                )
            previous_id, _, params = probes[0]
            if (
                params["config"] == entry.config
                and {tuple(cell) for cell in params["cells"]} == expected
            ):
                return f"discovery-{candidate_id}"
            materialized = db.execute(
                "SELECT 1 FROM sources WHERE source_id=%s",
                (f"discovery-{candidate_id}",),
            ).fetchone()
            if (
                candidate[0] not in {"rejected", "needs_review"}
                or materialized is not None
                or any(status in {"ready", "running"} for _, status, _ in probes)
            ):
                raise ValueError(
                    "Existing candidate has different config or cells; only terminal unverified manual declarations can be amended"
                )
            spec = verification_task(db, candidate_id, entry.config, sorted(expected))
            spec = replace(
                spec, params=spec.params | {"declaration_revision": previous_id}
            )
            queue.enqueue(verifier, [spec])
            db.execute(
                "UPDATE candidates SET status='new', reject_reason=NULL WHERE candidate_id=%s",
                (candidate_id,),
            )
            return f"discovery-{candidate_id}"
        specs = insert_candidates(
            db, [replace(entry.candidate(), finder="operator-declaration")]
        )
        if not specs:
            raise ValueError(
                "Candidate was concurrently created; inspect its declaration before retrying"
            )
        queue.enqueue(verifier, specs)
        return f"discovery-{specs[0].params['candidate_id']}"


def verify_source(db: Connection, source_id: str) -> str:
    """Retry an existing declaration probe without altering its identity or evidence."""
    match = re.fullmatch(r"discovery-([1-9][0-9]*)", source_id)
    if match is None:
        raise ValueError(
            "Verification requires the discovery-N ID returned by sources add"
        )
    candidate_id = int(match[1])
    with db.transaction():
        verifier = get_source(db, "discovery-verify", lock=True)
        db.execute(
            "SELECT i.issuer_id FROM issuers i JOIN candidates c USING (issuer_id) "
            "WHERE c.candidate_id=%s FOR UPDATE OF i",
            (candidate_id,),
        ).fetchone()

        tasks = db.execute(
            "SELECT task_id, status FROM tasks WHERE source_id='discovery-verify' "
            "AND params->>'candidate_id'=%s ORDER BY task_id DESC LIMIT 1 FOR UPDATE",
            (str(candidate_id),),
        ).fetchall()
        if not tasks:
            raise ValueError("Candidate has no durable verification task")
        task_id, status = tasks[0]
        if status in {"running", "ready"}:
            return "running" if status == "running" else "queued"
        row = db.execute(
            "SELECT status FROM candidates WHERE candidate_id=%s FOR UPDATE",
            (candidate_id,),
        ).fetchone()
        if row is None:
            raise ValueError(f"Unknown candidate for {source_id}")
        if row[0] == "verified":
            return "verified"
        if verifier.status != "active":
            raise ValueError(f"Cannot retry verification on {verifier.status} source")
        db.execute(
            "UPDATE tasks SET status='ready', attempts=0, next_attempt_at=now(), "
            "worker_id=NULL, lease_until=NULL, claim_deadline=NULL, finished_at=NULL, "
            "outcome=NULL, last_error=NULL, plain_403_count=0, stopped_by_task_id=NULL WHERE task_id=%s",
            (task_id,),
        )
        db.execute(
            "UPDATE candidates SET status='new', reject_reason=NULL WHERE candidate_id=%s",
            (candidate_id,),
        )
        return "queued"


def plan_source(db: Connection, source_id: str, queue: Queue, cutoff: date) -> int:
    """Enqueue only missing roots without resetting completed or in-flight work."""
    with db.transaction():
        source = get_source(db, source_id, lock=True)
        if source.status not in {"active", "done"}:
            raise ValueError(f"Cannot plan {source.status} source {source_id}")
        connector = build_registry().get(source.platform)
        if connector is None:
            raise ValueError(f"Unsupported platform {source.platform}")
        if source.date_to is not None and source.date_to > cutoff:
            raise ValueError(
                "Source date_to exceeds BACKFILL_AS_OF; review existing tasks before changing its range"
            )
        source = replace(source, date_to=source.date_to or cutoff)
        specs = connector.plan(source)
        db.execute(
            "UPDATE sources SET date_to=%s WHERE source_id=%s",
            (source.date_to, source_id),
        )
        inserted = queue.enqueue(source, specs, reopen_done=True)
        if inserted and source.status == "done":
            from permits.checks.tier1 import refresh_cells

            refresh_cells(db, source_id)
        return inserted


def set_source_paused(
    db: Connection,
    source_id: str,
    *,
    paused: bool,
    reason: str | None = None,
    empty_month_neighbor_threshold: int = DEFAULT_EMPTY_MONTH_NEIGHBOR_THRESHOLD,
) -> str:
    """Change claim eligibility and attach an operator reason to the status event."""
    with db.transaction():
        source = get_source(db, source_id, lock=True)
        if paused and source.status not in {"active", "paused"}:
            raise ValueError(f"Cannot pause {source.status} source")
        if not paused and source.status == "done":
            raise ValueError("Cannot resume done source; reopen the intended tasks")
        reason = reason.strip() if reason else None
        if not paused and source.status in {"gone", "blocked"} and not reason:
            raise ValueError(f"Cannot resume {source.status} source without --reason")
        status = "paused" if paused else "active"
        db.execute(
            "UPDATE sources SET status=%s WHERE source_id=%s",
            (status, source_id),
        )
        if reason and source.status != status:
            db.execute(
                "UPDATE ops_source_events SET reason=%s WHERE event_id=("
                "SELECT max(event_id) FROM ops_source_events WHERE source_id=%s)",
                (reason, source_id),
            )
        if not paused:
            terminal = db.execute(
                "SELECT count(*), count(*) FILTER (WHERE status IN ('ready', 'running')) "
                "FROM tasks WHERE source_id=%s",
                (source_id,),
            ).fetchone()
            assert terminal is not None
            if terminal[0] and not terminal[1]:
                from permits.checks.tier1 import run_tier1

                run_tier1(
                    db,
                    source_id,
                    empty_month_neighbor_threshold=empty_month_neighbor_threshold,
                )
        return get_source(db, source_id).status
