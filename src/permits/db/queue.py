"""Postgres task claims, leases and completion transactions."""

import json
import random
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from hashlib import sha256
from math import inf
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from psycopg import Connection
from psycopg.rows import class_row, dict_row
from psycopg.types.json import Jsonb
from pydantic import TypeAdapter

from permits.core.config import FinderLimits
from permits.core.discovery import DiscoveryBudget
from permits.core.models import (
    BuiltinFinder,
    Lane,
    Outcome,
    Result,
    Source,
    Task,
    TaskSpec,
    Verification,
)
from permits.db import ladder
from permits.db.discovery import (
    BUILTIN_FINDER_PLATFORMS,
    ISSUER_ROUTE_SQL,
    apply_verification,
    insert_candidates,
    settle_observations,
    verification_task,
    verifier_source,
)
from permits.db.finder_spend import set_finder_budget

_TASK = TypeAdapter(Task)
_VERIFY_SPEC = TypeAdapter(TaskSpec)
_BACKOFF_MINUTES = (1, 5, 30, 2 * 60, 6 * 60, 12 * 60, 24 * 60)
_MAX_TASK_BUDGET_SECONDS = 2**31 - 1
_LOCK_OWNED_TASK_SQL = """
    WITH owned AS MATERIALIZED (
        SELECT task_id, claim_deadline FROM tasks
        WHERE task_id=%s AND worker_id=%s AND status='running'
          AND claim_deadline=%s AND attempts=%s
        FOR UPDATE
    )
"""


@dataclass(frozen=True)
class _Policy:
    status: str
    streak: str | None = None
    stop: Outcome | None = None
    reset_streak: bool = False
    keep_candidates: bool = True


_POLICY = {
    ("source", "done"): _Policy("done"),
    ("source", "split"): _Policy("split"),
    ("source", "capped"): _Policy("blocked"),
    ("source", "retry"): _Policy("ready", keep_candidates=False),
    ("source", "exhausted"): _Policy("dead", keep_candidates=False),
    ("source", "blocked"): _Policy(
        "blocked", stop=Outcome.BLOCKED, keep_candidates=False
    ),
    ("source", "gone"): _Policy("dead", stop=Outcome.GONE, keep_candidates=False),
    ("source", "broken"): _Policy("dead", stop=Outcome.BROKEN, keep_candidates=False),
    ("item", "done"): _Policy("done", reset_streak=True),
    ("item", "split"): _Policy("split", reset_streak=True),
    ("item", "capped"): _Policy("blocked"),
    ("item", "retry"): _Policy("ready"),
    ("item", "exhausted"): _Policy("dead", "exhausted", Outcome.BROKEN),
    ("item", "blocked"): _Policy("dead", "blocked", Outcome.BLOCKED),
    ("item", "gone"): _Policy("dead", "gone", Outcome.GONE),
    ("item", "broken"): _Policy("dead", "broken", Outcome.BROKEN),
}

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
        task_budgets: Mapping[str, Mapping[str, int]] | None = None,
        finder_budgets: Mapping[BuiltinFinder, FinderLimits] | None = None,
        backfill_as_of: date | None = None,
        disabled_platforms: frozenset[str] = frozenset(),
        on_source_finished: Callable[[Connection, str], object] | None = None,
        on_source_verified: Callable[[Connection, str, "Queue", date], object]
        | None = None,
    ) -> None:
        """Use a worker-owned connection that is idle between queue operations."""
        if not 0 < max_claim_seconds < inf:
            raise ValueError("max_claim_seconds must be positive and finite")
        self._connection = connection
        self._max_claim_seconds = max_claim_seconds
        declared_budgets = {
            platform: dict(budgets)
            for platform, budgets in (task_budgets or {}).items()
        }
        for budgets in declared_budgets.values():
            if any(
                type(seconds) is not int or not 0 < seconds <= _MAX_TASK_BUDGET_SECONDS
                for seconds in budgets.values()
            ):
                raise ValueError(
                    "Connector task budgets must be positive PostgreSQL integer seconds"
                )
        self._task_budgets_json = json.dumps(declared_budgets)
        self._finder_budgets = dict.fromkeys(BuiltinFinder, FinderLimits())
        self._finder_budgets[BuiltinFinder.REGISTRY] = FinderLimits(request_limit=0)
        self._finder_budgets.update(finder_budgets or {})
        self._backfill_as_of = backfill_as_of
        self._disabled_platforms = sorted(disabled_platforms)
        self._on_source_finished = on_source_finished
        self._on_source_verified = on_source_verified

    def enqueue(
        self,
        source: Source,
        specs: list[TaskSpec],
        *,
        reopen_done: bool = False,
        finder_run_id: UUID | None = None,
    ) -> int:
        """Insert root tasks idempotently by source, kind and canonical params hash."""
        with self._connection.transaction():
            return self._insert_tasks(
                source,
                specs,
                parent_id=None,
                reopen_done=reopen_done,
                finder_run_id=finder_run_id,
            )

    def _enqueue_stage(
        self, source: Source, specs: list[TaskSpec], parent_id: int | None, run_id: UUID
    ) -> int:
        return self._insert_tasks(source, specs, parent_id, finder_run_id=run_id)

    def admit_discovery(
        self, issuer_id: str, episode: UUID, trigger: int | None = None
    ) -> int:
        if self._backfill_as_of is None:
            raise ValueError("Discovery admission requires BACKFILL_AS_OF")
        with self._connection.transaction():
            return ladder.admit(
                self._connection,
                self._enqueue_stage,
                episode,
                issuer_id,
                self._backfill_as_of,
                trigger,
            )

    def advance_discovery(self) -> int:
        with self._connection.transaction():
            return ladder.advance(self._connection, self._enqueue_stage)

    def reconcile_candidates(self, *, deferred_only: bool = False) -> int:
        """Dispatch saved verifier jobs and recover candidates that predate task tracking."""
        with self._connection.transaction():
            if (
                deferred_only
                and not self._connection.execute(
                    "SELECT 1 FROM candidates WHERE pending_verification IS NOT NULL UNION ALL "
                    "SELECT 1 FROM discovery_observations WHERE pending_verification IS NOT NULL LIMIT 1"
                ).fetchone()
            ):
                return 0
            source = verifier_source(self._connection, lock=True)
            if source.status != "active":
                return 0
            recovered = 0
            saved = self._connection.execute(
                "SELECT DISTINCT task_id,candidate_id,pending_verification FROM discovery_observations "
                "WHERE pending_verification IS NOT NULL ORDER BY task_id,candidate_id"
            ).fetchall()
            for task_id, candidate_id, payload in saved:
                spec = _VERIFY_SPEC.validate_python(payload)
                recovered += self._insert_tasks(source, [spec], task_id)
                self._connection.execute(
                    "UPDATE discovery_observations SET pending_verification=NULL WHERE task_id=%s "
                    "AND candidate_id=%s",
                    (task_id, candidate_id),
                )
            pending = "c.pending_verification IS NOT NULL"
            if not deferred_only:
                pending += (
                    " OR NOT EXISTS (SELECT 1 FROM tasks t "
                    "WHERE t.source_id='discovery-verify' "
                    "AND t.params->>'candidate_id'=c.candidate_id::text)"
                )
            rows = self._connection.execute(
                "SELECT candidate_id, pending_verification, pending_parent_task_id "
                f"FROM candidates c WHERE status='new' AND ({pending}) "
                "ORDER BY candidate_id FOR UPDATE OF c SKIP LOCKED"
            ).fetchall()
            batches: dict[int | None, list[TaskSpec]] = {}
            dispatched = []
            for candidate_id, snapshot, parent_id in rows:
                if snapshot is None:
                    spec = verification_task(self._connection, candidate_id, {}, [])
                else:
                    spec = _VERIFY_SPEC.validate_python(snapshot)
                    dispatched.append(candidate_id)
                batches.setdefault(parent_id, []).append(spec)
            inserted = sum(
                self._insert_tasks(source, specs, parent_id)
                for parent_id, specs in batches.items()
            )
            if dispatched:
                self._connection.execute(
                    "UPDATE candidates SET pending_verification=NULL, pending_parent_task_id=NULL "
                    "WHERE candidate_id=ANY(%s)",
                    (dispatched,),
                )
            return inserted + recovered

    def _insert_tasks(
        self,
        source: Source,
        specs: list[TaskSpec],
        parent_id: int | None,
        *,
        reopen_done: bool = False,
        owned_children: bool = False,
        finder_run_id: UUID | None = None,
    ) -> int:
        if not specs:
            return 0
        locked = self._connection.execute(
            "SELECT status FROM sources WHERE source_id=%s FOR NO KEY UPDATE",
            (source.source_id,),
        ).fetchone()
        if locked is None:
            raise ValueError(f"Unknown source {source.source_id}")
        (status,) = locked
        if (
            status != "active"
            and not (owned_children and status == "paused")
            and not (reopen_done and status == "done")
        ):
            raise ValueError(
                f"Cannot enqueue tasks on {status} source {source.source_id}"
            )
        hosts = set()
        rows = []
        if source.platform in BUILTIN_FINDER_PLATFORMS and finder_run_id is None:
            finder_run_id = uuid4()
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
                    spec.scope,
                    finder_run_id,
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
                                   host, lane, priority, expected_count, scope, finder_run_id)
                VALUES (%s, %s, %s::jsonb, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (source_id, kind, params_hash) DO NOTHING
                """,
                rows,
            )
            inserted = cur.rowcount
            if any("ladder" in spec.params for spec in specs):
                cur.execute(
                    """INSERT INTO discovery_work(episode_id,issuer_id,permit_type,stage,finder,task_id)
                    SELECT (t.params#>>'{ladder,episode}')::uuid,t.params#>>'{ladder,issuer}',p,
                           (t.params#>>'{ladder,stage}')::int,t.source_id,t.task_id
                    FROM tasks t CROSS JOIN LATERAL jsonb_array_elements_text(t.params#>'{ladder,types}') p
                    WHERE t.source_id=%s AND t.params_hash=ANY(%s) ON CONFLICT DO NOTHING""",
                    (source.source_id, [r[3] for r in rows]),
                )
            if inserted and finder_run_id is not None and not owned_children:
                self._snapshot_finder_budget(finder_run_id, source.platform)
            if inserted and status == "done":
                cur.execute(
                    "UPDATE sources SET status='active' WHERE source_id=%s",
                    (source.source_id,),
                )
            return inserted

    def _snapshot_finder_budget(self, run_id: UUID, platform: str) -> None:
        limits = self._finder_budgets[BuiltinFinder(platform)]
        set_finder_budget(
            self._connection,
            DiscoveryBudget(
                run_id, platform, limits.request_limit, limits.dollar_limit
            ),
            dollars_per_request=limits.dollars_per_request,
            daily_dollar_limit=limits.daily_dollar_limit,
        )

    def _legacy_finder_run(self, task_id: int) -> UUID:
        """Recover a pre-migration task's allowance from its same-source ancestry."""
        root_task_id, run_id = next(
            self._connection.execute(
                """
                WITH RECURSIVE ancestry AS (
                    SELECT task_id, parent_task_id, source_id, finder_run_id
                    FROM tasks WHERE task_id=%s
                    UNION ALL
                    SELECT p.task_id, p.parent_task_id, p.source_id, p.finder_run_id
                    FROM tasks p JOIN ancestry a
                        ON p.task_id=a.parent_task_id AND p.source_id=a.source_id
                    WHERE a.finder_run_id IS NULL
                )
                SELECT task_id, finder_run_id FROM ancestry ORDER BY task_id LIMIT 1
                """,
                (task_id,),
            )
        )
        return run_id or uuid5(
            NAMESPACE_URL, f"urn:permits:legacy-finder-task:{root_task_id}"
        )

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
                           now() + make_interval(secs => coalesce(
                               (%s::jsonb -> s.platform ->> t.kind)::integer, %s
                           )) AS claim_deadline
                    FROM tasks t
                    JOIN sources s ON s.source_id = t.source_id
                    JOIN hosts h ON h.host = t.host
                    WHERE t.lane = %s
                      AND (%s::bigint IS NULL OR t.task_id = %s)
                      AND """
                + CLAIMABLE_TASK_SQL
                + """
                    ORDER BY t.priority, t.next_attempt_at
                    LIMIT 1 FOR KEY SHARE OF s SKIP LOCKED FOR UPDATE OF t SKIP LOCKED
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
                    self._task_budgets_json,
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
            if (
                row
                and row["finder_run_id"] is None
                and row["source"]["platform"] in BUILTIN_FINDER_PLATFORMS
            ):
                run_id = self._legacy_finder_run(row["task_id"])
                self._snapshot_finder_budget(run_id, row["source"]["platform"])
                cur.execute(
                    "UPDATE tasks SET finder_run_id=%s WHERE task_id=%s",
                    (run_id, row["task_id"]),
                )
                row["finder_run_id"] = run_id
            if row and "ladder" in row["params"]:
                cur.execute(
                    "INSERT INTO discovery_claims(task_id,claim_deadline) VALUES (%s,%s)",
                    (row["task_id"], row["claim_deadline"]),
                )
            return _TASK.validate_python(row) if row is not None else None

    def heartbeat(self, task: Task) -> bool:
        """Extend an owned running lease. False tells the worker to stop."""
        with self._connection.transaction():
            updated = self._connection.execute(
                _LOCK_OWNED_TASK_SQL
                + """
                UPDATE tasks t SET lease_until = least(
                    clock_timestamp() + interval '15 minutes', owned.claim_deadline
                )
                FROM owned WHERE t.task_id=owned.task_id
                  AND clock_timestamp() < owned.claim_deadline
                """,
                (task.task_id, task.worker_id, task.claim_deadline, task.attempts),
            )
            return updated.rowcount == 1

    def postpone(self, task: Task, until: datetime) -> bool:
        """Refund and postpone an owned claim. Return false if ownership changed."""
        with self._connection.transaction():
            updated = self._connection.execute(
                _LOCK_OWNED_TASK_SQL
                + """
                UPDATE tasks t SET status = 'ready', attempts = attempts - 1,
                    worker_id = NULL, lease_until = NULL, claim_deadline = NULL,
                    next_attempt_at = %s
                FROM owned WHERE t.task_id=owned.task_id
                  AND clock_timestamp() < owned.claim_deadline
                """,
                (
                    task.task_id,
                    task.worker_id,
                    task.claim_deadline,
                    task.attempts,
                    until,
                ),
            )
            if updated.rowcount and "ladder" in task.params:
                self._end_discovery_claim(task, "postponed", "host unavailable")
            return updated.rowcount == 1

    def move_to_browser(self, task: Task) -> bool:
        """Return this same owned task to the queue for the browser worker."""
        with self._connection.transaction():
            updated = self._connection.execute(
                _LOCK_OWNED_TASK_SQL
                + """
                UPDATE tasks t SET lane = 'browser', status = 'ready', attempts = attempts - 1,
                    worker_id = NULL, lease_until = NULL, claim_deadline = NULL,
                    next_attempt_at = now()
                FROM owned WHERE t.task_id=owned.task_id
                  AND lane <> 'browser' AND clock_timestamp() < owned.claim_deadline
                """,
                (task.task_id, task.worker_id, task.claim_deadline, task.attempts),
            )
            return updated.rowcount == 1

    def finish(self, task: Task, result: Result) -> bool:
        """Commit outcome effects atomically. Return false if ownership changed."""
        with self._connection.transaction():
            owned = self._connection.execute(
                """
                WITH locked_source AS MATERIALIZED (
                    SELECT source_id FROM sources WHERE source_id=%s FOR NO KEY UPDATE
                ), owned AS MATERIALIZED (
                    SELECT t.scope, t.plain_403_count, t.attempts, t.max_attempts,
                        t.claim_deadline
                    FROM locked_source JOIN tasks t USING (source_id)
                    WHERE t.task_id=%s AND t.worker_id=%s AND t.claim_deadline=%s
                        AND t.status='running' AND t.attempts=%s
                    FOR UPDATE OF t
                )
                SELECT scope, plain_403_count, attempts, max_attempts FROM owned
                WHERE clock_timestamp() < claim_deadline
                """,
                (
                    task.source_id,
                    task.task_id,
                    task.worker_id,
                    task.claim_deadline,
                    task.attempts,
                ),
            ).fetchone()
            if owned is None:
                return False
            scope, previous_403s, attempts, max_attempts = owned
            outcome = result.outcome
            if outcome is not Outcome.DONE and not result.note.strip():
                raise ValueError(f"{outcome.name} requires a note")
            if outcome is Outcome.SPLIT:
                if not result.next_tasks:
                    raise ValueError("SPLIT requires children")
                if any(
                    c.kind == task.kind and c.params == task.params
                    for c in result.next_tasks
                ):
                    raise ValueError(
                        "A split child must cover a smaller slice than its parent"
                    )
            count_403 = previous_403s + 1 if result.plain_403 else 0
            if count_403 == 3:
                outcome = Outcome.BLOCKED
            verdict = (
                "exhausted"
                if outcome is Outcome.RETRY and attempts >= max_attempts
                else outcome.value
            )
            policy = _POLICY[scope, verdict]
            delay = (
                _retry_delay(attempts, result.retry_after_s)
                if policy.status == "ready"
                else None
            )
            self._connection.execute(
                """
                UPDATE tasks SET status=%(status)s, outcome=%(outcome)s,
                    saved_count=%(saved)s, month_counts=%(months)s, reconciliation=%(reconciliation)s,
                    expected_count=coalesce(%(expected)s, expected_count),
                    last_error=%(error)s, plain_403_count=%(count_403)s, finder_report=%(finder_report)s,
                    next_attempt_at=coalesce(now() + %(delay)s::interval, next_attempt_at),
                    finished_at=CASE WHEN %(status)s::task_status = 'ready' THEN NULL ELSE now() END,
                    worker_id=NULL, lease_until=NULL, claim_deadline=NULL
                WHERE task_id=%(id)s
                """,
                {
                    "status": policy.status,
                    "outcome": outcome.value,
                    "saved": result.saved_count,
                    "reconciliation": Jsonb(result.reconciliation)
                    if result.reconciliation is not None
                    else None,
                    "months": Jsonb(result.month_counts)
                    if result.month_counts is not None
                    else None,
                    "expected": result.expected_count,
                    "error": None if outcome is Outcome.DONE else result.note,
                    "finder_report": Jsonb(result.finder_report)
                    if result.finder_report is not None
                    else None,
                    "delay": delay,
                    "id": task.task_id,
                    "count_403": count_403,
                },
            )
            self._apply_policy(task, policy, result.note)
            if "ladder" in task.params:
                self._end_discovery_claim(task, verdict, result.note)
            verifier = None
            if result.candidates and policy.keep_candidates:
                verifier = verifier_source(self._connection, lock=True)
            if outcome is Outcome.DONE:
                self._connection.execute(
                    """
                    WITH success AS (
                        UPDATE sources SET last_success_at=greatest(last_success_at, now())
                        WHERE source_id=%s
                    )
                    UPDATE hosts SET consecutive_failures=0
                    WHERE host=%s AND consecutive_failures<>0 AND NOT %s
                    """,
                    (
                        task.source_id,
                        task.host,
                        result.verification is not None and result.verification.blocked,
                    ),
                )
            if task.source.platform == "discovery-verify":
                if policy.status != "ready":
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
                        self._connection,
                        task,
                        verification,
                        self._backfill_as_of,
                        self._plan_verified_source,
                    )
            else:
                if verifier is not None:
                    candidates = result.candidates
                    if "ladder" in task.params:
                        candidates = [
                            replace(
                                c,
                                status="needs_review",
                                reject_reason="Uncertain issuer, permit type or confidence",
                            )
                            if c.status == "new"
                            and (
                                not c.cells
                                or c.issuer_id is None
                                or c.confidence is None
                                or c.confidence < 0.8
                            )
                            else c
                            for c in candidates
                        ]
                    specs = insert_candidates(self._connection, candidates, task=task)
                    if verifier.status == "active":
                        self._insert_tasks(verifier, specs, parent_id=task.task_id)
                    elif specs:
                        for spec in specs:
                            if spec.params.get("observation_task_id") is not None:
                                self._connection.execute(
                                    "UPDATE discovery_observations SET pending_verification=%s WHERE task_id=%s AND candidate_id=%s "
                                    "AND %s::jsonb @> jsonb_build_array(jsonb_build_array(issuer_id,permit_type))",
                                    (
                                        Jsonb(
                                            _VERIFY_SPEC.dump_python(spec, mode="json")
                                        ),
                                        task.task_id,
                                        spec.params["candidate_id"],
                                        Jsonb(spec.params["cells"]),
                                    ),
                                )
                        specs = [
                            s for s in specs if "observation_task_id" not in s.params
                        ]
                        self._connection.execute(
                            "UPDATE candidates c SET pending_verification=v.spec, pending_parent_task_id=%s "
                            "FROM jsonb_array_elements(%s) AS v(spec) "
                            "WHERE c.candidate_id=(v.spec #>> '{params,candidate_id}')::bigint",
                            (
                                task.task_id,
                                Jsonb(
                                    [
                                        _VERIFY_SPEC.dump_python(spec, mode="json")
                                        for spec in specs
                                    ]
                                ),
                            ),
                        )
                if outcome in (Outcome.DONE, Outcome.SPLIT):
                    children = result.next_tasks
                    if "ladder" in task.params:
                        children = [
                            replace(
                                spec,
                                params={**spec.params, "ladder": task.params["ladder"]},
                            )
                            for spec in children
                        ]
                    self._insert_tasks(
                        task.source,
                        children,
                        parent_id=task.task_id,
                        owned_children=True,
                        finder_run_id=task.finder_run_id,
                    )
            if policy.status != "ready":
                self._check_finished(task.source_id)
        result.outcome = outcome
        return True

    def _end_discovery_claim(self, task: Task, outcome: str, reason: str) -> None:
        self._connection.execute(
            "UPDATE discovery_claims SET outcome=%s,reason=%s "
            "WHERE task_id=%s AND claim_deadline=%s",
            (outcome, reason, task.task_id, task.claim_deadline),
        )

    def _plan_verified_source(self, source_id: str) -> None:
        if self._on_source_verified is None or self._backfill_as_of is None:
            raise ValueError(
                "Verifying a source requires its planner and BACKFILL_AS_OF"
            )
        self._on_source_verified(
            self._connection, source_id, self, self._backfill_as_of
        )

    def _apply_policy(self, task: Task, policy: _Policy, reason: str) -> None:
        """Under the source lock, count only terminal item transitions in commit order."""
        if task.scope == "item" and task.source.platform in (
            BuiltinFinder.WEBSITE,
            BuiltinFinder.SEARCH,
        ):
            # Each F4 item belongs to an independent issuer website. Its terminal
            # task and report record the failure; other websites remain runnable.
            return
        if policy.reset_streak:
            self._connection.execute(
                "UPDATE sources SET item_failure_count=0, item_failure_kind=NULL "
                "WHERE source_id=%s AND item_failure_count<>0",
                (task.source_id,),
            )
        elif policy.streak is not None:
            updated = self._connection.execute(
                "UPDATE sources SET item_failure_count=CASE WHEN item_failure_kind=%(kind)s "
                "THEN item_failure_count+1 ELSE 1 END, item_failure_kind=%(kind)s "
                "WHERE source_id=%(source)s AND "
                "(item_failure_kind IS DISTINCT FROM %(kind)s OR item_failure_count<10) "
                "RETURNING item_failure_count",
                {"source": task.source_id, "kind": policy.streak},
            ).fetchone()
            if updated != (10,):
                return
        if policy.stop is not None:
            self._stop_source(task, policy.stop, reason)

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

    def _stop_source(self, task: Task, outcome: Outcome, reason: str) -> None:
        source = task.source
        changed = self._connection.execute(
            """
            WITH stopping AS MATERIALIZED (
                SELECT source_id FROM sources
                WHERE source_id=%(source_id)s AND status<>%(status)s::source_status
                FOR UPDATE
            )
            UPDATE sources s SET status=%(status)s::source_status
            FROM stopping WHERE s.source_id=stopping.source_id
            """,
            {"status": outcome.value, "source_id": source.source_id},
        )
        if changed.rowcount == 0:
            return
        self._connection.execute(
            "UPDATE tasks SET status='dead', last_error='source_stopped', stopped_by_task_id=%s, "
            "outcome=NULL, finished_at=now(), worker_id=NULL, lease_until=NULL, claim_deadline=NULL "
            "WHERE source_id=%s AND status IN ('ready','running')",
            (task.task_id, source.source_id),
        )
        if source.platform == "discovery-verify":
            self._connection.execute(
                "UPDATE candidates c SET status='needs_review', reject_reason='source_stopped' "
                "FROM tasks t WHERE t.source_id=%s AND t.stopped_by_task_id=%s "
                "AND c.candidate_id=(t.params->>'candidate_id')::bigint AND c.status='new'",
                (source.source_id, task.task_id),
            )
            for stopped_id, params in self._connection.execute(
                "SELECT task_id,params FROM tasks WHERE stopped_by_task_id=%s "
                "AND params ? 'cells' AND (params ? 'observation_task_id' OR params ? 'review_revision')",
                (task.task_id,),
            ).fetchall():
                settle_observations(
                    self._connection,
                    stopped_id,
                    params,
                    "needs_review",
                    "source_stopped",
                )
        elif source.platform in BUILTIN_FINDER_PLATFORMS:
            self._connection.execute(
                "UPDATE discovery_claims a SET outcome='stopped',reason='source_stopped' FROM tasks t "
                "WHERE a.task_id=t.task_id AND t.stopped_by_task_id=%s AND a.outcome='running'",
                (task.task_id,),
            )
        if outcome is Outcome.BROKEN:
            self._connection.execute(
                "SELECT pg_notify('permits_source_broken', %s)", (str(task.task_id),)
            )
            return
        if outcome is Outcome.GONE:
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
                "reason": reason,
                "date_from": source.date_from,
                "date_to": source.date_to,
                "notes": f"Source {source.source_id}, task {task.task_id}: {reason}",
            },
        )

    def _rediscover_issuer(self, issuer_id: str, parent_id: int) -> None:
        episode = uuid4()
        if not self._dispatch_rediscovery(episode, issuer_id, parent_id):
            self._connection.execute(
                "INSERT INTO pending_rediscovery(episode_id, issuer_id, trigger_task_id) VALUES (%s,%s,%s)",
                (episode, issuer_id, parent_id),
            )

    def _dispatch_rediscovery(
        self, episode: UUID, issuer_id: str, parent_id: int
    ) -> bool:
        if self._backfill_as_of is not None:
            if not self._connection.execute(
                "SELECT 1 FROM sources WHERE source_id=%s AND status='active'",
                (BuiltinFinder.REGISTRY,),
            ).fetchone():
                return False
            self.admit_discovery(issuer_id, episode, parent_id)
            return (
                self._connection.execute(
                    "SELECT FROM discovery_work WHERE episode_id=%s AND stage=1 LIMIT 1",
                    (episode,),
                ).fetchone()
                is not None
            )
        with self._connection.cursor(row_factory=class_row(Source)) as cur:
            finders = cur.execute(
                "SELECT * FROM sources WHERE issuer_id IS NULL AND status='active' "
                f"AND {ISSUER_ROUTE_SQL} "
                "ORDER BY source_id FOR NO KEY UPDATE",
                (BUILTIN_FINDER_PLATFORMS,),
            ).fetchall()
        for finder in finders:
            route = finder.config["issuer_task"]
            assert isinstance(route, dict)
            kind, host = route["kind"], route["host"]
            assert isinstance(kind, str) and isinstance(host, str)
            spec = TaskSpec(
                kind=kind,
                params={"issuer_id": issuer_id, "rediscovery_id": str(episode)},
                lane="discovery",
                host=host,
                scope="item",
            )
            self._insert_tasks(
                finder,
                [spec],
                parent_id=parent_id,
                finder_run_id=episode
                if finder.platform in BUILTIN_FINDER_PLATFORMS
                else None,
            )
        return bool(finders)

    def reconcile_rediscovery(self) -> int:
        """Acknowledge an episode only in the transaction that schedules its original routes."""
        with self._connection.transaction():
            episodes = self._connection.execute(
                "SELECT episode_id, issuer_id, trigger_task_id FROM pending_rediscovery "
                "ORDER BY episode_id FOR UPDATE SKIP LOCKED"
            ).fetchall()
            admitted = [
                episode
                for episode, issuer, trigger in episodes
                if self._dispatch_rediscovery(episode, issuer, trigger)
            ]
            if not admitted:
                return 0
            self._connection.execute(
                "DELETE FROM pending_rediscovery WHERE episode_id=ANY(%s)",
                (admitted,),
            )
            return len(admitted)

    def reap(self) -> int:
        """Release expired claims in source order and account for each exhausted item."""
        with self._connection.transaction():
            sources = self._connection.execute(
                "SELECT DISTINCT source_id FROM tasks WHERE status='running' AND lease_until<now() "
                "ORDER BY source_id"
            ).fetchall()
        count = 0
        for (source_id,) in sources:
            with self._connection.transaction():
                self._connection.execute(
                    "SELECT source_id FROM sources WHERE source_id=%s FOR NO KEY UPDATE",
                    (source_id,),
                )
                with self._connection.cursor(row_factory=dict_row) as cur:
                    expired = cur.execute(
                        "SELECT t.*, to_jsonb(s) AS source FROM tasks t JOIN sources s USING(source_id) "
                        "WHERE t.source_id=%s AND t.status='running' AND t.lease_until<now() "
                        "ORDER BY t.task_id FOR UPDATE OF t",
                        (source_id,),
                    ).fetchall()
                exhausted = False
                for row in expired:
                    task = _TASK.validate_python(row)
                    is_final = task.attempts >= task.max_attempts
                    updated = self._connection.execute(
                        "UPDATE tasks SET status=CASE WHEN %(final)s THEN 'dead'::task_status "
                        "ELSE 'ready'::task_status END, worker_id=NULL, lease_until=NULL, claim_deadline=NULL, "
                        "last_error='lease expired', next_attempt_at=now(), finished_at=CASE WHEN %(final)s THEN now() END, "
                        "outcome=CASE WHEN %(final)s THEN 'retry' ELSE outcome END "
                        "WHERE task_id=%(id)s AND status='running'",
                        {"final": is_final, "id": task.task_id},
                    )
                    if not updated.rowcount:
                        continue
                    count += 1
                    if "ladder" in task.params:
                        self._end_discovery_claim(task, "expired", "lease expired")
                    if not is_final:
                        continue
                    exhausted = True
                    if task.source.platform == "discovery-verify":
                        self._connection.execute(
                            "UPDATE candidates SET status='needs_review', "
                            "reject_reason='Verification lease expired after maximum attempts' "
                            "WHERE candidate_id=%s AND status='new'",
                            (task.params["candidate_id"],),
                        )
                        if "cells" in task.params:
                            settle_observations(
                                self._connection,
                                task.task_id,
                                task.params,
                                "needs_review",
                                "Verification lease expired after maximum attempts",
                            )
                    self._apply_policy(
                        task, _POLICY[task.scope, "exhausted"], "lease expired"
                    )
                if exhausted:
                    self._check_finished(source_id)
        return count
