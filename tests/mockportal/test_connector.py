import io
from contextlib import contextmanager
from dataclasses import replace
from datetime import date, timedelta
from unittest.mock import Mock

import httpx
import pytest
import respx
from hypothesis import example, given, settings
from hypothesis import strategies as st
from robots_cache import mock_robots_hosts

from permits.connectors.mock import MockConnector
from permits.connectors.registry import build_registry
from permits.core.models import Outcome
from permits.fetch.errors import (
    BlockedError,
    GoneError,
    RateLimitedError,
    ShapeError,
    TemporaryError,
)
from permits.fetch.fetcher import open_fetcher
from permits.storage.raw import RawStore
from permits.storage.staging import Staging
from permits.worker.outcomes import from_fetch_error

from .app import create_app

URL = "http://portal.test"


@contextmanager
def open_portal(task, app):
    hosts = mock_robots_hosts()
    raw = Mock(spec=RawStore, wraps=RawStore(Mock(), "test-raw"))
    staging = Mock(spec=Staging)

    async def forward(request):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as client:
            return await client.send(request)

    with (
        respx.mock() as router,
        open_fetcher(
            task, build_registry()[task.source.platform].version, hosts, raw, staging
        ) as fetch,
    ):
        router.get(URL + "/robots.txt").respond(404)
        route = router.route(host="portal.test").mock(side_effect=forward)
        yield fetch, raw, staging, route.calls


@pytest.fixture
def portal_fetch(task):
    with open_portal(task, create_app()) as clients:
        yield clients


def test_probe_identifies_portal_and_saves_validated_evidence(portal_fetch):
    fetch, raw, staging, _ = portal_fetch
    result = MockConnector().probe(URL, fetch)
    assert result.ok and result.access == "public"
    assert result.config == {"base_url": URL, "max_results": 10}
    assert result.earliest_date == "2020-01-01"
    assert result.reported_total == 30
    assert result.issuer_hint == "Mock City"
    raw.put.assert_called_once()
    staging.insert.assert_called_once()


@pytest.mark.parametrize(
    ("body", "content_type", "access"),
    [
        ('<form><input type="password"></form>', "text/html", "login_required"),
        (
            '<script src="https://www.google.com/recaptcha/api.js"></script>',
            "text/html",
            "captcha",
        ),
        ('{"platform":"other"}', "application/json", "public"),
    ],
)
def test_probe_reports_blocked_or_unrecognized_portal(task, body, content_type, access):
    hosts, raw, staging = mock_robots_hosts(), Mock(), Mock()
    with (
        respx.mock() as router,
        open_fetcher(task, MockConnector.version, hosts, raw, staging) as fetch,
    ):
        router.get(URL + "/robots.txt").respond(404)
        router.get(URL + "/search").respond(
            200, text=body, headers={"Content-Type": content_type}
        )
        result = MockConnector().probe(URL, fetch)
    assert not result.ok
    assert result.access == access
    assert result.notes
    raw.put.assert_not_called()
    staging.insert.assert_not_called()


@pytest.mark.parametrize("operation", ["probe", "run"])
@pytest.mark.parametrize(
    ("total", "cap", "record_count"),
    [(0, 10, 1), (1, 10, 2), (3, 1, 2), (1, 10, 0)],
    ids=["zero-total", "exceeds-total", "exceeds-cap", "empty-first-page"],
)
def test_search_rejects_count_contradictions_before_storage(
    task, operation, total, cap, record_count
):
    task = replace(
        task, source=replace(task.source, config={"base_url": URL, "max_results": cap})
    )
    hosts = mock_robots_hosts()
    raw = Mock(spec=RawStore, wraps=RawStore(Mock(), "test-raw"))
    staging = Mock(spec=Staging)
    with (
        respx.mock(assert_all_called=False) as router,
        open_fetcher(task, MockConnector.version, hosts, raw, staging) as fetch,
    ):
        router.get(URL + "/robots.txt").respond(404)
        router.get(URL + "/search").respond(
            200,
            json={
                "platform": "mock",
                "total": total,
                "max_results": cap,
                "records": [
                    {
                        "permit_id": f"MOCK-{number}",
                        "issued_date": "2020-01-01",
                        "permit_type": "building",
                    }
                    for number in range(record_count)
                ],
            },
        )
        export = router.get(URL + "/export").respond(
            200,
            text="permit_id,issued_date,permit_type\r\n"
            + "".join(
                f"MOCK-{number},2020-01-01,building\r\n" for number in range(total)
            ),
            headers={"Content-Type": "text/csv"},
        )
        if operation == "probe":
            result = MockConnector().probe(URL, fetch)
            assert not result.ok
            assert "records" in result.notes
        else:
            with pytest.raises(ShapeError, match="records") as failure:
                MockConnector().run(task, fetch)
            assert from_fetch_error(failure.value).outcome is Outcome.BROKEN
    raw.put.assert_not_called()
    staging.insert.assert_not_called()
    assert export.call_count == 0


def test_stale_task_cannot_fetch_past_current_cutoff(task, monkeypatch):
    monkeypatch.setenv("BACKFILL_AS_OF", "2020-01-01")
    fetch = Mock()
    result = MockConnector().run(task, fetch)
    assert result.outcome is Outcome.BROKEN
    assert "BACKFILL_AS_OF" in result.note
    fetch.get.assert_not_called()


@pytest.mark.parametrize(
    "config",
    [
        {},
        {"base_url": "file:///tmp/portal"},
        {"base_url": "http://user@portal.test"},
        {"base_url": URL, "max_results": 0},
        {"base_url": URL, "max_results": True},
        {"base_url": URL, "fault": ["login"]},
    ],
)
def test_invalid_source_configuration_is_broken_without_network(task, config):
    fetch = Mock()
    with pytest.raises(ShapeError) as failure:
        MockConnector().run(
            replace(task, source=replace(task.source, config=config)), fetch
        )
    assert from_fetch_error(failure.value).outcome is Outcome.BROKEN
    fetch.get.assert_not_called()


@pytest.mark.parametrize(
    ("configured_end", "cutoff", "expected_end"),
    [
        (date(2020, 1, 10), "2020-01-05", "2020-01-05"),
        (date(2020, 1, 3), "2020-01-05", "2020-01-03"),
        (None, "2020-01-06", "2020-01-06"),
    ],
)
def test_plan_uses_source_dates_and_configured_cutoff(
    source, monkeypatch, configured_end, cutoff, expected_end
):
    monkeypatch.setenv("BACKFILL_AS_OF", cutoff)
    specs = MockConnector().plan(replace(source, date_to=configured_end))
    assert len(specs) == 1
    assert specs[0].params == {"from": "2020-01-01", "to": expected_end}
    assert specs[0].host == "portal.test"


def test_plan_requires_earliest_date_and_skips_sources_after_cutoff(
    source, monkeypatch
):
    connector = MockConnector()
    monkeypatch.setenv("BACKFILL_AS_OF", "2019-12-31")
    assert connector.plan(source) == []
    with pytest.raises(ValueError, match="date_from"):
        connector.plan(replace(source, date_from=None))


@pytest.mark.connector_check("done")
def test_export_saves_csv_and_exact_record_count(task, portal_fetch):
    fetch, raw, staging, _ = portal_fetch
    result = build_registry()[task.source.platform].run(task, fetch)
    assert result.outcome is Outcome.DONE
    assert result.saved_count == result.expected_count == 6
    assert raw.put.call_count == staging.insert.call_count == 2
    records = [call.args[0] for call in staging.insert.call_args_list]
    assert [record.content_type.split(";")[0] for record in records] == [
        "application/json",
        "text/csv",
    ]


@pytest.mark.connector_check("split")
def test_over_cap_window_splits_before_export(task, portal_fetch):
    fetch, raw, staging, _ = portal_fetch
    result = build_registry()[task.source.platform].run(
        replace(task, params={"from": "2020-01-01", "to": "2020-01-10"}), fetch
    )
    assert result.outcome is Outcome.SPLIT
    assert [child.params for child in result.next_tasks] == [
        {"from": "2020-01-01", "to": "2020-01-05"},
        {"from": "2020-01-06", "to": "2020-01-10"},
    ]
    assert result.expected_count == 30
    assert raw.put.call_count == staging.insert.call_count == 1


def test_empty_window_is_done_only_after_valid_csv(task, portal_fetch):
    fetch, _, _, _ = portal_fetch
    result = MockConnector().run(
        replace(task, params={"from": "2019-01-01", "to": "2019-01-01"}), fetch
    )
    assert result.outcome is Outcome.DONE
    assert result.saved_count == result.expected_count == 0


@pytest.mark.connector_check("counts")
def test_truncated_export_is_retry_with_observed_and_expected_counts(
    task, portal_fetch
):
    fetch, _, _, _ = portal_fetch
    source = replace(task.source, config={**task.source.config, "fault": "truncated"})
    result = build_registry()[source.platform].run(replace(task, source=source), fetch)
    assert result.outcome is Outcome.RETRY
    assert result.saved_count == 5
    assert result.expected_count == 6
    assert result.note


def fault_case(fault, status, error, outcome):
    return pytest.param(
        fault,
        status,
        error,
        outcome,
        id=fault,
        marks=pytest.mark.connector_check(fault),
    )


@pytest.mark.parametrize(
    ("fault", "status", "error", "outcome"),
    [
        fault_case("rate_limit", 429, RateLimitedError, Outcome.RETRY),
        fault_case("unavailable", 503, RateLimitedError, Outcome.RETRY),
        fault_case("flaky", 500, TemporaryError, Outcome.RETRY),
        fault_case("login", 200, BlockedError, Outcome.BLOCKED),
        fault_case("captcha", 200, BlockedError, Outcome.BLOCKED),
        fault_case("fake_success", 200, TemporaryError, Outcome.RETRY),
        fault_case("gone", 404, GoneError, Outcome.GONE),
        fault_case("missing_fields", 200, ShapeError, Outcome.BROKEN),
    ],
)
def test_faults_never_save_invalid_bytes_or_report_done(
    task, portal_fetch, fault, status, error, outcome
):
    fetch, raw, staging, calls = portal_fetch
    source = replace(task.source, config={**task.source.config, "fault": fault})
    with pytest.raises(error) as failure:
        build_registry()[source.platform].run(replace(task, source=source), fetch)
    assert calls.last.request.url.params["fault"] == fault
    assert calls.last.response.status_code == status
    result = from_fetch_error(failure.value)
    assert result.outcome is outcome
    assert result.note
    if fault in {"rate_limit", "unavailable"}:
        assert result.retry_after_s == 1
    raw.put.assert_not_called()
    staging.insert.assert_not_called()


@pytest.mark.parametrize(
    "body",
    [
        b"permit_id,issued_date,permit_type\r\nA,2020-01-01\r\n",
        b"permit_id,issued_date,permit_type\r\nA,invalid,building\r\n",
        b"permit_id,issued_date,permit_type\r\nA,2020-02-01,building\r\n",
        b"permit_id,issued_date,permit_type\r\nA,2020-01-01,building,extra\r\n",
        b"permit_id,issued_date,permit_type\r\nA,2020-01-01,building\r\nA,2020-01-01,building\r\n",
    ],
)
def test_invalid_csv_fails_before_storage(task, body):
    class Fetch:
        def get(self, url, *, validate, **kwargs):
            if url.endswith("/search"):
                content = (
                    b'{"platform":"mock","total":1,"max_results":10,"records":['
                    b'{"permit_id":"A","issued_date":"2020-01-01","permit_type":"building"}]}'
                )
            else:
                content = body
            validate(io.BytesIO(content))
            return Mock(body=io.BytesIO(content))

    with pytest.raises(ShapeError, match="Mock export"):
        MockConnector().run(task, Fetch())


def test_registry_has_default_mock_and_rejects_duplicate_platforms():
    assert isinstance(build_registry()["mock"], MockConnector)
    assert build_registry([]) == {}
    with pytest.raises(ValueError, match="Duplicate"):
        build_registry([MockConnector(), MockConnector()])


@pytest.mark.connector_check("split_coverage")
def test_split_children_cover_generated_parent(task, monkeypatch):
    source = replace(task.source, config={**task.source.config, "max_results": 1})
    monkeypatch.setenv("BACKFILL_AS_OF", source.date_to.isoformat())
    connector = build_registry()[source.platform]

    @settings(max_examples=50, deadline=None, derandomize=True)
    @example(offset=0, span=1)
    @given(offset=st.integers(0, 3660), span=st.integers(1, 3660))
    def check_partition(offset, span):
        end = source.date_to - timedelta(days=offset)
        start = end - timedelta(days=span)
        records = [
            {
                "issued_date": day.isoformat(),
                "permit_id": str(i),
                "permit_type": "building",
            }
            for i, day in enumerate((start, end))
        ]
        params = {
            "from": start.isoformat(),
            "to": end.isoformat(),
            "permit_type": "building",
        }
        parent = replace(task, source=source, params=params)
        app = create_app(records=records, max_results=1)
        with open_portal(parent, app) as (fetch, *_):
            result = connector.run(parent, fetch)

        assert result.outcome is Outcome.SPLIT
        assert len(result.next_tasks) >= 2
        cursor = start
        for child in sorted(result.next_tasks, key=lambda item: item.params["from"]):
            first = date.fromisoformat(child.params["from"])
            last = date.fromisoformat(child.params["to"])
            assert child.params == {
                **params,
                "from": first.isoformat(),
                "to": last.isoformat(),
            }
            assert (child.kind, child.host) == (parent.kind, parent.host)
            assert first == cursor and first <= last <= end
            cursor = last + timedelta(days=1)
        assert cursor == end + timedelta(days=1)

    check_partition()
