"""Export one actionable review queue and import revision-checked decisions."""

import csv
import json
import re
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlsplit
from uuid import UUID

import psycopg
import typer

from permits.cli.review_decisions import apply_review_rows
from permits.db.queue import Queue
from permits.db.reviews import ACTIONS, pending_reviews

review_app = typer.Typer(no_args_is_help=True)
FIELDS = (
    "kind",
    "subject_id",
    "revision",
    "reason",
    "cells",
    "evidence",
    "allowed_actions",
    "action",
    "reviewer",
    "rationale",
    "evidence_urls",
    "time_spent_seconds",
    "correction",
)


@review_app.command("list")
def list_reviews(ctx: typer.Context) -> None:
    """Print all pending review kinds, including evidence and allowed actions."""
    with psycopg.connect(
        ctx.obj.database_url.get_secret_value(), connect_timeout=10
    ) as db:
        db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        rows = pending_reviews(db)
    typer.echo(json.dumps(rows, default=str, sort_keys=True))


@review_app.command("export")
def export_reviews(
    ctx: typer.Context, path: Annotated[Path, typer.Argument(dir_okay=False)]
) -> None:
    """Write the pending queue as a CSV with blank decision fields."""
    with psycopg.connect(
        ctx.obj.database_url.get_secret_value(), connect_timeout=10
    ) as db:
        db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        rows = pending_reviews(db)
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, FIELDS, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow(
                row
                | {
                    field: json.dumps(row[field], default=str, sort_keys=True)
                    for field in ("cells", "evidence", "allowed_actions")
                }
                | {"evidence_urls": "[]", "correction": "{}", "time_spent_seconds": "0"}
            )
    typer.echo(f"Exported {len(rows)} pending reviews to {path}")


def read_decisions(path: Path) -> list[dict[str, Any]]:
    """Validate the external CSV before opening a write transaction."""
    decisions = []
    seen = set()
    with path.open(newline="", encoding="utf-8-sig") as stream:
        reader = csv.DictReader(stream, strict=True)
        if reader.fieldnames is None or set(FIELDS) != set(reader.fieldnames):
            raise ValueError("line 1: expected review export columns")
        if len(set(reader.fieldnames)) != len(reader.fieldnames):
            raise ValueError("line 1: duplicate CSV header")
        try:
            while True:
                line = reader.line_num + 1
                raw = next(reader, None)
                if raw is None:
                    break
                if None in raw or any(value is None for value in raw.values()):
                    raise ValueError(f"line {line}: wrong number of CSV fields")
                try:
                    kind = raw["kind"].strip()
                    action = raw["action"].strip()
                    if kind not in ACTIONS or (action and action not in ACTIONS[kind]):
                        raise ValueError("invalid review kind or action")
                    for field in ("subject_id", "revision"):
                        if not raw[field].strip():
                            raise ValueError(f"{field} is required")
                    subject = raw["subject_id"].strip()
                    if kind in {"candidate", "dead_item"} and (
                        not subject.isdigit()
                        or int(subject) < 1
                        or str(int(subject)) != subject
                    ):
                        raise ValueError("subject_id must be a positive integer")
                    if kind == "exhausted_cell":
                        parts = subject.split(":")
                        if len(parts) != 3 or not all(parts):
                            raise ValueError(
                                "subject_id must be episode:issuer:permit_type"
                            )
                        UUID(parts[0])
                    if not re.fullmatch("[0-9a-f]{64}", raw["revision"]):
                        raise ValueError("revision must be the exported SHA-256")
                    if not isinstance(json.loads(raw["cells"]), list) or not isinstance(
                        json.loads(raw["evidence"]), dict
                    ):
                        raise TypeError(
                            "cells and evidence must retain their JSON array and object"
                        )
                    if json.loads(raw["allowed_actions"]) != ACTIONS[kind]:
                        raise ValueError(
                            "allowed_actions must retain the exported actions"
                        )
                    evidence = json.loads(raw["evidence_urls"])
                    if not isinstance(evidence, list):
                        raise TypeError("evidence_urls must be a JSON array")
                    for url in evidence:
                        if not isinstance(url, str):
                            raise TypeError("evidence_urls entries must be HTTP URLs")
                        parsed = urlsplit(url)
                        if (
                            parsed.scheme not in {"http", "https"}
                            or not parsed.hostname
                            or parsed.username is not None
                        ):
                            raise TypeError(
                                "evidence_urls entries must be HTTP URLs without credentials"
                            )
                    correction = json.loads(raw["correction"])
                    if not isinstance(correction, dict):
                        raise TypeError("correction must be a JSON object")
                    seconds = int(raw["time_spent_seconds"])
                    if seconds < 0:
                        raise ValueError("time_spent_seconds must be nonnegative")
                    key = (kind, raw["subject_id"].strip())
                    if key in seen:
                        raise ValueError("duplicate review subject")
                    seen.add(key)
                    if not action:
                        if (
                            raw["reviewer"].strip()
                            or raw["rationale"].strip()
                            or evidence
                            or correction
                            or seconds
                        ):
                            raise ValueError(
                                "partially completed decision requires an action"
                            )
                        continue
                    for field in ("reviewer", "rationale"):
                        if not raw[field].strip():
                            raise ValueError(f"{field} is required")
                    if not evidence:
                        raise ValueError("evidence_urls must be a nonempty JSON array")
                    decisions.append(
                        {
                            "line": line,
                            "kind": kind,
                            "subject_id": key[1],
                            "revision": raw["revision"].strip(),
                            "action": action,
                            "reviewer": raw["reviewer"].strip(),
                            "rationale": raw["rationale"].strip(),
                            "evidence_urls": evidence,
                            "time_spent_seconds": seconds,
                            "correction": correction,
                        }
                    )
                except (ValueError, TypeError) as error:
                    raise ValueError(f"line {line}: {error}") from error
        except csv.Error as error:
            raise ValueError(f"line {reader.line_num}: {error}") from error
    return decisions


@review_app.command("import")
def import_reviews(
    ctx: typer.Context,
    path: Annotated[Path, typer.Argument(exists=True, dir_okay=False, readable=True)],
) -> None:
    """Apply completed CSV rows atomically; identical imports reuse receipts."""
    try:
        decisions = read_decisions(path)
        with psycopg.connect(
            ctx.obj.database_url.get_secret_value(), connect_timeout=10
        ) as db:
            receipts = apply_review_rows(db, decisions, ctx.obj)
        if receipts:
            with psycopg.connect(
                ctx.obj.database_url.get_secret_value(), connect_timeout=10
            ) as db:
                Queue(
                    db,
                    max_claim_seconds=ctx.obj.max_claim_seconds,
                    finder_budgets=ctx.obj.finder_budgets,
                    backfill_as_of=ctx.obj.backfill_as_of,
                ).advance_discovery()
    except ValueError as error:
        raise typer.BadParameter(str(error)) from error
    typer.echo(
        json.dumps({"decisions": len(receipts), "receipts": receipts}, sort_keys=True)
    )
