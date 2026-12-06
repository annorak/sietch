"""Discovery effects committed inside the queue's owned-finish transaction."""

from collections.abc import Callable, Sequence
from datetime import date
from urllib.parse import urlsplit

from psycopg import Connection
from psycopg.rows import class_row
from psycopg.types.json import Jsonb
from pydantic import TypeAdapter

from permits.core.models import (
    BuiltinFinder,
    Candidate,
    Params,
    Source,
    Task,
    TaskSpec,
    Verification,
)

_CELLS = TypeAdapter(list[tuple[str, str]])
PLAN_FAILURE_PREFIX = "Planning failed: "
PLANNING_HOLD_SQL = """(
    s.status='paused' AND starts_with((
        SELECT e.reason FROM ops_source_events e WHERE e.source_id=s.source_id
        ORDER BY e.event_id DESC LIMIT 1
    ), %s)
)"""
BUILTIN_FINDER_PLATFORMS = [finder.value for finder in BuiltinFinder]
ISSUER_ROUTE_SQL = """(
    jsonb_typeof(sources.config #> '{issuer_task,kind}') = 'string'
    AND sources.config #>> '{issuer_task,kind}' ~ '[^[:space:]]'
    AND jsonb_typeof(sources.config #> '{issuer_task,host}') = 'string'
    AND sources.config #>> '{issuer_task,host}' ~ '^[^[:space:]/?#@]+$'
    AND (sources.platform <> ALL(%s::text[]) OR sources.config #>> '{issuer_task,kind}' = 'issuer_search')
)"""


def verifier_source(connection: Connection, *, lock: bool = False) -> Source:
    """Ensure the single shared verifier exists without resetting operator state."""
    connection.execute(
        "INSERT INTO sources (source_id, platform, config) "
        "VALUES ('discovery-verify', 'discovery-verify', '{}') "
        "ON CONFLICT (source_id) DO NOTHING"
    )
    with connection.cursor(row_factory=class_row(Source)) as cursor:
        source = cursor.execute(
            "SELECT * FROM sources WHERE source_id = 'discovery-verify'"
            + (" FOR NO KEY UPDATE" if lock else "")
        ).fetchone()
        assert source is not None
        return source


def verification_task(
    connection: Connection,
    candidate_id: int,
    config: Params,
    cells: list[tuple[str, str]],
    *,
    evidence_urls: Sequence[str] = (),
) -> TaskSpec:
    """Snapshot candidate identity and finder evidence for a host-routed probe."""
    row = connection.execute(
        "SELECT c.url, c.issuer_id, i.name, i.kind, c.platform_guess, c.finder "
        "FROM candidates c LEFT JOIN issuers i USING (issuer_id) "
        "WHERE candidate_id = %s",
        (candidate_id,),
    ).fetchone()
    assert row is not None
    url, issuer_id, name, kind, platform, finder = row
    return _verification_spec(
        {
            "candidate_id": candidate_id,
            "url": url,
            "finder": finder,
            "issuer_id": issuer_id,
            "issuer_name": name,
            "issuer_kind": kind,
            "platform_guess": platform,
        },
        config,
        cells,
        evidence_urls,
    )


def _verification_spec(
    params: Params,
    config: Params,
    cells: list[tuple[str, str]],
    evidence_urls: Sequence[str],
) -> TaskSpec:
    url = params["url"]
    assert isinstance(url, str)
    host = urlsplit(url).hostname
    if not host or urlsplit(url).scheme not in ("http", "https"):
        raise ValueError(f"Candidate {params['candidate_id']} requires an HTTP URL")
    return TaskSpec(
        kind="verify",
        params=params
        | {
            "config": config,
            "cells": [[issuer, permit] for issuer, permit in cells],
            "evidence_urls": list(evidence_urls),
        },
        lane="discovery",
        host=host,
        scope="item",
    )


def insert_candidates(
    connection: Connection, candidates: list[Candidate]
) -> list[TaskSpec]:
    """Schedule probes for new observations and mark their pending cells as searching."""
    observations: dict[tuple[str | None, str], Candidate] = {}
    for candidate in candidates:
        observations.setdefault((candidate.issuer_id, candidate.url), candidate)
    rows = connection.execute(
        "WITH inserted AS ("
        "INSERT INTO candidates (issuer_id, url, finder, platform_guess, confidence, "
        "status, reject_reason) SELECT issuer_id, url, finder, platform_guess, confidence, "
        "status, reject_reason FROM jsonb_to_recordset(%s) AS observation(issuer_id text, "
        "url text, finder text, platform_guess text, confidence real, status text, "
        "reject_reason text) ON CONFLICT (issuer_id, url) DO NOTHING RETURNING *"
        ") SELECT c.candidate_id, c.url, c.issuer_id, i.name, i.kind, "
        "c.platform_guess, c.finder FROM inserted c LEFT JOIN issuers i USING (issuer_id) "
        "WHERE c.status = 'new'",
        (
            Jsonb(
                [
                    {
                        "issuer_id": candidate.issuer_id,
                        "url": candidate.url,
                        "finder": candidate.finder,
                        "platform_guess": candidate.platform_guess,
                        "confidence": candidate.confidence,
                        "status": candidate.status,
                        "reject_reason": candidate.reject_reason,
                    }
                    for candidate in observations.values()
                ]
            ),
        ),
    ).fetchall()
    specs = []
    searched_cells = set()
    for candidate_id, url, issuer_id, name, kind, platform, finder in rows:
        candidate = observations[issuer_id, url]
        specs.append(
            _verification_spec(
                {
                    "candidate_id": candidate_id,
                    "url": url,
                    "finder": finder,
                    "issuer_id": issuer_id,
                    "issuer_name": name,
                    "issuer_kind": kind,
                    "platform_guess": platform,
                },
                candidate.config,
                candidate.cells,
                candidate.evidence_urls,
            )
        )
        searched_cells.update(candidate.cells)
    if searched_cells:
        connection.execute(
            "UPDATE cells c SET status = 'searching', updated_at = now() "
            "FROM jsonb_to_recordset(%s) AS searched(issuer_id text, permit_type text) "
            "WHERE (c.issuer_id, c.permit_type) = (searched.issuer_id, searched.permit_type) "
            "AND c.status = 'expected' AND c.retired_at IS NULL",
            (
                Jsonb(
                    [
                        {"issuer_id": issuer, "permit_type": permit}
                        for issuer, permit in sorted(searched_cells)
                    ]
                ),
            ),
        )
    return specs


def apply_verification(
    connection: Connection,
    task: Task,
    verification: Verification,
    backfill_as_of: date | None,
    plan_verified_source: Callable[[str], None],
) -> None:
    """Persist the probe, link cells and plan collection in the finish transaction."""
    candidate_id = task.params["candidate_id"]
    row = connection.execute(
        "UPDATE candidates SET status = %s, reject_reason = %s "
        "WHERE candidate_id = %s RETURNING issuer_id, url",
        (
            verification.status,
            None if verification.status == "verified" else verification.reason,
            candidate_id,
        ),
    ).fetchone()
    if row is None:
        raise ValueError(f"Missing candidate {candidate_id}")
    issuer_id, candidate_url = row
    cells = _CELLS.validate_python(task.params["cells"])
    # Serialize overlapping probes before deciding whether a public alternative exists.
    connection.execute(
        "SELECT c.issuer_id FROM cells c JOIN jsonb_to_recordset(%s) "
        "AS selected(issuer_id text, permit_type text) USING (issuer_id, permit_type) "
        "ORDER BY c.issuer_id, c.permit_type FOR UPDATE OF c",
        (
            Jsonb(
                [
                    {"issuer_id": issuer, "permit_type": permit}
                    for issuer, permit in cells
                ]
            ),
        ),
    ).fetchall()
    if verification.blocked:
        _block_cells(connection, task, cells, verification.reason, backfill_as_of)
    if verification.status != "verified":
        return
    if verification.blocked or issuer_id is None or verification.platform is None:
        raise ValueError(
            "A verified source requires a publisher, platform and public access"
        )
    if backfill_as_of is None:
        raise ValueError("Verification persistence requires BACKFILL_AS_OF")
    final_url = verification.final_url or candidate_url
    host = urlsplit(final_url).hostname
    if not host or urlsplit(final_url).scheme not in ("http", "https"):
        raise ValueError("A verified source requires an HTTP final URL")
    source_id = f"discovery-{candidate_id}"
    config = dict(verification.config)
    config["final_url"] = final_url
    # Lock the shared budget row while registering and counting publishers.
    connection.execute(
        "INSERT INTO hosts (host) VALUES (%s) ON CONFLICT (host) "
        "DO UPDATE SET host = EXCLUDED.host",
        (host,),
    )
    connection.execute(
        "INSERT INTO sources (source_id, issuer_id, platform, config, host, date_from, "
        "date_to, reported_total, notes) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) "
        "ON CONFLICT (source_id) DO NOTHING",
        (
            source_id,
            issuer_id,
            verification.platform,
            Jsonb(config),
            host,
            verification.earliest_date,
            verification.latest_date or backfill_as_of,
            verification.reported_total,
            verification.reason,
        ),
    )
    connection.execute(
        "UPDATE hosts h SET notes = concat_ws(E'\\n', nullif(h.notes, ''), %s::text) "
        "WHERE h.host = %s AND strpos(coalesce(h.notes, ''), %s) = 0 "
        "AND EXISTS (SELECT 1 FROM sources s WHERE s.host = h.host "
        "AND s.issuer_id <> %s)",
        (
            "Shared by multiple publishing issuers",
            host,
            "Shared by multiple publishing issuers",
            issuer_id,
        ),
    )
    for cell_issuer, permit_type in sorted(set(cells)):
        connection.execute(
            "INSERT INTO source_cells (source_id, issuer_id, permit_type) "
            "SELECT %s, issuer_id, permit_type FROM cells "
            "WHERE issuer_id = %s AND permit_type = %s AND retired_at IS NULL "
            "ON CONFLICT DO NOTHING",
            (source_id, cell_issuer, permit_type),
        )
        connection.execute(
            "UPDATE cells SET status = 'searching', reason = %s, updated_at = now() "
            "WHERE issuer_id = %s AND permit_type = %s AND retired_at IS NULL "
            "AND status IN ('expected', 'searching', 'blocked', 'no_online_source')",
            (verification.reason, cell_issuer, permit_type),
        )
    plan_verified_source(source_id)


def _block_cells(
    connection: Connection,
    task: Task,
    cells: list[tuple[str, str]],
    reason: str,
    backfill_as_of: date | None,
) -> None:
    affected: dict[str, list[str]] = {}
    for issuer_id, permit_type in sorted(set(cells)):
        row = connection.execute(
            "UPDATE cells c SET status = 'blocked', reason = %s, updated_at = now() "
            "WHERE c.issuer_id = %s AND c.permit_type = %s AND c.retired_at IS NULL "
            "AND c.status IN ('expected', 'searching', 'no_online_source') "
            "AND NOT EXISTS (SELECT 1 FROM source_cells sc JOIN sources s USING (source_id) "
            "WHERE sc.issuer_id = c.issuer_id AND sc.permit_type = c.permit_type "
            f"AND (s.status IN ('active', 'done') OR {PLANNING_HOLD_SQL})) "
            "RETURNING c.issuer_id",
            (reason, issuer_id, permit_type, PLAN_FAILURE_PREFIX),
        ).fetchone()
        if row is not None:
            affected.setdefault(issuer_id, []).append(permit_type)
    if not cells and isinstance(task.params["issuer_id"], str):
        affected[task.params["issuer_id"]] = []
    for issuer_id, permit_types in affected.items():
        connection.execute(
            "INSERT INTO records_requests (issuer_id, permit_types, date_to, notes) "
            "VALUES (%s, %s, %s, %s)",
            (
                issuer_id,
                permit_types,
                backfill_as_of,
                f"Candidate {task.params['candidate_id']}, task {task.task_id}: {reason}",
            ),
        )
