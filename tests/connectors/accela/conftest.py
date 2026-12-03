from datetime import UTC, date, datetime

import pytest

from permits.core.models import Source, Task

NOW = datetime(2020, 2, 1, tzinfo=UTC)


@pytest.fixture
def source():
    return Source(
        source_id="mock-city",
        issuer_id="mock-city",
        platform="accela",
        config={
            "modules": {
                "Building": "http://portal.test/Cap/CapHome.aspx?module=Building"
            },
            "max_results": 10,
        },
        host="portal.test",
        status="active",
        date_from=date(2020, 1, 1),
        date_to=date(2020, 1, 10),
        reported_total=None,
        last_success_at=None,
        notes=None,
        created_at=NOW,
    )


@pytest.fixture
def task(source):
    return Task(
        task_id=1,
        source=source,
        lane="http",
        kind="window",
        params={"module": "Building", "from": "2020-01-01", "to": "2020-01-02"},
        params_hash="test",
        parent_task_id=None,
        host="portal.test",
        priority=100,
        status="running",
        attempts=1,
        max_attempts=8,
        next_attempt_at=NOW,
        lease_until=None,
        worker_id="test",
        outcome=None,
        last_error=None,
        expected_count=None,
        saved_count=None,
        created_at=NOW,
        finished_at=None,
    )
