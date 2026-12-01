"""Claim work, maintain the lease and dispatch the selected connector."""

from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager

from permits.connectors.base import Connector
from permits.core.models import Lane, Task
from permits.db.queue import Queue
from permits.fetch.fetcher import Fetcher


def run_worker(
    lane: Lane,
    worker_id: str,
    queue: Queue,
    connectors: Mapping[str, Connector],
    fetcher_for: Callable[[Task, str], AbstractContextManager[Fetcher]],
    should_stop: Callable[[], bool],
) -> None:
    """Heartbeat during work, postpone busy hosts, and finish owned tasks before shutdown."""
    raise NotImplementedError
