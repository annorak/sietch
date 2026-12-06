from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from functools import partial
from threading import Barrier
from unittest.mock import Mock
from uuid import uuid4

import httpx
import psycopg
import respx
from robots_cache import mock_robots_hosts

from permits.core.discovery import DiscoveryBudget, FinderBudgetExceeded
from permits.core.models import Outcome, Source, Task
from permits.db.finder_spend import reserve_finder_send, set_finder_budget
from permits.discovery.finders.catalogs import SocrataCatalog
from permits.fetch.fetcher import open_fetcher
from permits.storage.raw import RawStore
from permits.storage.staging import Staging

pytest_plugins = ("test_migrations",)


def test_concurrent_workers_cannot_overspend_or_recharge_a_reservation(
    db, database_url
):
    finder = SocrataCatalog.platform
    run_id = uuid4()
    set_finder_budget(
        db,
        DiscoveryBudget(run_id, finder, 10, Decimal("0.010")),
        dollars_per_request=Decimal("0.010"),
    )
    set_finder_budget(db, DiscoveryBudget(run_id, finder, 20, Decimal(50)))
    db.commit()
    barrier = Barrier(2, timeout=10)

    def compete(reservation):
        with psycopg.connect(database_url, autocommit=True) as connection:
            barrier.wait()
            try:
                reserve_finder_send(connection, run_id, finder, reservation)
            except FinderBudgetExceeded as error:
                return str(error)
            return "sent"

    reservations = [uuid4(), uuid4()]
    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(compete, reservations))
    assert results.count("sent") == 1
    assert sum("dollar cap" in result for result in results) == 1
    reserve_finder_send(db, run_id, finder, reservations[results.index("sent")])
    assert db.execute(
        "SELECT requests_used, dollars_used FROM finder_budgets"
    ).fetchall() == [(1, Decimal("0.010"))]
    assert db.execute("SELECT count(*) FROM finder_send_reservations").fetchone() == (
        1,
    )


def test_redirect_and_transport_retry_each_need_a_reservation(db):
    finder = SocrataCatalog()
    run_id = uuid4()
    set_finder_budget(db, DiscoveryBudget(run_id, finder.platform, 2, Decimal(0)))
    db.commit()
    source = Mock(
        spec=Source, source_id=finder.platform, issuer_id=None, platform=finder.platform
    )
    task = Mock(
        spec=Task,
        task_id=1,
        lane="discovery",
        source=source,
        source_id=finder.platform,
        host=finder.host,
        kind="catalog_search",
        params={},
        claim_deadline=None,
    )
    with (
        respx.mock() as router,
        open_fetcher(
            task,
            finder.version,
            mock_robots_hosts(),
            Mock(spec=RawStore),
            Mock(spec=Staging),
            reserve_send=partial(reserve_finder_send, db, run_id, finder.platform),
        ) as fetch,
    ):
        start = router.get(finder.endpoint).respond(302, headers={"Location": "/retry"})
        retry = router.get(host=finder.host, path="/retry").mock(
            side_effect=httpx.ConnectError("temporary")
        )
        result = finder.run(task, fetch)
    assert result.outcome is Outcome.CAPPED
    assert "request cap" in result.note
    assert result.next_tasks == []
    assert start.call_count == retry.call_count == 1
    assert db.execute(
        "SELECT requests_used, dollars_used FROM finder_budgets"
    ).fetchone() == (2, 0)
