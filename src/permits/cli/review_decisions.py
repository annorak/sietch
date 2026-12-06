"""Apply CSV decisions with native workflow effects in one transaction."""

import json
from dataclasses import replace
from typing import Any
from uuid import UUID

from psycopg import Connection, DataError, IntegrityError
from psycopg.types.json import Jsonb

from permits.cli.planning import plan_source
from permits.cli.recovery import recover_tasks
from permits.core.config import Settings
from permits.db.discovery import verification_task, verifier_source
from permits.db.reviews import (
    ACTIONS,
    Row,
    _declaration,
    _json,
    _queue,
    _rows,
    pending_reviews,
    submit_lead,
)
from permits.requests.tracker import Tracker


def apply_review_rows(
    db: Connection, decisions: list[Row], settings: Settings
) -> list[Row]:
    """Commit the entire file or none of it, including owning-record effects."""
    if not decisions:
        return []
    receipts = []
    with db.transaction():
        db.execute("SELECT pg_advisory_xact_lock(hashtext('permits.review.import'))")
        db.execute(
            """SELECT source_id FROM sources WHERE source_id=ANY(%s) OR source_id IN
            (SELECT source_id FROM tasks WHERE task_id=ANY(%s)) ORDER BY source_id FOR NO KEY UPDATE""",
            (
                [r["subject_id"] for r in decisions if r["kind"] == "source"],
                [int(r["subject_id"]) for r in decisions if r["kind"] == "dead_item"],
            ),
        ).fetchall()
        verifier_source(db, lock=True)
        for decision in decisions:
            try:
                _lock_owner(db, decision["kind"], decision["subject_id"])
            except (ValueError, DataError) as error:
                raise ValueError(
                    f"line {decision['line']}: invalid subject identity"
                ) from error
        pending = {
            (item["kind"], item["subject_id"]): item for item in pending_reviews(db)
        }
        for decision in decisions:
            try:
                receipts.append(
                    _apply(
                        db,
                        decision,
                        settings,
                        pending.get((decision["kind"], decision["subject_id"])),
                    )
                )
            except ValueError as error:
                raise ValueError(f"line {decision['line']}: {error}") from error
            except (DataError, IntegrityError) as error:
                raise ValueError(
                    f"line {decision['line']}: correction conflicts with the stored identity, scope or value constraints"
                ) from error
    return receipts


def _apply(db: Connection, decision: Row, settings: Settings, item: Row | None) -> Row:
    kind, subject, revision = (
        decision["kind"],
        decision["subject_id"],
        decision["revision"],
    )
    stored = _rows(
        db,
        "SELECT * FROM review_decisions WHERE kind=%s AND subject_id=%s AND revision=%s",
        (kind, subject, revision),
    )
    fields = (
        "action",
        "reviewer",
        "rationale",
        "evidence_urls",
        "time_spent_seconds",
        "correction",
    )
    if stored:
        if any(stored[0][field] != decision[field] for field in fields):
            raise ValueError("Conflicting decision; export a fresh review row")
        return {"decision_id": stored[0]["decision_id"], "replayed": True}
    if item is None or item["revision"] != revision:
        raise ValueError("Stale review revision; export a fresh review row")
    if decision["action"] not in ACTIONS[kind]:
        raise ValueError(f"Action {decision['action']} is invalid for {kind}")
    _act(db, item, decision, settings)
    row = db.execute(
        "INSERT INTO review_decisions(kind,subject_id,revision,owner_fingerprint,action,reviewer,rationale,evidence_urls,time_spent_seconds,correction,snapshot) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING decision_id",
        (
            kind,
            subject,
            revision,
            item["owner_fingerprint"],
            decision["action"],
            decision["reviewer"],
            decision["rationale"],
            Jsonb(decision["evidence_urls"]),
            decision["time_spent_seconds"],
            Jsonb(decision["correction"]),
            Jsonb(json.loads(_json(item))),
        ),
    ).fetchone()
    assert row is not None
    return {"decision_id": row[0], "replayed": False}


def _lock_owner(db: Connection, kind: str, subject: str) -> None:
    if kind == "candidate":
        verifier_source(db, lock=True)
        db.execute(
            "SELECT task_id FROM tasks WHERE source_id='discovery-verify' AND params->>'candidate_id'=%s ORDER BY task_id FOR UPDATE",
            (subject,),
        ).fetchall()
        db.execute(
            "SELECT candidate_id FROM candidates WHERE candidate_id=%s FOR UPDATE",
            (int(subject),),
        ).fetchone()
    elif kind == "source":
        db.execute(
            "SELECT source_id FROM sources WHERE source_id=%s FOR UPDATE", (subject,)
        ).fetchone()
    elif kind == "dead_item":
        db.execute(
            "SELECT s.source_id FROM sources s JOIN tasks t USING(source_id) WHERE t.task_id=%s FOR UPDATE OF s",
            (int(subject),),
        ).fetchone()
        db.execute(
            "SELECT task_id FROM tasks WHERE task_id=%s FOR UPDATE", (int(subject),)
        ).fetchone()
    elif kind == "exhausted_cell":
        episode, issuer, permit = subject.split(":", 2)
        UUID(episode)
        db.execute(
            "SELECT issuer_id FROM cells WHERE issuer_id=%s AND permit_type=%s FOR UPDATE",
            (issuer, permit),
        ).fetchone()
        db.execute(
            "SELECT episode_id FROM discovery_episode_cells WHERE episode_id=%s AND issuer_id=%s AND permit_type=%s FOR UPDATE",
            (episode, issuer, permit),
        ).fetchone()
    else:
        raise ValueError(f"Unknown review kind {kind}")


def _act(db: Connection, item: Row, decision: Row, settings: Settings) -> None:
    kind, subject, action = item["kind"], item["subject_id"], decision["action"]
    correction = decision["correction"]
    if action == "defer":
        return
    if kind == "candidate":
        candidate = item["evidence"]["candidate"]
        if action == "reject":
            db.execute(
                "UPDATE candidates SET status='rejected',reject_reason=%s,pending_verification=NULL WHERE candidate_id=%s",
                (decision["rationale"], int(subject)),
            )
            db.execute(
                "UPDATE discovery_observations SET evidence=evidence || jsonb_build_object('status','rejected','reason',%s::text) WHERE candidate_id=%s AND evidence->>'status'='needs_review'",
                (decision["rationale"], int(subject)),
            )
            return
        params = item["evidence"]["review_params"]
        data = {
            "issuer_id": candidate["issuer_id"],
            "url": candidate["url"],
            "platform": candidate["platform_guess"],
            "config": params.get("config", {}),
            "cells": _cell_objects(params.get("cells", [])),
        } | correction
        entry = _declaration(data)
        for cell in entry.cells:
            if (
                db.execute(
                    "SELECT 1 FROM cells WHERE issuer_id=%s AND permit_type=%s AND retired_at IS NULL",
                    (cell.issuer_id, cell.permit_type),
                ).fetchone()
                is None
            ):
                raise ValueError("Corrected scope contains an unknown or retired cell")
        db.execute(
            "UPDATE candidates SET issuer_id=%s,url=%s,platform_guess=%s,status='new',reject_reason=NULL,pending_verification=NULL,review_evidence=%s WHERE candidate_id=%s",
            (
                entry.issuer_id,
                entry.url,
                data.get("platform"),
                Jsonb(
                    {
                        "config": entry.config,
                        "cells": [
                            [cell.issuer_id, cell.permit_type] for cell in entry.cells
                        ],
                        "evidence_urls": decision["evidence_urls"],
                    }
                ),
                int(subject),
            ),
        )
        spec = verification_task(
            db,
            int(subject),
            entry.config,
            [(cell.issuer_id, cell.permit_type) for cell in entry.cells],
            evidence_urls=decision["evidence_urls"],
        )
        spec = replace(
            spec, params=spec.params | {"review_revision": decision["revision"]}
        )
        _queue(db, settings).enqueue(verifier_source(db), [spec])
        probe = db.execute(
            "SELECT task_id FROM tasks WHERE source_id='discovery-verify' AND params->>'candidate_id'=%s AND params->>'review_revision'=%s ORDER BY task_id DESC LIMIT 1",
            (subject, decision["revision"]),
        ).fetchone()
        assert probe is not None
        for cell in entry.cells:
            db.execute(
                "UPDATE discovery_observations SET evidence=evidence || jsonb_build_object('status','new','verification_task_id',%s::bigint,'reason',%s::text) WHERE candidate_id=%s AND issuer_id=%s AND permit_type=%s AND evidence->>'status'='needs_review'",
                (
                    probe[0],
                    decision["rationale"],
                    int(subject),
                    cell.issuer_id,
                    cell.permit_type,
                ),
            )
    elif kind == "source":
        if action == "accept_failure":
            db.execute(
                "UPDATE ops_source_events SET review_accepted=true WHERE event_id=%s",
                (item["evidence"]["source"]["event_id"],),
            )
            return
        if set(correction) - {"config", "date_from", "date_to"}:
            raise ValueError("Source corrections allow config, date_from and date_to")
        for field, value in correction.items():
            db.execute(
                f"UPDATE sources SET {field}=%s WHERE source_id=%s",
                (Jsonb(value) if field == "config" else value, subject),
            )
        result = plan_source(
            db, subject, _queue(db, settings), settings.backfill_as_of, mode="resume"
        )
        if result.error:
            raise ValueError(result.error)
    elif kind == "dead_item":
        if action == "accept_failure":
            db.execute(
                "UPDATE tasks SET review_accepted=true WHERE task_id=%s",
                (int(subject),),
            )
            task = item["evidence"]["task"]
            if task["source_id"] == "discovery-verify":
                db.execute(
                    "UPDATE candidates SET status='needs_review',reject_reason=%s WHERE candidate_id=%s AND status='new'",
                    (
                        "Verification failed; accepted task limitation requires candidate review: "
                        + decision["rationale"],
                        task["params"]["candidate_id"],
                    ),
                )
        else:
            task = item["evidence"]["task"]
            if task["status"] == "blocked":
                db.execute(
                    "UPDATE tasks SET status='dead' WHERE task_id=%s", (int(subject),)
                )
            if not recover_tasks(db, task_id=int(subject)):
                raise ValueError("Task could not be retried")
    elif kind == "exhausted_cell":
        from permits.db.ladder import confirm_absence

        episode, issuer, permit = subject.split(":", 2)
        if action == "no_online_source":
            if decision["time_spent_seconds"] < 900:
                raise ValueError(
                    "Absence confirmation requires at least 900 seconds of independent review"
                )
            confirm_absence(
                db,
                UUID(episode),
                issuer,
                permit,
                decision["reviewer"],
                decision["rationale"],
                make_draft=Tracker(db).new,
            )
        else:
            entry = _declaration(correction)
            if not any(
                cell.issuer_id == issuer and cell.permit_type == permit
                for cell in entry.cells
            ):
                raise ValueError(
                    "Submitted lead must include the reviewed cell in its scope"
                )
            submit_lead(
                db,
                settings,
                correction,
                reviewer=decision["reviewer"],
                rationale=decision["rationale"],
                evidence_urls=decision["evidence_urls"],
            )
            db.execute(
                "UPDATE discovery_episode_cells SET disposition='running' WHERE episode_id=%s AND issuer_id=%s AND permit_type=%s",
                (episode, issuer, permit),
            )


def _cell_objects(cells: list[Any]) -> list[Row]:
    return [
        cell
        if isinstance(cell, dict)
        else {"issuer_id": cell[0], "permit_type": cell[1]}
        for cell in cells
    ]
