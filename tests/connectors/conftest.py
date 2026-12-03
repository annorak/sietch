from contextlib import contextmanager, nullcontext
from datetime import UTC, date, datetime
from unittest.mock import Mock

import pytest
import respx

from permits.connectors.registry import build_registry
from permits.core.models import Source, Task
from permits.fetch.fetcher import open_fetcher
from permits.storage.raw import RawStore
from permits.storage.staging import Staging


@pytest.fixture
def make_task():
    def make(
        platform,
        config,
        *,
        kind,
        params=None,
        host="portal.test",
        date_from=date(2020, 1, 1),
        date_to=date(2020, 1, 31),
    ):
        now = datetime.now(UTC)
        source = Source(
            source_id="test-source",
            issuer_id="test-city",
            platform=platform,
            config=config,
            host=host,
            status="active",
            date_from=date_from,
            date_to=date_to,
            reported_total=None,
            last_success_at=None,
            notes=None,
            created_at=now,
        )
        return Task(
            task_id=1,
            source=source,
            lane="http",
            kind=kind,
            params=params or {},
            params_hash="fixture",
            parent_task_id=None,
            host=host,
            priority=100,
            status="running",
            attempts=1,
            max_attempts=8,
            next_attempt_at=now,
            lease_until=None,
            worker_id="fixture",
            outcome=None,
            last_error=None,
            expected_count=None,
            saved_count=None,
            created_at=now,
            finished_at=None,
        )

    return make


@pytest.fixture
def open_portal():
    @contextmanager
    def open_fixture(task, handler, *, staging=None):
        hosts = Mock()
        hosts.send_slot.return_value = nullcontext(0.0)
        raw = Mock(spec=RawStore, wraps=RawStore(Mock(), "test-raw"))
        if staging is None:
            staging = Mock(spec=Staging)
            staging.file_validators.return_value = None
        with (
            respx.mock() as router,
            open_fetcher(
                task,
                build_registry()[task.source.platform].version,
                hosts,
                raw,
                staging,
            ) as fetch,
        ):
            route = router.route().mock(side_effect=handler)
            yield fetch, raw, staging, route.calls

    return open_fixture
