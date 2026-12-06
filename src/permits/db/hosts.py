"""Global per-host request budgets in Postgres."""

from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from time import monotonic
from typing import cast
from urllib.parse import urlsplit

from psycopg import Connection, errors
from psycopg.pq import TransactionStatus

from permits.db.send_gates import SendGates

_LOCK_WAIT_SECONDS = 60
_ROBOTS_CACHE_SECONDS = 24 * 60 * 60

_RESERVE_SLOT = """
    UPDATE hosts
    SET next_slot_at = greatest(next_slot_at, paused_until, now())
                       + make_interval(secs => min_interval_ms / 1000.0)
    WHERE host = %s
    RETURNING CASE WHEN manual_hold THEN clock_timestamp() + interval '1 hour'
                   ELSE next_slot_at - make_interval(secs => min_interval_ms / 1000.0)
              END AS send_at, manual_hold
"""

_BEGIN_SEND = """
    WITH prior AS (
        SELECT host, request_in_flight FROM hosts WHERE host = %s FOR UPDATE
    )
    UPDATE hosts h SET next_slot_at = greatest(
        next_slot_at, clock_timestamp() + CASE
            WHEN prior.request_in_flight
            THEN make_interval(secs => min_interval_ms / 1000.0)
            ELSE interval '0 seconds' END
    ), request_in_flight = true
    FROM prior WHERE h.host = prior.host AND NOT h.manual_hold
    RETURNING greatest(next_slot_at, paused_until),
              greatest(next_slot_at, paused_until) - clock_timestamp(),
              min_interval_ms, prior.request_in_flight
"""


class HostBusyError(Exception):
    """Return a task to the queue without consuming an attempt."""

    def __init__(self, send_at: datetime) -> None:
        """Carry the next eligible send time for postponement."""
        super().__init__(f"Host slot available at {send_at.isoformat()}")
        self.send_at = send_at

    send_at: datetime


@dataclass(frozen=True)
class RobotsEntry:
    """A cached body, or an unreachable origin with an optional retry hint."""

    body: bytes | None
    retry_after_s: int | None


class RobotsCache:
    """Read an origin's policy and serialize refreshes across workers."""

    def __init__(self, connection: Connection, origin: str, scope: ExitStack) -> None:
        self._connection = connection
        self._origin = origin
        self._scope = scope
        self._refresh: Connection | None = None

    def _fresh(self, connection: Connection) -> RobotsEntry | None:
        with connection.transaction():
            row = connection.execute(
                """
                SELECT body, ceil(remaining_s) FROM (
                    SELECT body, lifetime_s - extract(epoch FROM clock_timestamp() - fetched_at)
                        AS remaining_s FROM robots_cache WHERE origin=%s
                ) AS policy WHERE remaining_s > 0
                """,
                (self._origin,),
            ).fetchone()
        if row is None:
            return None
        body, remaining = row
        return RobotsEntry(body, int(remaining) if body is None else None)

    def read(self) -> RobotsEntry | None:
        """Return current rules or acquire the refresh lock for a cache miss."""
        entry = self._fresh(self._connection)
        if entry is not None or self._refresh is not None:
            return entry
        info = self._connection.info
        refresh = self._scope.enter_context(
            Connection.connect(info.dsn, password=info.password, autocommit=True)
        )
        acquired, retry_at = next(
            refresh.execute(
                "SELECT pg_try_advisory_lock(hashtextextended(%s, 1)), "
                "clock_timestamp() + interval '1 second'",
                (self._origin,),
            )
        )
        if not acquired:
            raise HostBusyError(retry_at)
        entry = self._fresh(refresh)
        if entry is None:
            self._refresh = refresh
        return entry

    def store(
        self,
        body: bytes | None,
        *,
        crawl_delay_ms: int = 0,
        retry_after_s: int | None = None,
    ) -> RobotsEntry:
        """Publish the policy and host cooldown together before releasing the lock."""
        if self._refresh is None:
            raise RuntimeError("Robots refresh requires a cache miss")
        lifetime = max(_ROBOTS_CACHE_SECONDS, retry_after_s or 0)
        with self._refresh.transaction():
            self._refresh.execute(
                """
                INSERT INTO robots_cache (origin, body, fetched_at, lifetime_s)
                VALUES (%s, %s, clock_timestamp(), %s)
                ON CONFLICT (origin) DO UPDATE SET body=excluded.body,
                    fetched_at=excluded.fetched_at, lifetime_s=excluded.lifetime_s
                """,
                (self._origin, body, lifetime),
            )
            if crawl_delay_ms:
                host = urlsplit(self._origin).hostname
                assert host is not None
                _raise_crawl_delay(self._refresh, host, crawl_delay_ms)
        return RobotsEntry(body, lifetime if body is None else None)


def _raise_crawl_delay(connection: Connection, host: str, delay_ms: int) -> None:
    connection.execute(
        "UPDATE hosts SET min_interval_ms=%(delay)s, next_slot_at=greatest(next_slot_at, "
        "clock_timestamp() + make_interval(secs => %(delay)s / 1000.0)) "
        "WHERE host=%(host)s AND min_interval_ms<%(delay)s",
        {"host": host, "delay": delay_ms},
    )


class Hosts:
    """Share send slots, pauses and consecutive failure counts across workers."""

    def __init__(self, connection: Connection, gates: SendGates | None = None) -> None:
        self._connection = connection
        self._gates = gates

    def with_connection(self, connection: Connection) -> "Hosts":
        """Replace the host-budget session while retaining active send locks and cooldowns."""
        return Hosts(connection, self._gates)

    @contextmanager
    def robots_cache(self, origin: str) -> Iterator[RobotsCache]:
        """Release the refresh session on success, failure or cancellation."""
        with ExitStack() as scope:
            yield RobotsCache(self._connection, origin, scope)

    def raise_crawl_delay(self, host: str, delay_ms: int) -> None:
        """Apply a newly matched crawl delay without shortening a host's cooldown."""
        with self._connection.transaction():
            _raise_crawl_delay(self._connection, host, delay_ms)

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
            if row[1]:
                raise HostBusyError(row[0])
            return cast(datetime, row[0])

    @contextmanager
    def send_slot(self, host: str) -> Iterator[float]:
        """Yield seconds until send. Retain the gate through headers and cooldown."""
        if self._connection.info.transaction_status != TransactionStatus.IDLE:
            raise RuntimeError("Host sends require a connection outside a transaction")
        with self._connection.transaction():
            row = self._connection.execute(
                "SELECT greatest(next_slot_at, paused_until, CASE WHEN manual_hold "
                "THEN clock_timestamp() + interval '1 hour' END), clock_timestamp() "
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
                    row = self._connection.execute(_BEGIN_SEND, (host,)).fetchone()
                    if row is None:
                        held = self._connection.execute(
                            "SELECT clock_timestamp() + interval '1 hour' FROM hosts "
                            "WHERE host=%s AND manual_hold",
                            (host,),
                        ).fetchone()
                        if held is None:
                            raise ValueError(f"No host budget registered for {host!r}")
                        raise HostBusyError(held[0])
                    send_at, remaining, interval_ms, abandoned = row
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
                        next_slot_at, clock_timestamp()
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

    def set_rate(self, host: str, *, min_interval_ms: int) -> None:
        """Adjust a registered budget without shortening a reserved cooldown."""
        host = self._validate_host(host)
        if min_interval_ms <= 0:
            raise ValueError("min_interval_ms must be positive")
        with self._connection.transaction():
            self._connection.execute(
                "INSERT INTO hosts (host) VALUES (%s) ON CONFLICT DO NOTHING", (host,)
            )
            self._connection.execute(
                "UPDATE hosts SET min_interval_ms=%s, next_slot_at=greatest("
                "next_slot_at, now() + make_interval(secs => %s / 1000.0)) WHERE host=%s",
                (min_interval_ms, min_interval_ms, host),
            )

    def pause(self, host: str, *, hours: int | None, reason: str | None) -> None:
        """Keep indefinite incident holds separate from automatic timed pauses."""
        host = self._validate_host(host)
        if hours is not None and not 0 < hours <= 8760:
            raise ValueError("hours must be between 1 and 8760")
        with self._connection.transaction():
            self._connection.execute(
                "INSERT INTO hosts (host) VALUES (%s) ON CONFLICT DO NOTHING", (host,)
            )
            self._connection.execute(
                "UPDATE hosts SET manual_hold=manual_hold OR %s, paused_until=CASE WHEN %s::int IS NULL "
                "THEN paused_until ELSE greatest(paused_until, now() + make_interval(hours => %s)) END, "
                "notes=CASE WHEN %s::text IS NULL THEN notes ELSE concat_ws(E'\\n', notes, %s::text) END "
                "WHERE host=%s",
                (hours is None, hours, hours, reason, reason, host),
            )

    def resume(self, host: str, *, reason: str | None) -> None:
        """Explicitly release incident holds without bypassing the send cooldown."""
        host = self._validate_host(host)
        with self._connection.transaction():
            updated = self._connection.execute(
                "UPDATE hosts SET manual_hold=false, paused_until=NULL, "
                "notes=CASE WHEN %s::text IS NULL THEN notes ELSE concat_ws(E'\\n', notes, %s::text) END "
                "WHERE host=%s",
                (reason, reason, host),
            )
            if updated.rowcount != 1:
                raise ValueError(f"Unknown host {host}")

    @staticmethod
    def _validate_host(host: str) -> str:
        target = urlsplit("//" + host)
        if target.hostname != host.lower() or target.port is not None or target.path:
            raise ValueError("Expected a hostname without scheme, port or path")
        if not host or any(char.isspace() for char in host):
            raise ValueError("Expected a hostname")
        return host.lower()
