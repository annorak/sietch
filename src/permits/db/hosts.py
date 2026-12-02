"""Global per-host request budgets in Postgres."""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import cast

from psycopg import Connection, errors
from psycopg.pq import TransactionStatus

_LOCK_WAIT_SECONDS = 60

_RESERVE_SLOT = """
    UPDATE hosts
    SET next_slot_at = greatest(next_slot_at, paused_until, now())
                       + make_interval(secs => min_interval_ms / 1000.0)
    WHERE host = %s
    RETURNING next_slot_at - make_interval(secs => min_interval_ms / 1000.0) AS send_at
"""


class HostBusyError(Exception):
    """Return a task to the queue without consuming an attempt."""

    def __init__(self, send_at: datetime) -> None:
        """Carry the next eligible send time for postponement."""
        super().__init__(f"Host slot available at {send_at.isoformat()}")
        self.send_at = send_at

    send_at: datetime


class Hosts:
    """Share send slots, pauses and consecutive failure counts across workers."""

    def __init__(self, connection: Connection) -> None:
        self._connection = connection

    def reserve(self, host: str) -> datetime:
        """Atomically reserve a slot for the actual request host."""
        with self._connection.transaction(), self._connection.cursor() as cur:
            row = cur.execute(_RESERVE_SLOT, (host,)).fetchone()
            if row is None:
                cur.execute(
                    "INSERT INTO hosts (host) VALUES (%s) ON CONFLICT (host) DO NOTHING",
                    (host,),
                )
                row = next(cur.execute(_RESERVE_SLOT, (host,)))
            return cast(datetime, row[0])

    @contextmanager
    def send_slot(self, host: str) -> Iterator[float]:
        """Hold the send lock through headers and yield seconds to wait on the DB budget."""
        if self._connection.info.transaction_status != TransactionStatus.IDLE:
            raise RuntimeError("Host sends require a connection outside a transaction")
        self._acquire_send_lock(host)
        try:
            with self._connection.transaction():
                send_at, remaining = next(
                    self._connection.execute(
                        """
                        UPDATE hosts
                        SET next_slot_at = greatest(
                                next_slot_at, paused_until,
                                clock_timestamp() + CASE WHEN request_in_flight
                                    THEN make_interval(secs => min_interval_ms / 1000.0)
                                    ELSE interval '0 seconds' END
                            ),
                            request_in_flight = true
                        WHERE host = %s
                        RETURNING next_slot_at, next_slot_at - clock_timestamp()
                        """,
                        (host,),
                    )
                )
            wait_seconds = remaining.total_seconds()
            if wait_seconds > _LOCK_WAIT_SECONDS:
                with self._connection.transaction():
                    self._connection.execute(
                        "UPDATE hosts SET request_in_flight = false WHERE host = %s",
                        (host,),
                    )
                raise HostBusyError(send_at)
            try:
                yield max(0.0, wait_seconds)
            finally:
                with self._connection.transaction():
                    self._connection.execute(
                        """
                        UPDATE hosts
                        SET next_slot_at = greatest(
                                next_slot_at, paused_until,
                                clock_timestamp()
                                + make_interval(secs => min_interval_ms / 1000.0)
                            ),
                            request_in_flight = false
                        WHERE host = %s
                        """,
                        (host,),
                    )
        finally:
            with self._connection.transaction():
                self._connection.execute(
                    "SELECT pg_advisory_unlock(hashtextextended(%s, 0))", (host,)
                )

    def _acquire_send_lock(self, host: str) -> None:
        with self._connection.transaction():
            row = self._connection.execute(
                "SELECT greatest(next_slot_at, paused_until), clock_timestamp() "
                "FROM hosts WHERE host = %s",
                (host,),
            ).fetchone()
            if row is None:
                self._connection.execute(
                    "INSERT INTO hosts (host) VALUES (%s) ON CONFLICT (host) DO NOTHING",
                    (host,),
                )
        if row is not None and row[0] - row[1] > timedelta(seconds=_LOCK_WAIT_SECONDS):
            raise HostBusyError(row[0])
        try:
            with self._connection.transaction():
                self._connection.execute(
                    "SELECT set_config('lock_timeout', %s, true)",
                    (f"{max(1, _LOCK_WAIT_SECONDS * 1000)}ms",),
                )
                self._connection.execute(
                    "SELECT pg_advisory_lock(hashtextextended(%s, 0))", (host,)
                )
        except errors.LockNotAvailable as exc:
            with self._connection.transaction():
                (send_at,) = next(
                    self._connection.execute(
                        "SELECT greatest(next_slot_at, paused_until, "
                        "clock_timestamp() + interval '1 second') "
                        "FROM hosts WHERE host = %s",
                        (host,),
                    )
                )
            raise HostBusyError(send_at) from exc

    def record_response(self, host: str, *, succeeded: bool) -> None:
        """Reset or increment the failure count and apply the section 9.6 pause."""
        with self._connection.transaction():
            updated = self._connection.execute(
                """
                UPDATE hosts
                SET consecutive_failures = CASE WHEN %(succeeded)s THEN 0
                                                ELSE consecutive_failures + 1 END,
                    paused_until = CASE
                        WHEN NOT %(succeeded)s AND (
                            consecutive_failures = 9 OR (
                                consecutive_failures >= 10 AND
                                (paused_until IS NULL OR paused_until <= now())
                            )
                        ) THEN greatest(paused_until, now() + interval '1 hour')
                        ELSE paused_until
                    END
                WHERE host = %(host)s
                """,
                {"host": host, "succeeded": succeeded},
            )
            if updated.rowcount != 1:
                raise ValueError(f"No host budget registered for {host!r}")
