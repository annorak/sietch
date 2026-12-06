"""Discovery effects committed inside the queue's owned-finish transaction."""

import json
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import date
from urllib.parse import urlsplit

from psycopg import Connection
from psycopg.rows import class_row, dict_row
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
    connection: Connection, candidates: list[Candidate], *, task: Task | None = None
) -> list[TaskSpec]:
    """Schedule probes for new observations and mark their pending cells as searching."""
    observations: dict[tuple[str | None, str], Candidate] = {}
    for candidate in candidates:
        observations.setdefault((candidate.issuer_id, candidate.url), candidate)
    rows = connection.execute(
        "WITH inserted AS ("
        "INSERT INTO candidates (issuer_id, url, finder, platform_guess, confidence, "
        "status, reject_reason,review_evidence) SELECT issuer_id, url, finder, platform_guess, confidence, "
        "status, reject_reason,review_evidence FROM jsonb_to_recordset(%s) AS observation(issuer_id text, "
        "url text, finder text, platform_guess text, confidence real, status text, "
        "reject_reason text,review_evidence jsonb) ON CONFLICT (issuer_id, url) DO NOTHING RETURNING *"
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
                        "review_evidence": {
                            "cells": candidate.cells,
                            "evidence_urls": candidate.evidence_urls,
                            "config": candidate.config,
                        },
                    }
                    for candidate in observations.values()
                ]
            ),
        ),
    ).fetchall()
    if task is not None and "ladder" in task.params:
        return _observation_specs(connection, candidates, task)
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


def _observation_specs(
    connection: Connection, candidates: list[Candidate], task: Task
) -> list[TaskSpec]:
    """Keep each cell's observation independent of the shared candidate's status."""
    payload = [
        {
            "issuer_id": c.issuer_id,
            "url": c.url,
            "cells": c.cells,
            "evidence_urls": c.evidence_urls,
            "config": c.config,
            "confidence": c.confidence,
            "finder": c.finder,
            "platform_guess": c.platform_guess,
            "status": c.status,
            "reason": c.reject_reason,
        }
        for c in candidates
    ]
    with connection.cursor(row_factory=dict_row) as cursor:
        rows = cursor.execute(
            """SELECT w.episode_id,w.issuer_id,w.permit_type,c.candidate_id,c.url,
                c.issuer_id AS publisher,i.name,i.kind,jsonb_agg(obs ORDER BY obs_order) AS observations
            FROM discovery_work w CROSS JOIN jsonb_array_elements(%s)
                WITH ORDINALITY AS input(obs,obs_order)
            JOIN candidates c ON c.url=obs->>'url'
                AND c.issuer_id IS NOT DISTINCT FROM (obs->>'issuer_id')
            LEFT JOIN issuers i ON i.issuer_id=c.issuer_id
            WHERE w.task_id=%s AND (obs->'cells'='[]'::jsonb OR
                obs->'cells' @> jsonb_build_array(jsonb_build_array(w.issuer_id,w.permit_type)))
            GROUP BY w.episode_id,w.issuer_id,w.permit_type,c.candidate_id,i.name,i.kind
            ORDER BY c.candidate_id,w.issuer_id,w.permit_type""",
            (Jsonb(payload), task.task_id),
        ).fetchall()
    specs: dict[str, TaskSpec] = {}
    for row in rows:
        observations = row["observations"]
        observation = next(
            (o for o in observations if o["status"] == "needs_review"), observations[0]
        )
        cells = [(row["issuer_id"], row["permit_type"])]
        evidence = observation | {"observations": observations, "cells": cells}
        status = observation["status"]
        if (
            status == "new"
            and connection.execute(
                "SELECT 1 FROM source_cells sc JOIN sources s USING(source_id) "
                "WHERE sc.issuer_id=%s AND sc.permit_type=%s "
                "AND (s.source_id=%s OR starts_with(s.source_id,%s)) "
                f"AND (s.status IN ('active','done') OR {PLANNING_HOLD_SQL})",
                (
                    *cells[0],
                    f"discovery-{row['candidate_id']}",
                    f"discovery-{row['candidate_id']}-verification-",
                    PLAN_FAILURE_PREFIX,
                ),
            ).fetchone()
        ):
            status = "verified"
        evidence["status"] = status
        spec = None
        if status == "new":
            spec = _verification_spec(
                {
                    "candidate_id": row["candidate_id"],
                    "url": row["url"],
                    "issuer_id": row["publisher"],
                    "issuer_name": row["name"],
                    "issuer_kind": row["kind"],
                    "finder": observation["finder"],
                    "platform_guess": observation["platform_guess"],
                    "observation_task_id": task.task_id,
                    "observation_episode_id": str(row["episode_id"]),
                },
                observation["config"],
                cells,
                observation["evidence_urls"],
            )
        inserted = connection.execute(
            "INSERT INTO discovery_observations(episode_id,issuer_id,permit_type,candidate_id,task_id,evidence) "
            "VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING candidate_id",
            (
                row["episode_id"],
                *cells[0],
                row["candidate_id"],
                task.task_id,
                Jsonb(evidence),
            ),
        ).fetchone()
        if inserted is None:
            continue
        if status == "needs_review":
            connection.execute(
                "UPDATE candidates SET status='needs_review',reject_reason=%s,review_evidence=%s "
                "WHERE candidate_id=%s",
                (observation["reason"], Jsonb(evidence), row["candidate_id"]),
            )
        if spec is not None:
            identity = json.dumps(
                {key: value for key, value in spec.params.items() if key != "cells"},
                sort_keys=True,
            )
            previous = specs.get(identity)
            if previous is not None:
                previous_cells = _CELLS.validate_python(previous.params["cells"])
                spec = replace(
                    spec,
                    params=spec.params
                    | {
                        "cells": [
                            [issuer, permit]
                            for issuer, permit in previous_cells + cells
                        ]
                    },
                )
            specs[identity] = spec
            connection.execute(
                "UPDATE cells SET status='searching',updated_at=now() "
                "WHERE issuer_id=%s AND permit_type=%s AND status='expected' AND retired_at IS NULL",
                cells[0],
            )
    return list(specs.values())


def settle_observations(
    connection: Connection, task_id: int, params: Params, status: str, reason: str
) -> None:
    """Settle only this probe's scope, retaining other observations' reviews."""
    candidate_id = params["candidate_id"]
    cells = _CELLS.validate_python(params["cells"])
    connection.execute(
        "UPDATE discovery_observations SET evidence=evidence || %s "
        "WHERE candidate_id=%s AND ("
        "evidence->>'verification_task_id'=%s OR (task_id=%s AND episode_id::text=%s "
        "AND EXISTS (SELECT 1 FROM jsonb_array_elements(%s) cell "
        "WHERE cell=jsonb_build_array(issuer_id,permit_type))))",
        (
            Jsonb(
                {"status": status, "reason": reason, "verification_task_id": task_id}
            ),
            candidate_id,
            str(task_id),
            params.get("observation_task_id"),
            params.get("observation_episode_id"),
            Jsonb(cells),
        ),
    )
    connection.execute(
        "UPDATE candidates c SET status='needs_review',reject_reason=o.evidence->>'reason', "
        "review_evidence=o.evidence FROM discovery_observations o "
        "WHERE c.candidate_id=%s AND o.candidate_id=c.candidate_id "
        "AND o.evidence->>'status'='needs_review'",
        (candidate_id,),
    )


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
    settle_observations(
        connection, task.task_id, task.params, verification.status, verification.reason
    )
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
    prior = connection.execute(
        "SELECT status FROM sources WHERE source_id=%s", (source_id,)
    ).fetchone()
    if prior is not None and prior[0] == "gone":
        source_id = f"{source_id}-verification-{task.task_id}"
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
