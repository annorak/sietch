"""Process lifecycle and service connections for a single worker lane."""

import signal
from contextlib import AbstractContextManager, ExitStack
from decimal import Decimal
from functools import partial
from threading import Event
from types import FrameType
from uuid import uuid4

import psycopg
import structlog
from prometheus_client import start_http_server

from permits.checks.tier1 import run_tier1
from permits.cli.discover import discovery_finders
from permits.cli.planning import plan_source
from permits.connectors.registry import build_registry, disabled_platforms, task_budgets
from permits.core.config import Settings
from permits.core.models import Lane, Task
from permits.db.discovery import BUILTIN_FINDER_PLATFORMS
from permits.db.finder_spend import reserve_finder_send
from permits.db.hosts import Hosts
from permits.db.queue import Queue
from permits.fetch.fetcher import Fetcher, open_fetcher
from permits.storage.client import create_s3_client
from permits.storage.raw import RawStore
from permits.storage.staging import Staging
from permits.worker.runtime import run_worker


def serve(settings: Settings, lane: Lane) -> None:
    stopping = Event()

    def drain(signum: int, frame: FrameType | None) -> None:
        stopping.set()

    structlog.configure(
        processors=[
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            structlog.processors.add_log_level,
            structlog.processors.format_exc_info,
            structlog.processors.JSONRenderer(),
        ]
    )
    log = structlog.get_logger()
    worker_id = f"{settings.worker_id}/{uuid4()}"
    connectors = build_registry()
    disabled = disabled_platforms(settings)
    connect = partial(
        psycopg.connect,
        settings.database_url.get_secret_value(),
        connect_timeout=10,
        autocommit=True,
    )
    with ExitStack() as resources:
        for sig in (signal.SIGTERM, signal.SIGINT):
            previous = signal.signal(sig, drain)
            resources.callback(signal.signal, sig, previous)

        def make_queue(connection: psycopg.Connection) -> Queue:
            return Queue(
                connection,
                max_claim_seconds=settings.max_claim_seconds,
                task_budgets=task_budgets(connectors),
                finder_budgets=settings.finder_budgets,
                backfill_as_of=settings.backfill_as_of,
                disabled_platforms=disabled,
                on_source_verified=partial(plan_source, mode="initial"),
                on_source_finished=partial(
                    run_tier1,
                    empty_month_neighbor_threshold=settings.empty_month_neighbor_threshold,
                ),
            )

        queue_db = connect()
        resources.callback(lambda: queue_db.close())
        fetch_session = resources.enter_context(ExitStack())
        fetch_db = fetch_session.enter_context(connect())
        hosts = resources.enter_context(
            Hosts(fetch_db).sending(on_failure=stopping.set)
        )
        staging = Staging(fetch_db)
        if lane in {"discovery", "browser"}:
            from permits.discovery.verify import VerifyConnector

            verifier = VerifyConnector()
            connectors[verifier.platform] = verifier
        if lane == "discovery":
            connectors.update(build_registry(discovery_finders(fetch_db, settings)))
        queue = make_queue(queue_db)

        def refresh_connections() -> Queue:
            nonlocal queue_db, queue, fetch_db, hosts, staging
            if queue_db.closed:
                queue_db = connect()
                queue = make_queue(queue_db)
            if fetch_db.closed:
                fetch_session.close()
                connection = fetch_session.enter_context(connect())
                hosts, staging = hosts.with_connection(connection), Staging(connection)
                fetch_db = connection
            return queue

        client = create_s3_client(settings)
        resources.callback(client.close)
        raw = RawStore(client, settings.s3_bucket)
        server, thread = start_http_server(settings.metrics_port)
        resources.callback(thread.join)
        resources.callback(server.server_close)
        resources.callback(server.shutdown)

        def fetcher_for(
            task: Task, version: str, lease_lost: Event
        ) -> AbstractContextManager[Fetcher]:
            reserve = None
            reserve_priced = None
            if task.source.platform in BUILTIN_FINDER_PLATFORMS:
                if task.finder_run_id is None:
                    raise ValueError(f"Finder task {task.task_id} has no budget run")
                reserve = partial(
                    reserve_finder_send,
                    fetch_db,
                    task.finder_run_id,
                    task.source.platform,
                )

                def reserve_priced(maximum: Decimal) -> None:
                    reserve(max_dollars=maximum)

            return open_fetcher(
                task,
                version,
                hosts,
                raw,
                staging,
                lease_lost=lease_lost,
                reserve_send=reserve,
                reserve_priced_send=reserve_priced,
            )

        log.info(
            "worker_started",
            lane=lane,
            worker_id=worker_id,
            metrics_port=server.server_port,
            disabled_platforms=sorted(disabled),
        )
        run_worker(
            lane,
            worker_id,
            queue,
            connectors,
            fetcher_for,
            stopping,
            refresh_queue=refresh_connections,
        )
        log.info("worker_drained", lane=lane, worker_id=worker_id)
