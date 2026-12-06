"""Read the source and check evidence shared by the M1 report and its coverage targets."""

from dataclasses import dataclass
from datetime import date
from typing import Any, Self

from psycopg import Connection
from psycopg.rows import dict_row

type Row = dict[str, Any]

FILED_REQUEST_SQL = """filed_at IS NOT NULL AND status <> 'draft'
    AND nullif(btrim(requester),'') IS NOT NULL AND nullif(btrim(law),'') IS NOT NULL
    AND nullif(btrim(channel),'') IS NOT NULL"""


@dataclass
class SourceChecks:
    sources: list[Row]
    latest: dict[tuple[str, str], Row]

    @classmethod
    def read(cls, db: Connection[Any]) -> Self:
        with db.cursor(row_factory=dict_row) as cursor:
            sources = cursor.execute(
                """WITH task_totals AS (
                       SELECT source_id, count(*) AS task_count,
                              greatest(max(finished_at),max(created_at)) AS last_task_at,
                              string_agg(DISTINCT last_error,'; ') FILTER (
                                  WHERE status IN ('blocked','dead') AND nullif(btrim(last_error),'') IS NOT NULL
                              ) AS failure_reasons
                       FROM tasks GROUP BY source_id
                   ), events AS (
                       SELECT source_id,max(occurred_at) AS last_event_at
                       FROM ops_task_events GROUP BY source_id
                   ), bps AS (
                       SELECT sc.source_id,array_agg(DISTINCT sc.issuer_id ORDER BY sc.issuer_id) AS issuer_ids
                       FROM source_cells sc JOIN issuer_bps b USING(issuer_id)
                       JOIN cells c USING(issuer_id,permit_type)
                       WHERE sc.permit_type='building' AND c.retired_at IS NULL
                       GROUP BY sc.source_id
                   )
                   SELECT s.*, coalesce(t.task_count,0) AS task_count,
                          greatest(t.last_task_at,e.last_event_at) AS last_task_at,
                          coalesce(b.issuer_ids,ARRAY[]::text[]) AS bps_issuer_ids,
                          t.failure_reasons
                   FROM sources s LEFT JOIN task_totals t USING(source_id)
                   LEFT JOIN events e USING(source_id) LEFT JOIN bps b USING(source_id)
                   WHERE s.issuer_id IS NOT NULL ORDER BY s.source_id"""
            ).fetchall()
            latest = cursor.execute(
                "SELECT DISTINCT ON (source_id, check_name) * FROM completeness_checks "
                "ORDER BY source_id, check_name, checked_at DESC, check_id DESC"
            ).fetchall()
            checks = {(row["source_id"], row["check_name"]): row for row in latest}
        return cls(sources, checks)


def is_current(check: Row | None, source: Row, as_of: date) -> bool:
    if check is None or (
        source["last_task_at"] is not None
        and check["checked_at"] < source["last_task_at"]
    ):
        return False
    return bool(
        check["check_name"] != "total_reconciles"
        or check["details"].get("as_of") == as_of.isoformat()
    )


def is_waived(check: Row) -> bool:
    return bool((check["waived_by"] or "").strip()) and bool(
        (check["waiver_reason"] or "").strip()
    )
