"""Advance cell searches only after their pages, probes and reviews settle."""

from collections import defaultdict
from collections.abc import Callable
from datetime import date
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

from psycopg import Connection
from psycopg.rows import class_row, dict_row

from permits.core.models import BuiltinFinder as F
from permits.core.models import Params, Source, TaskSpec
from permits.db.discovery import PLAN_FAILURE_PREFIX, PLANNING_HOLD_SQL

STAGES = {
    1: (F.REGISTRY,),
    2: (F.SOCRATA, F.ARCGIS_ONLINE, F.ARCGIS_HUB, F.DATA_GOV),
    3: (F.CERTIFICATES, F.COMMON_CRAWL),
    4: (F.WEBSITE,),
    5: (F.SEARCH,),
}
type Enqueue = Callable[[Source, list[TaskSpec], int | None, UUID], int]

# All queries using these predicates bind the episode cell as e.
_PUBLIC_SOURCE = f"""EXISTS (
    SELECT FROM source_cells sc JOIN sources s USING(source_id)
    WHERE (sc.issuer_id,sc.permit_type)=(e.issuer_id,e.permit_type)
    AND (s.status IN ('active','done') OR {PLANNING_HOLD_SQL})
)"""
_PENDING = """(
    EXISTS (SELECT FROM discovery_work w JOIN tasks t USING(task_id)
        WHERE (w.episode_id,w.issuer_id,w.permit_type)=(e.episode_id,e.issuer_id,e.permit_type)
        AND (t.status IN ('ready','running') OR
             (t.status IN ('dead','blocked') AND NOT t.review_accepted)))
    OR EXISTS (SELECT FROM discovery_observations o JOIN candidates c USING(candidate_id)
        WHERE (o.issuer_id,o.permit_type)=(e.issuer_id,e.permit_type)
        AND (coalesce(o.evidence->>'status',c.status) IN ('new','needs_review')
            OR o.pending_verification IS NOT NULL))
    OR EXISTS (SELECT FROM candidates c WHERE
        (c.pending_verification #> '{params,cells}' @>
            jsonb_build_array(jsonb_build_array(e.issuer_id,e.permit_type)))
        OR (c.status IN ('new','needs_review') AND c.review_evidence->'cells' @>
            jsonb_build_array(jsonb_build_array(e.issuer_id,e.permit_type))
            AND NOT c.review_evidence ? 'observations'))
    OR EXISTS (SELECT FROM tasks v WHERE v.source_id='discovery-verify'
        AND (v.status IN ('ready','running') OR
             (v.status IN ('dead','blocked') AND NOT v.review_accepted))
        AND v.params->'cells' @>
            jsonb_build_array(jsonb_build_array(e.issuer_id,e.permit_type)))
)"""


def _schedule(
    db: Connection,
    enqueue: Enqueue,
    episode: UUID,
    issuer: str,
    types: list[str],
    stage: int,
    trigger: int | None,
) -> int:
    with db.cursor(row_factory=class_row(Source)) as cur:
        sources = {
            s.source_id: s
            for s in cur.execute(
                "SELECT * FROM sources WHERE source_id=ANY(%s) ORDER BY source_id FOR NO KEY UPDATE",
                (list(STAGES[stage]),),
            )
        }
    count = 0
    for finder in STAGES[stage]:
        source = sources.get(finder)
        if source is None or source.status != "active":
            reason = (
                "finder is not registered"
                if source is None
                else f"finder is {source.status}"
            )
            db.execute(
                "INSERT INTO discovery_work(episode_id,issuer_id,permit_type,stage,finder,reason) "
                "SELECT %s,%s,p,%s,%s,%s FROM unnest(%s::text[]) p ON CONFLICT DO NOTHING",
                (episode, issuer, stage, finder, reason, types),
            )
            continue
        route = source.config["issuer_task"]
        assert isinstance(route, dict) and isinstance(route["host"], str)
        host = route["host"]
        if finder == F.WEBSITE:
            (website,) = next(
                db.execute("SELECT website FROM issuers WHERE issuer_id=%s", (issuer,))
            )
            if website:
                try:
                    host = urlsplit(website).hostname or host
                except ValueError:
                    pass  # The finder records the malformed homepage in its report.
        groups = [[permit] for permit in types] if stage == 5 else [types]
        for group in groups:
            params: Params = {
                "issuer_id": issuer,
                "rediscovery_id": str(episode),
                "ladder": {
                    "episode": str(episode),
                    "issuer": issuer,
                    "types": [*group],
                    "stage": stage,
                },
            }
            if stage == 5:
                params["permit_type"] = group[0]
            count += enqueue(
                source,
                [
                    TaskSpec(
                        "issuer_search",
                        params,
                        host=host,
                        lane="discovery",
                        scope="item",
                    )
                ],
                trigger,
                episode,
            )
    return count


def admit(
    db: Connection,
    enqueue: Enqueue,
    episode: UUID,
    issuer: str,
    cutoff: date,
    trigger: int | None = None,
) -> int:
    """Lock target cells, open one current episode per cell and register F1 atomically."""
    rows = db.execute(
        """WITH affected AS (
            SELECT sc.issuer_id,sc.permit_type FROM tasks t JOIN source_cells sc USING(source_id)
            WHERE t.task_id=%(trigger)s::bigint
        )
        SELECT c.issuer_id,c.permit_type FROM cells c WHERE c.retired_at IS NULL
        AND (c.status IN ('expected','searching') OR
            (%(trigger)s::bigint IS NOT NULL AND c.status IN ('covered','partial','blocked')))
        AND (EXISTS (SELECT FROM affected a WHERE (a.issuer_id,a.permit_type)=(c.issuer_id,c.permit_type))
             OR (c.issuer_id=%(issuer)s AND NOT EXISTS(SELECT FROM affected)))
        ORDER BY c.issuer_id,c.permit_type FOR UPDATE OF c""",
        {"trigger": trigger, "issuer": issuer},
    ).fetchall()
    groups = defaultdict(list)
    for owner, permit in rows:
        inserted = db.execute(
            "INSERT INTO discovery_episode_cells(episode_id,issuer_id,permit_type,stage,disposition,backfill_as_of,trigger_task_id) "
            "VALUES (%s,%s,%s,1,'running',%s,%s) ON CONFLICT DO NOTHING RETURNING permit_type",
            (episode, owner, permit, cutoff, trigger),
        ).fetchone()
        if inserted:
            groups[owner].append(permit)
    count = 0
    for owner, types in groups.items():
        db.execute(
            "UPDATE cells SET status='searching',updated_at=now() WHERE issuer_id=%s "
            "AND permit_type=ANY(%s) AND status='expected'",
            (owner, types),
        )
        count += _schedule(db, enqueue, episode, owner, types, 1, trigger)
    return count


def advance(db: Connection, enqueue: Enqueue) -> int:
    """Serialize ready transitions and enqueue the next stage in the same transaction."""
    rows = db.execute(
        f"""SELECT e.episode_id,e.issuer_id,e.permit_type,e.stage,e.trigger_task_id,
                p.has_source,c.status,p.can_search
            FROM discovery_episode_cells e JOIN cells c USING(issuer_id,permit_type)
            CROSS JOIN LATERAL (SELECT {_PUBLIC_SOURCE} AS has_source,
                c.retired_at IS NULL AND (c.status IN ('expected','searching','covered','partial')
                    OR (e.trigger_task_id IS NOT NULL AND c.status='blocked')) AS can_search) p
            WHERE e.disposition IN ('running','review') AND
                (p.has_source OR NOT p.can_search
                OR (e.disposition='running' AND NOT {_PENDING}))
            ORDER BY e.issuer_id,e.permit_type FOR UPDATE OF e SKIP LOCKED""",
        (PLAN_FAILURE_PREFIX,),
    ).fetchall()
    groups = defaultdict(list)
    for episode, issuer, permit, stage, trigger, has_source, status, can_search in rows:
        if has_source:
            disposition = "verified"
        elif not can_search or (
            stage >= 5 and status in ("covered", "partial", "blocked")
        ):
            disposition = "closed"
        elif stage >= 5:
            disposition = "review"
            stage = 6
        else:
            stage += 1
            disposition = "running"
            groups[episode, issuer, stage, trigger].append(permit)
        db.execute(
            "UPDATE discovery_episode_cells SET stage=%s,disposition=%s "
            "WHERE episode_id=%s AND issuer_id=%s AND permit_type=%s",
            (stage, disposition, episode, issuer, permit),
        )
    for (episode, issuer, stage, trigger), types in groups.items():
        _schedule(db, enqueue, episode, issuer, types, stage, trigger)
    return len(rows)


def exhaustion_evidence(
    db: Connection, episode_id: UUID, issuer_id: str, permit_type: str
) -> dict[str, Any]:
    where = (episode_id, issuer_id, permit_type)
    with db.cursor(row_factory=dict_row) as cur:
        attempts = cur.execute(
            """SELECT w.stage,w.finder,w.task_id,t.kind,t.status,t.outcome,
                coalesce(w.reason,t.last_error) AS reason,t.finder_report,t.review_accepted,
                (SELECT jsonb_agg(jsonb_build_object('ran_at',a.ran_at,'outcome',a.outcome,
                    'reason',a.reason) ORDER BY a.ran_at) FROM discovery_claims a WHERE a.task_id=w.task_id) claims,
                (SELECT jsonb_agg(o.candidate_id ORDER BY o.candidate_id) FROM discovery_observations o
                    WHERE (o.task_id,o.issuer_id,o.permit_type)=(w.task_id,w.issuer_id,w.permit_type)) candidate_ids
                FROM discovery_work w LEFT JOIN tasks t USING(task_id)
                WHERE (w.episode_id,w.issuer_id,w.permit_type)=(%s,%s,%s)
                ORDER BY w.stage,w.finder,w.task_id""",
            where,
        ).fetchall()
        leads = cur.execute(
            """SELECT o.candidate_id,c.url,c.status,c.reject_reason,o.evidence
            FROM discovery_observations o JOIN candidates c USING(candidate_id)
            WHERE (o.episode_id,o.issuer_id,o.permit_type)=(%s,%s,%s)
            ORDER BY o.candidate_id,o.task_id""",
            where,
        ).fetchall()
        human = cur.execute(
            """SELECT action,reviewer,decided_at::text,rationale,evidence_urls,time_spent_seconds
            FROM review_decisions WHERE kind='exhausted_cell' AND subject_id=%s ORDER BY decision_id""",
            (f"{episode_id}:{issuer_id}:{permit_type}",),
        ).fetchall()
    return {"attempts": attempts, "candidates": leads, "human_decisions": human}


def confirm_absence(
    db: Connection,
    episode_id: UUID,
    issuer_id: str,
    permit_type: str,
    reviewer: str,
    reason: str,
    *,
    make_draft: Callable[..., int],
) -> int:
    where = (episode_id, issuer_id, permit_type)
    with db.transaction():
        cell = db.execute(
            "SELECT status,retired_at FROM cells WHERE issuer_id=%s AND permit_type=%s FOR UPDATE",
            (issuer_id, permit_type),
        ).fetchone()
        row = db.execute(
            "SELECT stage,disposition,request_id,backfill_as_of FROM discovery_episode_cells "
            "WHERE (episode_id,issuer_id,permit_type)=(%s,%s,%s) FOR UPDATE",
            where,
        ).fetchone()
        if row and row[2] is not None:
            return int(row[2])
        if (
            not row
            or row[:2] != (6, "review")
            or not cell
            or cell[1]
            or cell[0] not in ("searching", "expected")
        ):
            raise ValueError("Cell is no longer awaiting an absence decision")
        eligible = db.execute(
            f"SELECT NOT {_PUBLIC_SOURCE} AND NOT {_PENDING} FROM discovery_episode_cells e "
            "WHERE (episode_id,issuer_id,permit_type)=(%s,%s,%s)",
            (PLAN_FAILURE_PREFIX, *where),
        ).fetchone()
        if eligible != (True,):
            raise ValueError(
                "A public source or pending discovery decision prevents exhaustion"
            )
        request = make_draft(
            issuer_id=issuer_id,
            permit_types=[permit_type],
            date_from=None,
            date_to=row[3],
            operator=reviewer,
            note=reason,
        )
        db.execute(
            "UPDATE cells SET status='no_online_source',reason=%s,updated_at=now() "
            "WHERE issuer_id=%s AND permit_type=%s",
            (reason, issuer_id, permit_type),
        )
        db.execute(
            "UPDATE discovery_episode_cells SET disposition='closed',request_id=%s "
            "WHERE (episode_id,issuer_id,permit_type)=(%s,%s,%s)",
            (request, *where),
        )
        return request
