from contextlib import contextmanager
from datetime import UTC, date, datetime
from unittest.mock import Mock

import httpx
import pytest
import respx
from robots_cache import mock_robots_hosts

from permits.connectors.registry import build_registry
from permits.core.models import Source, Task
from permits.fetch.fetcher import open_fetcher
from permits.fetch.policy import policy_for_platform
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
    def open_fixture(task, handler, *, staging=None, robots=None):
        hosts = mock_robots_hosts()
        raw = Mock(spec=RawStore, wraps=RawStore(Mock(), "test-raw"))
        if staging is None:
            staging = Mock(spec=Staging)
            staging.file_validators.return_value = None
        with (
            respx.mock(assert_all_called=robots is None) as router,
            open_fetcher(
                task,
                build_registry()[task.source.platform].version,
                hosts,
                raw,
                staging,
            ) as fetch,
        ):
            if policy_for_platform(task.source.platform) == "crawl":
                router.get(path="/robots.txt").mock(
                    return_value=(
                        httpx.Response(404)
                        if robots is None
                        else httpx.Response(
                            200, content=robots, headers={"Content-Type": "text/plain"}
                        )
                    )
                )
            route = router.route().mock(side_effect=handler)
            yield fetch, raw, staging, route.calls

    return open_fixture


@pytest.fixture(
    params=[
        pytest.param(
            (429, "Rate limited", "rate_limit"),
            id="429",
            marks=pytest.mark.connector_check("rate_limit"),
        ),
        pytest.param(
            (503, "Service unavailable", "unavailable"),
            id="503",
            marks=pytest.mark.connector_check("unavailable"),
        ),
        pytest.param(
            (404, "Not found", "gone"),
            id="404",
            marks=pytest.mark.connector_check("gone"),
        ),
        pytest.param(
            (200, '<html><form><input type="password"></form></html>', "login"),
            id="200-login",
            marks=pytest.mark.connector_check("login"),
        ),
        pytest.param(
            (
                200,
                (
                    "<html><title>EnerGov</title><script src='app.js'></script>"
                    "<noscript>Please enable JavaScript</noscript>"
                    "<form><input type='password'></form></html>"
                ),
                "login",
            ),
            id="js-shell-login",
            marks=pytest.mark.connector_check("login"),
        ),
        pytest.param(
            (
                200,
                '<html><script src="https://www.google.com/recaptcha/api.js"></script></html>',
                "captcha",
            ),
            id="200-captcha",
            marks=pytest.mark.connector_check("captcha"),
        ),
        pytest.param(
            (200, "<html><title>Service unavailable</title></html>", "fake_success"),
            id="200-error",
            marks=pytest.mark.connector_check("fake_success"),
        ),
    ]
)
def check_vendor_probe_error(request, make_task, open_portal):
    """Run a vendor probe through the real Fetcher and shared wire classification."""
    from urllib.parse import urlsplit

    from permits.fetch.errors import (
        BlockedError,
        GoneError,
        RateLimitedError,
        TemporaryError,
    )

    status, body, outcome = request.param
    failures = {
        "rate_limit": RateLimitedError,
        "unavailable": RateLimitedError,
        "gone": GoneError,
        "login": BlockedError,
        "captcha": BlockedError,
        "fake_success": TemporaryError,
    }

    def check(platform):
        urls = {
            "accela": "https://aca-prod.accela.com/EXAMPLE/",
            "energov": "https://example-energovweb.tylerhost.net/apps/selfservice/",
            "opengov": "https://examplema.viewpointcloud.com/",
        }
        url = urls[platform]
        task = make_task(
            platform, {"url": url}, kind="probe", host=urlsplit(url).hostname
        )
        with open_portal(
            task,
            lambda _: httpx.Response(
                status,
                text=body,
                headers={"Content-Type": "text/html", "Retry-After": "60"},
            ),
        ) as (fetch, raw, staging, calls):
            try:
                result = build_registry()[platform].probe(url, fetch)
            except (BlockedError, GoneError, TemporaryError) as error:
                assert isinstance(error, failures[outcome])
                if outcome in {"rate_limit", "unavailable"}:
                    assert error.retry_after_s == 60
                if outcome == "gone":
                    assert error.status_code == 404
            else:
                assert outcome in {"login", "captcha"}
                assert not result.ok
                assert result.access == (
                    "login_required" if outcome == "login" else "captcha"
                )
            assert len(calls) == 1
            assert raw.put.call_count == staging.insert.call_count == 0

    return check
