"""Serve current operational measurements from Postgres."""

from collections.abc import Iterator
from datetime import datetime
from wsgiref.simple_server import make_server

import psycopg
from prometheus_client import CollectorRegistry, make_wsgi_app
from prometheus_client.core import GaugeMetricFamily
from psycopg.types.json import Jsonb

from permits.connectors.registry import disabled_platforms
from permits.core.config import Settings
from permits.iceberg.reconcile import Reconciliation


def publish_reconciliation(
    settings: Settings, started: datetime, report: Reconciliation
) -> None:
    with psycopg.connect(
        settings.database_url.get_secret_value(), connect_timeout=5
    ) as db:
        db.execute(
            """INSERT INTO ops_reconciliations
               (checked_at, missing_objects, orphan_objects, inventory_at, storage_daily)
               VALUES (%s, %s, %s, %s, %s)""",
            (
                started,
                report.missing_objects,
                report.orphan_objects,
                report.inventory_at or started,
                Jsonb(
                    [
                        {"day": day, "objects": objects, "bytes": size}
                        for day, objects, size in report.storage_daily
                    ]
                ),
            ),
        )


class OperationsCollector:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def collect(self) -> Iterator[GaugeMetricFamily]:
        from permits.db.queue import CLAIMABLE_TASK_SQL

        disabled = sorted(disabled_platforms(self.settings))
        with psycopg.connect(
            self.settings.database_url.get_secret_value(),
            connect_timeout=3,
            options="-c statement_timeout=3000 -c default_transaction_read_only=on",
        ) as db:
            ready, last_done = next(
                db.execute(
                    "SELECT EXISTS (SELECT 1 FROM tasks t JOIN sources s USING(source_id) "
                    "JOIN hosts h ON h.host = t.host WHERE t.lane IN ('http','browser','discovery') AND "
                    + CLAIMABLE_TASK_SQL
                    + "), "
                    "coalesce(extract(epoch FROM max(occurred_at)),0) "
                    "FROM ops_task_events WHERE status='done'",
                    (disabled, disabled),
                )
            )
            report = db.execute(
                "SELECT missing_objects, orphan_objects, extract(epoch FROM checked_at) "
                "FROM ops_reconciliations ORDER BY checked_at DESC LIMIT 1"
            ).fetchone()
        yield GaugeMetricFamily(
            "permits_ready_tasks", "1 if a worker can claim a task.", value=int(ready)
        )
        yield GaugeMetricFamily(
            "permits_last_done_timestamp_seconds",
            "Most recent successful task completion since event recording began.",
            value=last_done,
        )
        if report is not None:
            yield GaugeMetricFamily(
                "permits_missing_raw_objects",
                "Missing objects at last published reconciliation.",
                value=report[0],
            )
            yield GaugeMetricFamily(
                "permits_orphan_raw_objects",
                "Orphans at last published reconciliation.",
                value=report[1],
            )
            yield GaugeMetricFamily(
                "permits_reconciliation_timestamp_seconds",
                "Start of the last published comparison.",
                value=report[2],
            )


def serve(settings: Settings) -> None:
    registry = CollectorRegistry()
    registry.register(OperationsCollector(settings))
    with make_server(
        "0.0.0.0", settings.metrics_port, make_wsgi_app(registry)
    ) as server:
        server.serve_forever()
