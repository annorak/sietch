"""Claim work, maintain the lease and dispatch the selected connector."""

from collections.abc import Callable, Mapping
from concurrent.futures import Future, ThreadPoolExecutor, wait
from contextlib import AbstractContextManager
from threading import Event
from time import monotonic

import structlog
from prometheus_client import Counter

from permits.connectors.base import Connector
from permits.core.models import Lane, Outcome, Result, Task
from permits.db.queue import Queue
from permits.fetch.errors import (
    BlockedError,
    BrowserRequired,
    GoneError,
    HostBusyError,
    ShapeError,
    TemporaryError,
)
from permits.fetch.fetcher import Fetcher
from permits.worker.outcomes import from_fetch_error

type FetcherFactory = Callable[[Task, str, Event], AbstractContextManager[Fetcher]]

_HEARTBEAT_SECONDS = 5 * 60
_ERROR_BACKOFF_SECONDS = 1
_REDISCOVERY_POLL_SECONDS = 60
_CLAIMS = Counter("permits_worker_claims", "Tasks claimed", ["lane"])
_ERRORS = Counter("permits_worker_errors", "Unexpected worker errors", ["lane"])
_OUTCOMES = Counter(
    "permits_worker_outcomes", "Results handled by workers", ["lane", "outcome"]
)
_log = structlog.get_logger()


def _dispatch(
    task: Task,
    connectors: Mapping[str, Connector],
    fetcher_for: FetcherFactory,
    lease_lost: Event,
) -> Result:
    connector = connectors[task.source.platform]
    with fetcher_for(task, connector.version, lease_lost) as fetcher:
        return connector.run(task, fetcher)


def _wait_for_task(
    queue: Queue, task: Task, work: Future[Result], lease_lost: Event
) -> bool:
    try:
        while not wait((work,), timeout=_HEARTBEAT_SECONDS).done:
            if not queue.heartbeat(task):
                _log.warning(
                    "lease_lost", task_id=task.task_id, worker_id=task.worker_id
                )
                return False
        return True
    finally:
        if not work.done():
            lease_lost.set()
            wait((work,))


def _worker_error(
    event: str, lane: Lane, worker_id: str | None, task: Task | None
) -> None:
    _ERRORS.labels(lane).inc()
    _log.exception(
        event,
        lane=lane,
        worker_id=worker_id,
        task_id=task.task_id if task is not None else None,
        platform=task.source.platform if task is not None else None,
    )


def _finish_task(
    queue: Queue, task: Task, work: Future[Result], stopping: Event
) -> None:
    try:
        result = work.result()
    except BrowserRequired:
        if queue.move_to_browser(task):
            _log.info("browser_required", task_id=task.task_id)
        else:
            _log.warning("lease_lost", task_id=task.task_id, worker_id=task.worker_id)
        return
    except HostBusyError as error:
        if queue.postpone(task, until=error.send_at):
            _log.info(
                "host_busy", task_id=task.task_id, send_at=error.send_at.isoformat()
            )
        else:
            _log.warning("lease_lost", task_id=task.task_id, worker_id=task.worker_id)
        return
    except (TemporaryError, BlockedError, GoneError, ShapeError) as error:
        result = from_fetch_error(error)
    except Exception as error:  # noqa: BLE001 - retry unexpected connector failures
        _worker_error("connector_crash", task.lane, task.worker_id, task)
        _record_outcome(
            queue, task, Result(Outcome.RETRY, note=f"unexpected error: {error!r}")
        )
        stopping.wait(_ERROR_BACKOFF_SECONDS)
        return
    _record_outcome(queue, task, result)


def _record_outcome(queue: Queue, task: Task, result: Result) -> None:
    if not queue.finish(task, result):
        _log.warning("lease_lost", task_id=task.task_id, worker_id=task.worker_id)
        return
    _OUTCOMES.labels(task.lane, result.outcome.value).inc()
    _log.info(
        "task_outcome",
        task_id=task.task_id,
        lane=task.lane,
        outcome=result.outcome.value,
    )


def run_worker(
    lane: Lane,
    worker_id: str,
    queue: Queue,
    connectors: Mapping[str, Connector],
    fetcher_for: FetcherFactory,
    stopping: Event,
    *,
    refresh_queue: Callable[[], Queue] | None = None,
) -> None:
    """Stop claiming on shutdown and keep the active task leased through drain."""
    next_rediscovery_poll = 0.0
    _ERRORS.labels(lane)
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="connector") as pool:
        while not stopping.is_set():
            task = None
            try:
                if refresh_queue is not None:
                    queue = refresh_queue()
                if lane == "discovery" and monotonic() >= next_rediscovery_poll:
                    next_rediscovery_poll = monotonic() + _REDISCOVERY_POLL_SECONDS
                    queue.reconcile_rediscovery()
                    queue.reconcile_candidates(deferred_only=True)
                    queue.advance_discovery()
                if stopping.is_set():
                    break
                task = queue.claim(lane=lane, worker_id=worker_id)
                if task is None:
                    stopping.wait(1)
                    continue
                _CLAIMS.labels(lane).inc()
                lease_lost = Event()
                work = pool.submit(_dispatch, task, connectors, fetcher_for, lease_lost)
                if _wait_for_task(queue, task, work, lease_lost):
                    _finish_task(queue, task, work, stopping)
            except Exception:  # noqa: BLE001 - keep serving after a queue operation fails
                _worker_error("worker_error", lane, worker_id, task)
                stopping.wait(_ERROR_BACKOFF_SECONDS)
