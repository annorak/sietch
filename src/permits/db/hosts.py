"""Global per-host request budgets in Postgres."""

from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta
from time import monotonic
from typing import cast

from psycopg import Connection, errors
from psycopg.pq import TransactionStatus

from permits.db.send_gates import SendGates

_LOCK_WAIT_SECONDS = 60

_RESERVE_SLOT = """
    UPDATE hosts
    SET next_slot_at = greatest(next_slot_at, paused_until, now())
                       + make_interval(secs => min_interval_ms / 1000.0)
    WHERE host = %s
    RETURNING next_slot_at - make_interval(secs => min_interval_ms / 1000.0) AS send_at
"""

_BEGIN_SEND = """
    WITH prior AS (
        SELECT host, request_in_flight FROM hosts WHERE host = %s FOR UPDATE
    )
    UPDATE hosts h SET next_slot_at = greatest(
        next_slot_at, paused_until, clock_timestamp() + CASE
            WHEN prior.request_in_flight
            THEN make_interval(secs => min_interval_ms / 1000.0)
            ELSE interval '0 seconds' END
    ), request_in_flight = true
    FROM prior WHERE h.host = prior.host
    RETURNING next_slot_at, next_slot_at - clock_timestamp(),
              min_interval_ms, prior.request_in_flight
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

    def __init__(self, connection: Connection, gates: SendGates | None = None) -> None:
        self._connection = connection
        self._gates = gates

    def _new_gates(self, on_failure: Callable[[], None] | None = None) -> SendGates:
        info = self._connection.info
        return SendGates(
            Connection.connect(
                info.dsn,
                password=info.password,
                autocommit=True,
                options=f"{info.options} -c statement_timeout=10000",
            ),
            on_failure=on_failure,
        )

    @contextmanager
    def sending(
        self, *, on_failure: Callable[[], None] | None = None
    ) -> Iterator["Hosts"]:
        """Share one dedicated advisory-lock session for this worker's lifetime."""
        with self._new_gates(on_failure) as gates:
            yield Hosts(self._connection, gates)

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
        """Yield seconds until send. Retain the gate through headers and cooldown."""
        if self._connection.info.transaction_status != TransactionStatus.IDLE:
            raise RuntimeError("Host sends require a connection outside a transaction")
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
        if self._gates is not None:
            with self._locked_slot(host, self._gates) as delay:
                yield delay
            return
        gates = self._new_gates().__enter__()
        try:
            with self._locked_slot(host, gates) as delay:
                yield delay
        finally:
            gates.retire()

    @contextmanager
    def _locked_slot(self, host: str, gates: SendGates) -> Iterator[float]:
        deadline = monotonic() + _LOCK_WAIT_SECONDS
        while True:
            self._acquire_send_lock(host, gates, deadline)
            cooling = False
            try:
                with self._connection.transaction():
                    send_at, remaining, interval_ms, abandoned = next(
                        self._connection.execute(_BEGIN_SEND, (host,))
                    )
                if abandoned:
                    # The prior session disappeared before its monotonic timer elapsed.
                    gates.cool(host, interval_ms / 1000)
                    cooling = True
                if remaining.total_seconds() > max(0.0, deadline - monotonic()):
                    if not abandoned:
                        self._clear_unsent(host)
                    raise HostBusyError(send_at)
                if abandoned:
                    continue
                try:
                    yield max(0.0, remaining.total_seconds())
                finally:
                    interval_ms = self._record_send(host)
                    gates.cool(host, interval_ms / 1000)
                    cooling = True
                return
            finally:
                if not cooling:
                    gates.release(host)

    def _clear_unsent(self, host: str) -> None:
        with self._connection.transaction():
            self._connection.execute(
                "UPDATE hosts SET request_in_flight = false WHERE host = %s", (host,)
            )

    def _record_send(self, host: str) -> int:
        with self._connection.transaction():
            (interval_ms,) = next(
                self._connection.execute(
                    """
                    UPDATE hosts SET next_slot_at = greatest(
                        next_slot_at, paused_until, clock_timestamp()
                          + make_interval(secs => min_interval_ms / 1000.0)
                    ) WHERE host = %s RETURNING min_interval_ms
                    """,
                    (host,),
                )
            )
        return cast(int, interval_ms)

    def _acquire_send_lock(self, host: str, gates: SendGates, deadline: float) -> None:
        with ExitStack() as handoff:
            try:
                with self._connection.transaction():
                    self._set_lock_timeout(deadline)
                    # Only one waiter may transfer the bigint send gate. Postgres
                    # keeps two-int advisory keys in a separate lock namespace.
                    self._connection.execute(
                        """
                        SELECT pg_advisory_xact_lock((key >> 32)::integer, key::bit(32)::integer)
                        FROM hashtextextended(%s, 0) AS key
                        """,
                        (host,),
                    )
                    acquired = self._transfer_send_gate(host, gates, deadline)
                    if acquired:
                        handoff.callback(gates.release, host)
            except errors.LockNotAvailable:
                pass
            else:
                if acquired:
                    handoff.pop_all()
                    return
        with self._connection.transaction():
            (send_at,) = next(
                self._connection.execute(
                    "SELECT greatest(next_slot_at, paused_until, clock_timestamp() + interval '1 second') "
                    "FROM hosts WHERE host = %s",
                    (host,),
                )
            )
        raise HostBusyError(send_at)

    def _transfer_send_gate(self, host: str, gates: SendGates, deadline: float) -> bool:
        if gates.try_acquire(host):
            return True
        if monotonic() >= deadline:
            return False
        with self._connection.transaction(force_rollback=True):
            self._set_lock_timeout(deadline)
            self._connection.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (host,)
            )
        # The savepoint released the bigint lock, but we still own the turn.
        return gates.try_acquire(host)

    def _set_lock_timeout(self, deadline: float) -> None:
        milliseconds = max(1, int((deadline - monotonic()) * 1000))
        self._connection.execute(
            "SELECT set_config('lock_timeout', %s, true)", (f"{milliseconds}ms",)
        )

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
