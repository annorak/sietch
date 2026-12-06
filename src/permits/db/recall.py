"""Frozen recall draws and immutable human findings, with no network access."""

import csv
import hashlib
import io
import json
from datetime import date, datetime
from typing import Annotated, Any, Literal, Self
from uuid import UUID

from psycopg import Connection
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    StringConstraints,
    model_validator,
)

from permits.core.config import Settings

type Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
SAMPLING_VERSION = "sha256-seed-cell-v1"
TARGET = 50
DRAW_FIELDS = (
    "audit_id",
    "backfill_as_of",
    "drawn_at",
    "seed",
    "sampling_version",
    "population_size",
    "issuer_id",
    "permit_type",
    "snapshot",
)
FINDING_FIELDS = (
    "reviewer",
    "reviewed_at",
    "time_spent_seconds",
    "queries",
    "evidence_urls",
    "outcome",
    "found_url",
    "reason",
)


class RecallFinding(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reviewer: Text
    reviewed_at: datetime
    time_spent_seconds: Annotated[int, Field(ge=0)]
    queries: Annotated[list[Text], Field(min_length=1)]
    evidence_urls: Annotated[list[HttpUrl], Field(min_length=1)]
    outcome: Literal["confirmed_absent", "found_source", "inconclusive"]
    found_url: HttpUrl | None
    reason: Text

    @model_validator(mode="after")
    def validate_search(self) -> Self:
        if self.reviewed_at.utcoffset() is None:
            raise ValueError("reviewed_at must include a timezone")
        if self.outcome == "confirmed_absent" and self.time_spent_seconds < 900:
            raise ValueError("Confirming absence requires at least 900 seconds")
        if (self.outcome == "found_source") != (self.found_url is not None):
            raise ValueError("Only found_source requires found_url")
        return self


def draw_recall(db: Connection[Any], audit_id: UUID, as_of: date, seed: int) -> None:
    """An audit ID freezes one draw, including legacy gaps without an episode."""
    with db.transaction(), db.cursor(row_factory=dict_row) as cursor:
        cursor.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (str(audit_id),)
        )
        existing = cursor.execute(
            "SELECT backfill_as_of, seed FROM recall_audits WHERE audit_id=%s",
            (audit_id,),
        ).fetchone()
        if existing is not None:
            if existing["backfill_as_of"] != as_of or existing["seed"] != seed:
                raise ValueError("Audit ID already has a different cutoff or seed")
            return
        cells = cursor.execute(
            "SELECT issuer_id,permit_type,status::text,reason,evidence,covered_from,covered_to,updated_at "
            "FROM cells WHERE retired_at IS NULL AND status='no_online_source' "
            "ORDER BY issuer_id,permit_type"
        ).fetchall()
        cursor.execute(
            "INSERT INTO recall_audits(audit_id,backfill_as_of,seed,sampling_version,population_size) "
            "VALUES (%s,%s,%s,%s,%s)",
            (audit_id, as_of, seed, SAMPLING_VERSION, len(cells)),
        )
        cells.sort(
            key=lambda cell: (
                hashlib.sha256(
                    json.dumps(
                        [seed, cell["issuer_id"], cell["permit_type"]],
                        separators=(",", ":"),
                    ).encode()
                ).hexdigest(),
                cell["issuer_id"],
                cell["permit_type"],
            )
        )
        for cell in cells[:TARGET]:
            from permits.db.ladder import exhaustion_evidence

            episodes = cursor.execute(
                "SELECT episode_id,stage,disposition,backfill_as_of,request_id "
                "FROM discovery_episode_cells WHERE issuer_id=%s AND permit_type=%s "
                "ORDER BY episode_id",
                (cell["issuer_id"], cell["permit_type"]),
            ).fetchall()
            cell["discovery_episodes"] = [
                dict(episode)
                | exhaustion_evidence(
                    db, episode["episode_id"], cell["issuer_id"], cell["permit_type"]
                )
                for episode in episodes
            ]
            cursor.execute(
                "INSERT INTO recall_samples(audit_id,issuer_id,permit_type,snapshot) VALUES (%s,%s,%s,%s)",
                (
                    audit_id,
                    cell["issuer_id"],
                    cell["permit_type"],
                    Jsonb(json.loads(json.dumps(cell, default=str))),
                ),
            )


def export_recall(db: Connection[Any], audit_id: UUID) -> str:
    with db.cursor(row_factory=dict_row) as cursor:
        audit = cursor.execute(
            "SELECT * FROM recall_audits WHERE audit_id=%s", (audit_id,)
        ).fetchone()
        if audit is None:
            raise ValueError("Unknown recall audit")
        samples = cursor.execute(
            "SELECT * FROM recall_samples WHERE audit_id=%s ORDER BY issuer_id,permit_type",
            (audit_id,),
        ).fetchall()
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=[*DRAW_FIELDS, *FINDING_FIELDS])
    writer.writeheader()
    for sample in samples:
        row = {key: str(audit[key]) for key in DRAW_FIELDS[:6]}
        row.update({key: sample[key] for key in ("issuer_id", "permit_type")})
        row["snapshot"] = json.dumps(sample["snapshot"], sort_keys=True)
        if sample["finding"] is not None:
            row.update(sample["finding"])
            for key in ("queries", "evidence_urls"):
                row[key] = json.dumps(row[key])
            row["found_url"] = row["found_url"] or ""
        writer.writerow(row)
    return stream.getvalue()


def import_recall(db: Connection[Any], body: str, settings: Settings) -> int:
    """Validate the whole file before recording findings in one transaction."""
    reader = csv.DictReader(io.StringIO(body, newline=""))
    if reader.fieldnames != [*DRAW_FIELDS, *FINDING_FIELDS]:
        raise ValueError("Recall CSV header must match the exported template")
    rows = list(reader)
    seen = set()
    changes = 0
    with db.transaction(), db.cursor(row_factory=dict_row) as cursor:
        for row in rows:
            if None in row or any(value is None for value in row.values()):
                raise ValueError("Recall CSV row has the wrong number of fields")
            audit_id = UUID(row["audit_id"])
            key = (audit_id, row["issuer_id"], row["permit_type"])
            if key in seen:
                raise ValueError("Duplicate recall sample in CSV")
            seen.add(key)
            saved = cursor.execute(
                "SELECT a.*,s.issuer_id,s.permit_type,s.snapshot,s.finding "
                "FROM recall_audits a JOIN recall_samples s USING(audit_id) "
                "WHERE a.audit_id=%s AND s.issuer_id=%s AND s.permit_type=%s FOR UPDATE OF s",
                key,
            ).fetchone()
            if saved is None or saved["backfill_as_of"] != settings.backfill_as_of:
                raise ValueError("Unknown sample or BACKFILL_AS_OF mismatch")
            for field in DRAW_FIELDS:
                expected = (
                    json.dumps(saved[field], sort_keys=True)
                    if field == "snapshot"
                    else str(saved[field])
                )
                if row[field] != expected:
                    raise ValueError(f"Frozen recall field changed: {field}")
            if not row["outcome"]:
                if any(row[field] for field in FINDING_FIELDS):
                    raise ValueError("Partially completed finding requires an outcome")
                continue
            finding = RecallFinding.model_validate(
                {
                    **{field: row[field] for field in FINDING_FIELDS},
                    "queries": json.loads(row["queries"]),
                    "evidence_urls": json.loads(row["evidence_urls"]),
                    "found_url": row["found_url"] or None,
                }
            )
            if finding.reviewed_at < saved["drawn_at"]:
                raise ValueError("Review must occur after the audit draw")
            payload = finding.model_dump(mode="json")
            if saved["finding"] is not None:
                if saved["finding"] != payload:
                    raise ValueError(
                        "Finding already recorded; preserve it and draw a later audit"
                    )
                continue
            if finding.outcome == "found_source":
                from permits.db.reviews import submit_lead

                submit_lead(
                    db,
                    settings,
                    {
                        "issuer_id": row["issuer_id"],
                        "url": str(finding.found_url),
                        "platform": None,
                        "config": {},
                        "cells": [
                            {
                                "issuer_id": row["issuer_id"],
                                "permit_type": row["permit_type"],
                            }
                        ],
                    },
                    reviewer=finding.reviewer,
                    rationale=finding.reason,
                    evidence_urls=[str(url) for url in finding.evidence_urls],
                )
            cursor.execute(
                "UPDATE recall_samples SET finding=%s WHERE audit_id=%s AND issuer_id=%s AND permit_type=%s",
                (Jsonb(payload), *key),
            )
            changes += 1
    return changes


def recall_evidence(db: Connection[Any], as_of: date) -> tuple[int, int, str] | None:
    """Unfinished and inconclusive samples remain in the frozen denominator."""
    with db.cursor(row_factory=dict_row) as cursor:
        audit = cursor.execute(
            "SELECT * FROM recall_audits WHERE backfill_as_of=%s ORDER BY drawn_at DESC,audit_id DESC LIMIT 1",
            (as_of,),
        ).fetchone()
        if audit is None:
            count = cursor.execute(
                "SELECT count(*) AS n FROM cells WHERE retired_at IS NULL AND status='no_online_source'"
            ).fetchone()
            assert count is not None
            return (
                (
                    0,
                    0,
                    f"No recall audit supplied for {count['n']} active no_online_source cells.",
                )
                if count["n"]
                else None
            )
        samples = cursor.execute(
            "SELECT issuer_id,permit_type,snapshot,finding FROM recall_samples WHERE audit_id=%s ORDER BY issuer_id,permit_type",
            (audit["audit_id"],),
        ).fetchall()
    confirmed = sum(
        sample["finding"] is not None
        and sample["finding"]["outcome"] == "confirmed_absent"
        for sample in samples
    )
    details = []
    for sample in samples:
        finding = sample["finding"]
        details.append(
            f"{sample['issuer_id']}/{sample['permit_type']}: "
            + (
                f"{finding['outcome']}; reviewer={finding['reviewer']}; seconds={finding['time_spent_seconds']}; "
                f"reviewed_at={finding['reviewed_at']}; "
                f"queries={json.dumps(finding['queries'])}; URLs={json.dumps(finding['evidence_urls'])}; "
                f"found_url={finding['found_url']}; reason={finding['reason']}"
                if finding
                else "unfinished"
            )
            + f"; draw evidence={json.dumps(sample['snapshot'], sort_keys=True)}"
        )
    text = (
        f"Audit {audit['audit_id']}; drawn_at={audit['drawn_at']}; seed={audit['seed']}; "
        f"sampling_version={audit['sampling_version']}; population={audit['population_size']}; "
        f"sample={len(samples)}; shortfall={max(0, TARGET - len(samples))}. "
        + " | ".join(details)
    )
    return confirmed, len(samples), text
