"""Global per-host request budgets in Postgres."""

from datetime import datetime
from typing import cast

from psycopg import Connection

_RESERVE_SLOT = """
    UPDATE hosts
    SET next_slot_at = greatest(next_slot_at, paused_until, now())
                       + make_interval(secs => min_interval_ms / 1000.0)
    WHERE host = %s
    RETURNING next_slot_at - make_interval(secs => min_interval_ms / 1000.0) AS send_at
"""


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
