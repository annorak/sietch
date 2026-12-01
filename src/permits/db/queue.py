"""Postgres task claims, leases and completion transactions."""

from datetime import datetime

from permits.core.models import Lane, Result, Source, Task, TaskSpec


class Queue:
    """Own the transaction that changes a task and all of its dependent rows."""

    def enqueue(self, source: Source, specs: list[TaskSpec]) -> None:
        """Insert root tasks idempotently by source, kind and canonical params hash."""
        raise NotImplementedError

    def claim(self, lane: Lane, worker_id: str) -> Task | None:
        """Lease one eligible task from an active source and return its joined source."""
        raise NotImplementedError

    def heartbeat(self, task_id: int, worker_id: str) -> bool:
        """Extend an owned running lease. False tells the worker to stop."""
        raise NotImplementedError

    def postpone(self, task_id: int, worker_id: str, until: datetime) -> None:
        """Release an owned host-busy task and refund the claim attempt."""
        raise NotImplementedError

    def finish(self, task_id: int, worker_id: str, result: Result) -> None:
        """Check ownership, insert children and apply section 9.3 effects atomically."""
        raise NotImplementedError

    def reap(self) -> int:
        """Release expired leases, exhausting tasks at their attempt limit."""
        raise NotImplementedError
