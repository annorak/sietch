"""Postgres task claims, leases and completion transactions."""

import json
import random
from collections.abc import Callable
from datetime import date, datetime, timedelta
from hashlib import sha256
from math import inf
from uuid import uuid4

from psycopg import Connection
from psycopg.rows import class_row, dict_row
from psycopg.types.json import Jsonb
from pydantic import TypeAdapter

from permits.core.models import (
    Lane,
    Outcome,
    Result,
    Source,
    Task,
    TaskSpec,
    Verification,
)
from permits.db.discovery import (
    apply_verification,
    insert_candidates,
    verification_task,
    verifier_source,
)

_TASK = TypeAdapter(Task)
_BACKOFF_MINUTES = (1, 5, 30, 2 * 60, 6 * 60, 12 * 60, 24 * 60)

# Shared with the operations snapshot. Parameters are the disabled platform list twice.
CLAIMABLE_TASK_SQL = """
    t.status = 'ready'
    AND t.attempts < t.max_attempts AND t.next_attempt_at <= now()
    AND s.status = 'active'
    AND NOT (s.platform = ANY(%s::text[]))
    AND NOT (s.platform = 'discovery-verify'
             AND coalesce(t.params->>'platform_guess', '') = ANY(%s::text[]))
    AND NOT h.manual_hold
    AND (h.paused_until IS NULL OR h.paused_until <= now())
    AND h.next_slot_at <= now() + interval '5 seconds'
"""


def _retry_delay(attempt: int, retry_after_s: int | None) -> timedelta:
    if retry_after_s is not None:
        return timedelta(seconds=max(0, min(retry_after_s, 24 * 60 * 60)))
    minutes = _BACKOFF_MINUTES[min(attempt, len(_BACKOFF_MINUTES)) - 1]
    return timedelta(minutes=minutes * random.uniform(0.8, 1.2))


class Queue:
    """Own the transaction that changes a task and all of its dependent rows."""

    def __init__(
        self,
        connection: Connection,
        *,
        max_claim_seconds: int,
        backfill_as_of: date | None = None,
        disabled_platforms: frozenset[str] = frozenset(),
        on_source_finished: Callable[[Connection, str], object] | None = None,
    ) -> None:
        """Use a worker-owned connection that is idle between queue operations."""
        if not 0 < max_claim_seconds < inf:
            raise ValueError("max_claim_seconds must be positive and finite")
        self._connection = connection
        self._max_claim_seconds = max_claim_seconds
        self._backfill_as_of = backfill_as_of
        self._disabled_platforms = sorted(disabled_platforms)
        self._on_source_finished = on_source_finished

    def enqueue(self, source: Source, specs: list[TaskSpec]) -> int:
        """Insert root tasks idempotently by source, kind and canonical params hash."""
        with self._connection.transaction():
            return self._insert_tasks(source, specs, parent_id=None)

    def reconcile_candidates(self) -> int:
        """Schedule pre-upgrade new candidates that have no durable verifier task."""
        with self._connection.transaction():
            rows = self._connection.execute(
                "SELECT candidate_id FROM candidates c WHERE status = 'new' "
                "AND NOT EXISTS (SELECT 1 FROM tasks t "
                "WHERE t.source_id = 'discovery-verify' "
                "AND t.params->>'candidate_id' = c.candidate_id::text) "
                "ORDER BY candidate_id FOR UPDATE OF c SKIP LOCKED"
            ).fetchall()
            if not rows:
                return 0
            source = verifier_source(self._connection)
            specs = [
                verification_task(self._connection, row[0], {}, []) for row in rows
            ]
            self._insert_tasks(source, specs, parent_id=None)
            return len(specs)

    def _insert_tasks(
        self, source: Source, specs: list[TaskSpec], parent_id: int | None
    ) -> int:
        if not specs:
            return 0
        hosts = set()
        rows = []
        for spec in specs:
            host = spec.host or source.host
            if not host:
                raise ValueError(
                    f"Missing host for {spec.kind} task on {source.source_id}"
                )
            hosts.add(host)
            params = json.dumps(
                spec.params,
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
                allow_nan=False,
            )
            rows.append(
                (
                    source.source_id,
                    spec.kind,
                    params,
                    sha256(params.encode()).hexdigest(),
                    parent_id,
                    host,
                    spec.lane,
                    spec.priority,
                    spec.expected_count,
                )
            )

        with self._connection.cursor() as cur:
            cur.executemany(
                "INSERT INTO hosts (host) VALUES (%s) ON CONFLICT (host) DO NOTHING",
                ((host,) for host in sorted(hosts)),
            )
            cur.executemany(
                """
                INSERT INTO tasks (source_id, kind, params, params_hash, parent_task_id,
                                   host, lane, priority, expected_count)
                VALUES (%s, %s, %s::jsonb, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (source_id, kind, params_hash) DO NOTHING
                """,
                rows,
            )
            return cur.rowcount

    def claim(
        self, lane: Lane, worker_id: str, *, task_id: int | None = None
    ) -> Task | None:
        """Lease one eligible task from an active source and return its joined source."""
        with (
            self._connection.transaction(),
            self._connection.cursor(row_factory=dict_row) as cur,
        ):
            cur.execute(
                """
                WITH next_task AS (
                    SELECT t.task_id, to_jsonb(s) AS source,
                           now() + make_interval(secs => %s) AS claim_deadline
                    FROM tasks t
                    JOIN sources s ON s.source_id = t.source_id
                    JOIN hosts h ON h.host = t.host
                    WHERE t.lane = %s
                      AND (%s::bigint IS NULL OR t.task_id = %s)
                      AND """
                + CLAIMABLE_TASK_SQL
                + """
                    ORDER BY t.priority, t.next_attempt_at
                    LIMIT 1 FOR UPDATE OF t SKIP LOCKED
                )
                UPDATE tasks t
                SET status = 'running', attempts = t.attempts + 1, worker_id = %s,
                    claim_deadline = next_task.claim_deadline,
                    lease_until = least(
                        now() + interval '15 minutes', next_task.claim_deadline
                    )
                FROM next_task WHERE t.task_id = next_task.task_id
                RETURNING t.*, next_task.source
                """,
                (
                    self._max_claim_seconds,
                    lane,
                    task_id,
                    task_id,
                    self._disabled_platforms,
                    self._disabled_platforms,
                    worker_id,
                ),
            )
            row = cur.fetchone()
            return _TASK.validate_python(row) if row is not None else None

    def heartbeat(self, task: Task) -> bool:
        """Extend an owned running lease. False tells the worker to stop."""
        with self._connection.transaction():
            updated = self._connection.execute(
                """
                UPDATE tasks
                SET lease_until = least(now() + interval '15 minutes', claim_deadline)
                WHERE task_id = %s AND worker_id = %s AND status = 'running'
                  AND now() < claim_deadline
                """,
                (task.task_id, task.worker_id),
            )
            return updated.rowcount == 1

    def postpone(self, task: Task, until: datetime) -> bool:
        """Refund and postpone an owned claim. Return false if ownership changed."""
        with self._connection.transaction():
            updated = self._connection.execute(
                """
                UPDATE tasks SET status = 'ready', attempts = attempts - 1,
                    worker_id = NULL, lease_until = NULL, claim_deadline = NULL,
                    next_attempt_at = %s
                WHERE task_id = %s AND worker_id = %s AND status = 'running'
                """,
                (until, task.task_id, task.worker_id),
            )
            return updated.rowcount == 1

    def move_to_browser(self, task: Task) -> bool:
        """Return this same owned task to the queue for the browser worker."""
        with self._connection.transaction():
            updated = self._connection.execute(
                """
                UPDATE tasks SET lane = 'browser', status = 'ready', attempts = attempts - 1,
                    worker_id = NULL, lease_until = NULL, claim_deadline = NULL,
                    next_attempt_at = now()
                WHERE task_id = %s AND worker_id = %s AND status = 'running'
                  AND lane <> 'browser' AND now() < claim_deadline
                """,
                (task.task_id, task.worker_id),
            )
            return updated.rowcount == 1

    def finish(self, task: Task, result: Result) -> bool:
        """Commit outcome effects atomically. Return false if ownership changed."""
        outcome = result.outcome
        delay = None
        if outcome is Outcome.RETRY:
            status = "dead"
            if task.attempts < task.max_attempts:
                status = "ready"
                delay = _retry_delay(task.attempts, result.retry_after_s)
        elif outcome in (Outcome.GONE, Outcome.BROKEN):
            status = "dead"
        else:
            status = outcome.value

        with self._connection.transaction(), self._connection.cursor() as cur:
            if (
                self._on_source_finished is not None
                and task.source.issuer_id is not None
                and task.source.platform != "discovery-verify"
            ):
                cur.execute(
                    "SELECT source_id FROM sources WHERE source_id = %s FOR NO KEY UPDATE",
                    (task.source_id,),
                )
            cur.execute(
                """
                UPDATE tasks SET status = %(status)s::task_status, outcome = %(outcome)s,
                    saved_count = %(saved)s, month_counts = %(months)s,
                    expected_count = coalesce(%(expected)s, expected_count),
                    last_error = %(error)s,
                    next_attempt_at = coalesce(now() + %(delay)s::interval, next_attempt_at),
                    finished_at = CASE WHEN %(status)s::task_status = 'ready'
                                       THEN NULL ELSE now() END,
                    worker_id = NULL, lease_until = NULL, claim_deadline = NULL
                WHERE task_id = %(id)s AND worker_id = %(worker)s AND status = 'running'
                """,
                {
                    "status": status,
                    "outcome": outcome.value,
                    "saved": result.saved_count,
                    "months": Jsonb(result.month_counts)
                    if result.month_counts is not None
                    else None,
                    "expected": result.expected_count,
                    "error": None if outcome is Outcome.DONE else result.note,
                    "delay": delay,
                    "id": task.task_id,
                    "worker": task.worker_id,
                },
            )
            if cur.rowcount == 0:
                return False
            if outcome is not Outcome.DONE and not result.note.strip():
                raise ValueError(f"{outcome.name} requires a note")
            if outcome is Outcome.DONE:
                cur.execute(
                    "UPDATE sources SET last_success_at = greatest(last_success_at, now()) "
                    "WHERE source_id = %s",
                    (task.source.source_id,),
                )
                if not (
                    result.verification is not None and result.verification.blocked
                ):
                    cur.execute(
                        "UPDATE hosts SET consecutive_failures = 0 "
                        "WHERE host = %s AND consecutive_failures <> 0",
                        (task.host,),
                    )
            if task.source.platform == "discovery-verify":
                if status != "ready":
                    verification = result.verification
                    if verification is None and outcome is not Outcome.DONE:
                        verification = Verification(
                            status="rejected"
                            if outcome is Outcome.GONE
                            else "needs_review",
                            reason=result.note,
                            blocked=outcome is Outcome.BLOCKED,
                        )
                    if verification is None:
                        raise ValueError(
                            "A completed verification requires probe evidence"
                        )
                    apply_verification(
                        self._connection, task, verification, self._backfill_as_of
                    )
                return True
            if outcome is Outcome.RETRY:
                if status == "dead":
                    self._check_finished(task.source_id)
                return True
            if result.candidates and (
                outcome in (Outcome.DONE, Outcome.SPLIT)
                or result.failure_scope == "task"
            ):
                specs = insert_candidates(self._connection, result.candidates)
                if specs:
                    self._insert_tasks(
                        verifier_source(self._connection), specs, parent_id=task.task_id
                    )
            if outcome in (Outcome.BLOCKED, Outcome.GONE, Outcome.BROKEN):
                if result.failure_scope == "source":
                    self._stop_source(task, result)
                self._check_finished(task.source_id)
                return True
            if outcome is Outcome.SPLIT:
                if not result.next_tasks:
                    raise ValueError("SPLIT requires children")
                if any(
                    child.kind == task.kind and child.params == task.params
                    for child in result.next_tasks
                ):
                    raise ValueError(
                        "A split child must cover a smaller slice than its parent"
                    )

            self._insert_tasks(task.source, result.next_tasks, parent_id=task.task_id)
            self._check_finished(task.source_id)
            return True

    def _check_finished(self, source_id: str) -> None:
        if self._on_source_finished is None:
            return
        finished = self._connection.execute(
            "SELECT 1 FROM sources s WHERE s.source_id = %s AND s.issuer_id IS NOT NULL "
            "AND NOT EXISTS (SELECT 1 FROM tasks t WHERE t.source_id = s.source_id "
            "AND t.status IN ('ready', 'running'))",
            (source_id,),
        ).fetchone()
        if finished is not None:
            self._on_source_finished(self._connection, source_id)

    def _stop_source(self, task: Task, result: Result) -> None:
        source = task.source
        changed = self._connection.execute(
            """
            UPDATE sources SET status = %(status)s::source_status
            WHERE source_id = %(source_id)s AND status <> %(status)s::source_status
            """,
            {"status": result.outcome.value, "source_id": source.source_id},
        )
        if changed.rowcount == 0:
            return
        if result.outcome is Outcome.BROKEN:
            self._connection.execute(
                "SELECT pg_notify('permits_source_broken', %s)", (str(task.task_id),)
            )
            return
        if result.outcome is Outcome.GONE:
            if source.issuer_id is not None:
                self._rediscover_issuer(source.issuer_id, task.task_id)
            return

        self._connection.execute(
            """
            WITH affected AS (
                UPDATE cells c SET status = 'blocked', reason = %(reason)s, updated_at = now()
                FROM source_cells sc
                WHERE sc.source_id = %(source)s
                  AND c.retired_at IS NULL
                  AND (c.issuer_id, c.permit_type) = (sc.issuer_id, sc.permit_type)
                RETURNING c.issuer_id, c.permit_type
            ), drafts AS (
                SELECT issuer_id, array_agg(permit_type ORDER BY permit_type) AS permit_types
                FROM affected GROUP BY issuer_id
                UNION ALL
                SELECT %(publisher)s::text, ARRAY[]::text[]
                WHERE %(publisher)s::text IS NOT NULL AND NOT EXISTS (
                    SELECT 1 FROM source_cells WHERE source_id = %(source)s
                )
            )
            INSERT INTO records_requests (issuer_id, permit_types, date_from, date_to, notes)
            SELECT issuer_id, permit_types, %(date_from)s::date, %(date_to)s::date, %(notes)s
            FROM drafts
            """,
            {
                "source": source.source_id,
                "publisher": source.issuer_id,
                "reason": result.note,
                "date_from": source.date_from,
                "date_to": source.date_to,
                "notes": f"Source {source.source_id}, task {task.task_id}: {result.note}",
            },
        )

    def _rediscover_issuer(self, issuer_id: str, parent_id: int) -> None:
        with self._connection.cursor(row_factory=class_row(Source)) as cur:
            finders = cur.execute(
                "SELECT * FROM sources WHERE issuer_id IS NULL AND config ? 'issuer_task' "
                "ORDER BY source_id"
            ).fetchall()
        if not finders:
            raise ValueError(
                f"No finder has an issuer_task route for rediscovery of {issuer_id}"
            )

        episode = str(uuid4())
        for finder in finders:
            route = finder.config["issuer_task"]
            if not isinstance(route, dict):
                raise TypeError(f"{finder.source_id}: issuer_task must be an object")
            kind, host = route.get("kind"), route.get("host")
            if (
                not isinstance(kind, str)
                or not kind.strip()
                or not isinstance(host, str)
                or not host.strip()
            ):
                raise ValueError(
                    f"{finder.source_id}: issuer_task requires a kind and host"
                )
            spec = TaskSpec(
                kind=kind,
                params={"issuer_id": issuer_id, "rediscovery_id": episode},
                lane="discovery",
                host=host,
            )
            self._insert_tasks(finder, [spec], parent_id=parent_id)

    def reap(self) -> int:
        """Release expired leases, exhausting tasks at their attempt limit."""
        with self._connection.transaction():
            sources = (
                self._connection.execute(
                    "SELECT source_id FROM sources s WHERE s.issuer_id IS NOT NULL "
                    "AND EXISTS (SELECT 1 FROM tasks t WHERE t.source_id = s.source_id "
                    "AND t.status = 'running' AND t.lease_until < now()) "
                    "ORDER BY source_id FOR NO KEY UPDATE"
                ).fetchall()
                if self._on_source_finished is not None
                else []
            )
            row = self._connection.execute(
                """
                WITH expired AS (
                UPDATE tasks
                SET status = CASE WHEN attempts >= max_attempts THEN 'dead'::task_status
                                  ELSE 'ready'::task_status END,
                    worker_id = NULL, lease_until = NULL, claim_deadline = NULL,
                    last_error = 'lease expired', next_attempt_at = now(),
                    finished_at = CASE WHEN attempts >= max_attempts THEN now() END
                WHERE status = 'running' AND lease_until < now()
                RETURNING source_id, params, status
                ), candidates_updated AS (
                    UPDATE candidates c SET status = 'needs_review',
                        reject_reason = 'Verification lease expired after maximum attempts'
                    FROM expired e
                    WHERE e.source_id = 'discovery-verify' AND e.status = 'dead'
                      AND c.candidate_id = (e.params->>'candidate_id')::bigint
                      AND c.status = 'new'
                )
                SELECT count(*), array_agg(DISTINCT source_id) FILTER (WHERE status = 'dead') FROM expired
                """
            ).fetchone()
            assert row is not None
            for source_id in row[1] or []:
                if (source_id,) in sources:
                    self._check_finished(source_id)
            return int(row[0])
