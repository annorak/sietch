"""Human decisions against revisioned projections of native discovery records."""

import hashlib
import json
from dataclasses import replace
from typing import Any

from psycopg import Connection
from psycopg.rows import dict_row

from permits.core.config import Settings
from permits.core.models import Candidate
from permits.core.source_registry import RegistryEntry
from permits.db.discovery import (
    PLAN_FAILURE_PREFIX,
    insert_candidates,
    verification_task,
    verifier_source,
)
from permits.db.queue import Queue

type Row = dict[str, Any]

ACTIONS = {
    "candidate": ["verify", "reject", "defer"],
    "source": ["replan", "accept_failure", "defer"],
    "dead_item": ["retry", "accept_failure", "defer"],
    "exhausted_cell": ["submit_lead", "no_online_source", "defer"],
}


def _json(value: Any) -> str:
    return json.dumps(value, default=str, sort_keys=True, separators=(",", ":"))


def _fingerprint(value: Any) -> str:
    return hashlib.sha256(_json(value).encode()).hexdigest()


def _rows(db: Connection, sql: str, params: tuple[object, ...] = ()) -> list[Row]:
    with db.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(sql, params).fetchall()


def pending_reviews(db: Connection) -> list[Row]:
    """Read all four kinds from their owners, retaining context needed to act."""
    items: list[Row] = []
    for candidate in _rows(
        db,
        "SELECT * FROM candidates c WHERE status='needs_review' OR EXISTS (SELECT FROM discovery_observations o WHERE o.candidate_id=c.candidate_id AND o.evidence->>'status'='needs_review') ORDER BY candidate_id",
    ):
        probes = _rows(
            db,
            "SELECT task_id,status,params,last_error FROM tasks WHERE source_id='discovery-verify' AND params->>'candidate_id'=%s ORDER BY task_id",
            (str(candidate["candidate_id"]),),
        )
        observation = candidate["review_evidence"]
        observations = _rows(
            db,
            "SELECT o.*,t.finder_report FROM discovery_observations o LEFT JOIN tasks t USING(task_id) WHERE candidate_id=%s ORDER BY episode_id,issuer_id,permit_type,task_id",
            (candidate["candidate_id"],),
        )
        unresolved = [
            row
            for row in observations
            if row["evidence"].get("status") == "needs_review"
        ]
        params = probes[-1]["params"] if probes else observation
        reason = candidate["reject_reason"] or "Candidate evidence needs review"
        if unresolved:
            latest = max(unresolved, key=lambda row: row["task_id"] or 0)["evidence"]
            params = (
                latest["observations"][-1]
                if latest.get("observations")
                else observation
            )
            reason = latest.get("reason") or reason
        items.append(
            _item(
                "candidate",
                str(candidate["candidate_id"]),
                reason,
                params.get("cells", []),
                {
                    "candidate": candidate,
                    "verification_tasks": probes,
                    "observation": observation,
                    "observations": observations,
                    "review_params": params,
                },
            )
        )
    for source in _rows(
        db,
        "SELECT s.*, e.reason AS review_reason, e.event_id FROM sources s JOIN LATERAL (SELECT reason,event_id,review_accepted FROM ops_source_events e WHERE e.source_id=s.source_id ORDER BY event_id DESC LIMIT 1) e ON true WHERE s.status='paused' AND starts_with(e.reason,%s) AND NOT e.review_accepted ORDER BY s.source_id",
        (PLAN_FAILURE_PREFIX,),
    ):
        cells = _rows(
            db,
            "SELECT issuer_id,permit_type FROM source_cells WHERE source_id=%s ORDER BY issuer_id,permit_type",
            (source["source_id"],),
        )
        items.append(
            _item(
                "source",
                source["source_id"],
                source["review_reason"],
                cells,
                {"source": source},
            )
        )
    for task in _rows(
        db,
        "SELECT t.*,s.status AS source_status,s.config AS source_config, to_jsonb(stopped) AS stop FROM tasks t JOIN sources s USING(source_id) LEFT JOIN tasks stopped ON stopped.task_id=t.stopped_by_task_id WHERE t.scope='item' AND t.status IN ('dead','blocked') AND NOT t.review_accepted ORDER BY t.task_id",
    ):
        cells = _rows(
            db,
            "SELECT issuer_id,permit_type FROM source_cells WHERE source_id=%s UNION SELECT issuer_id,permit_type FROM discovery_work WHERE task_id=%s ORDER BY issuer_id,permit_type",
            (task["source_id"], task["task_id"]),
        )
        items.append(
            _item(
                "dead_item",
                str(task["task_id"]),
                task["last_error"] or task["outcome"] or "Terminal item failure",
                cells,
                {"task": task},
            )
        )
    from permits.db.ladder import exhaustion_evidence

    for cell in _rows(
        db,
        "SELECT * FROM discovery_episode_cells WHERE stage=6 AND disposition='review' ORDER BY episode_id,issuer_id,permit_type",
    ):
        subject = f"{cell['episode_id']}:{cell['issuer_id']}:{cell['permit_type']}"
        evidence = exhaustion_evidence(
            db, cell["episode_id"], cell["issuer_id"], cell["permit_type"]
        )
        items.append(
            _item(
                "exhausted_cell",
                subject,
                "Automated discovery settled without a verified source; independent F6 review required",
                [{"issuer_id": cell["issuer_id"], "permit_type": cell["permit_type"]}],
                {"episode_cell": cell, "attempt_history": evidence},
            )
        )
    latest = {
        (row["kind"], row["subject_id"]): row
        for row in _rows(
            db,
            "SELECT DISTINCT ON(kind,subject_id) * FROM review_decisions ORDER BY kind,subject_id,decision_id DESC",
        )
    }
    for item in items:
        previous = latest.get((item["kind"], item["subject_id"]))
        item["revision"] = _fingerprint(
            [item["owner_fingerprint"], previous["decision_id"] if previous else None]
        )
        item["allowed_actions"] = ACTIONS[item["kind"]]
    return sorted(items, key=lambda item: (item["kind"], item["subject_id"]))


def _item(kind: str, subject: str, reason: str, cells: Any, evidence: Row) -> Row:
    return {
        "kind": kind,
        "subject_id": subject,
        "reason": reason,
        "cells": cells,
        "evidence": evidence,
        "owner_fingerprint": _fingerprint([kind, subject, reason, cells, evidence]),
    }


def _queue(db: Connection, settings: Settings) -> Queue:
    return Queue(
        db,
        max_claim_seconds=settings.max_claim_seconds,
        finder_budgets=settings.finder_budgets,
        backfill_as_of=settings.backfill_as_of,
    )


def _declaration(data: Row) -> RegistryEntry:
    return RegistryEntry.model_validate(
        data
        | {
            "platform": data.get("platform") or "unknown",
            "config": data.get("config", {}),
        }
    )


def submit_lead(
    db: Connection,
    settings: Settings,
    declaration: Row,
    *,
    reviewer: str,
    rationale: str,
    evidence_urls: list[str],
) -> int:
    """Submit a human lead to ordinary verification, without granting coverage."""
    entry = _declaration(declaration)
    verifier = verifier_source(db, lock=True)
    for cell in entry.cells:
        if (
            db.execute(
                "SELECT 1 FROM cells WHERE issuer_id=%s AND permit_type=%s AND retired_at IS NULL",
                (cell.issuer_id, cell.permit_type),
            ).fetchone()
            is None
        ):
            raise ValueError(
                f"Unknown or retired cell {cell.issuer_id}:{cell.permit_type}"
            )
    publisher = db.execute(
        "SELECT issuer_id FROM issuers WHERE issuer_id=%s", (entry.issuer_id,)
    ).fetchone()
    if publisher is None:
        raise ValueError(f"Unknown publisher {entry.issuer_id}")
    candidate = Candidate(
        url=entry.url,
        issuer_id=entry.issuer_id,
        finder="human-review",
        platform_guess=declaration.get("platform"),
        confidence=1.0,
        config=entry.config,
        cells=[(cell.issuer_id, cell.permit_type) for cell in entry.cells],
        evidence_urls=evidence_urls,
    )
    specs = insert_candidates(db, [candidate])
    row = db.execute(
        "SELECT candidate_id,status FROM candidates WHERE issuer_id=%s AND url=%s FOR UPDATE",
        (entry.issuer_id, entry.url),
    ).fetchone()
    assert row is not None
    candidate_id, _ = row
    if not specs:
        specs = [
            verification_task(
                db,
                candidate_id,
                entry.config,
                candidate.cells,
                evidence_urls=evidence_urls,
            )
        ]
    episodes = db.execute(
        "SELECT episode_id,issuer_id,permit_type FROM discovery_episode_cells "
        "WHERE disposition IN ('running','review') AND %s::jsonb @> "
        "jsonb_build_array(jsonb_build_array(issuer_id,permit_type)) "
        "ORDER BY issuer_id,permit_type",
        (_json(candidate.cells),),
    ).fetchall()
    revision = _fingerprint([declaration, reviewer, rationale, evidence_urls, episodes])
    with db.transaction():
        inserted = _queue(db, settings).enqueue(
            verifier,
            [
                replace(
                    spec,
                    params=spec.params
                    | {
                        "human_review": revision,
                        "platform_guess": candidate.platform_guess,
                    },
                )
                for spec in specs
            ],
        )
        if inserted:
            db.execute(
                "UPDATE candidates SET status='new',reject_reason=NULL,pending_verification=NULL, "
                "pending_parent_task_id=NULL,platform_guess=%s WHERE candidate_id=%s",
                (candidate.platform_guess, candidate_id),
            )
        db.execute(
            "INSERT INTO discovery_observations(episode_id,issuer_id,permit_type,candidate_id,task_id,evidence) "
            "SELECT e.episode_id,e.issuer_id,e.permit_type,%s,t.task_id, "
            "t.params || jsonb_build_object('status','new','verification_task_id',t.task_id, "
            "'observations',jsonb_build_array(t.params)) "
            "FROM discovery_episode_cells e JOIN tasks t ON t.params->'cells' @> "
            "jsonb_build_array(jsonb_build_array(e.issuer_id,e.permit_type)) "
            "WHERE e.disposition IN ('running','review') AND t.source_id='discovery-verify' "
            "AND t.params->>'candidate_id'=%s AND t.params->>'human_review'=%s "
            "ON CONFLICT DO NOTHING",
            (candidate_id, str(candidate_id), revision),
        )
    return int(candidate_id)
