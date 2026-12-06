"""Durable accounting for fixed-price finder requests."""

from decimal import Decimal
from uuid import UUID, uuid4

from psycopg import Connection
from psycopg.pq import TransactionStatus

from permits.core.discovery import DiscoveryBudget, FinderBudgetExceeded


def set_finder_budget(
    connection: Connection,
    budget: DiscoveryBudget,
    *,
    dollars_per_request: Decimal = Decimal(0),
) -> None:
    """Snapshot the policy when enqueueing work. Replays keep the original limits."""
    connection.execute(
        """
        INSERT INTO finder_budgets (run_id, finder, request_limit, dollar_limit, dollars_per_request)
        VALUES (%s, %s, %s, %s, %s) ON CONFLICT (run_id, finder) DO NOTHING
        """,
        (
            budget.run_id,
            budget.finder,
            budget.request_limit,
            budget.dollar_limit,
            dollars_per_request,
        ),
    )


def reserve_finder_send(
    connection: Connection,
    run_id: UUID,
    finder: str,
    reservation_id: UUID | None = None,
) -> None:
    """Commit the charge before sending. A retry on the wire needs a new reservation."""
    if connection.info.transaction_status != TransactionStatus.IDLE:
        raise RuntimeError(
            "Finder send reservations require an independent transaction"
        )
    with connection.transaction():
        connection.execute("SET LOCAL lock_timeout = '10s'")
        inserted = connection.execute(
            """
            INSERT INTO finder_send_reservations (run_id, finder, reservation_id)
            VALUES (%s, %s, %s) ON CONFLICT DO NOTHING RETURNING reservation_id
            """,
            (run_id, finder, reservation_id or uuid4()),
        ).fetchone()
        if inserted is None:
            return
        charged = connection.execute(
            """
            UPDATE finder_budgets
               SET requests_used = requests_used + 1, dollars_used = dollars_used + dollars_per_request
             WHERE run_id = %s AND finder = %s AND requests_used < request_limit
               AND dollars_used + dollars_per_request <= dollar_limit
            """,
            (run_id, finder),
        )
        if charged.rowcount == 0:
            requests, dollars = next(
                connection.execute(
                    """
                    SELECT request_limit - requests_used, dollar_limit - dollars_used
                      FROM finder_budgets WHERE run_id = %s AND finder = %s
                    """,
                    (run_id, finder),
                )
            )
            cap = "request" if requests == 0 else "dollar"
            raise FinderBudgetExceeded(
                f"{finder} reached its {cap} cap for run {run_id}. "
                f"{requests} requests and USD {dollars} remaining"
            )
