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
    daily_dollar_limit: Decimal | None = None,
) -> None:
    """Snapshot the policy when enqueueing work. Replays keep the original limits."""
    if budget.finder == "finder-search-llm" and daily_dollar_limit is None:
        daily_dollar_limit = Decimal(0)
    connection.execute(
        """
        INSERT INTO finder_budgets (run_id, finder, request_limit, dollar_limit, dollars_per_request, daily_dollar_limit)
        VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (run_id, finder) DO NOTHING
        """,
        (
            budget.run_id,
            budget.finder,
            budget.request_limit,
            budget.dollar_limit,
            dollars_per_request,
            daily_dollar_limit,
        ),
    )


def reserve_finder_send(
    connection: Connection,
    run_id: UUID,
    finder: str,
    reservation_id: UUID | None = None,
    *,
    max_dollars: Decimal | None = None,
) -> None:
    """Commit the charge before sending. A retry on the wire needs a new reservation."""
    if connection.info.transaction_status != TransactionStatus.IDLE:
        raise RuntimeError(
            "Finder send reservations require an independent transaction"
        )
    if max_dollars is not None and (not max_dollars.is_finite() or max_dollars < 0):
        raise ValueError("Provider price bound must be finite and nonnegative")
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
        price, daily_limit = next(
            connection.execute(
                "SELECT COALESCE(%s, dollars_per_request), daily_dollar_limit "
                "FROM finder_budgets WHERE run_id=%s AND finder=%s",
                (max_dollars, run_id, finder),
            )
        )
        charged = connection.execute(
            """
            UPDATE finder_budgets
               SET requests_used = requests_used + 1, dollars_used = dollars_used + %s
             WHERE run_id = %s AND finder = %s AND requests_used < request_limit
               AND dollars_used + %s <= dollar_limit
            """,
            (price, run_id, finder, price),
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
        if daily_limit is not None:
            connection.execute(
                "INSERT INTO finder_daily_spend (finder, day, dollar_limit) "
                "VALUES (%s, (now() AT TIME ZONE 'UTC')::date, %s) "
                "ON CONFLICT DO NOTHING",
                (finder, daily_limit),
            )
            daily = connection.execute(
                "UPDATE finder_daily_spend SET dollars_used=dollars_used+%s "
                "WHERE finder=%s AND day=(now() AT TIME ZONE 'UTC')::date "
                "AND dollars_used+%s <= LEAST(dollar_limit, %s)",
                (price, finder, price, daily_limit),
            )
            if not daily.rowcount:
                raise FinderBudgetExceeded(f"{finder} reached its daily dollar cap")
