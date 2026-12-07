"""CKAN wire responses driven through the real Fetcher and storage boundaries."""

from contextlib import nullcontext
from dataclasses import replace
from datetime import date
from hashlib import sha256
from unittest.mock import Mock

import httpx
import pytest
import respx
from hypothesis import given, settings
from hypothesis import strategies as st

from permits.connectors import ckan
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

BASE = "https://portal.test"
RESOURCE = "https://files.test/permits.csv"
CSV = b"permit_number,issued_date\r\nP-1,2020-01-01\r\n"
CONFIG = {"base_url": BASE, "dataset_id": "building-permits"}


def resource(number=1, **overrides):
    return {
        "id": f"resource-{number}",
        "url": f"https://files.test/{number}.csv",
        "format": "CSV",
        **overrides,
    }


def package(resources):
    return {
        "success": True,
        "result": {
            "id": "package-uuid",
            "name": "building-permits",
            "title": "Building permits",
            "organization": {"title": "City of Example"},
            "resources": resources,
        },
    }


@pytest.fixture
def task(make_task):
    return make_task("ckan", CONFIG, kind="package")


@pytest.mark.connector_check("done")
def test_resource_preserves_bytes_and_provenance(task, open_portal):
    task = replace(task, kind="resource", params=resource(url=RESOURCE, size=len(CSV)))
    with open_portal(task, lambda request: httpx.Response(200, content=CSV)) as (
        fetch,
        raw,
        staging,
        calls,
    ):
        result = ckan.run(task, fetch)
    assert result.outcome is Outcome.DONE
    assert result.saved_count is result.expected_count is None
    assert calls[0].request.url == RESOURCE
    raw.put.assert_called_once()
    staging.insert.assert_called_once()
    record = staging.insert.call_args.args[0]
    assert record.bytes == len(CSV)
    assert record.sha256 == sha256(CSV).hexdigest()
    assert (record.connector, record.connector_version) == ("ckan", ckan.version)
    assert record.task_kind == "resource"
    assert record.task_params == task.params


@pytest.mark.connector_check("split")
def test_package_splits_frozen_resource_snapshot(task, open_portal):
    published = [resource(1, datastore_active=True), resource(2, size=len(CSV))]
    with open_portal(
        task, lambda request: httpx.Response(200, json=package(published))
    ) as (fetch, raw, staging, calls):
        result = ckan.run(task, fetch)
    assert result.outcome is Outcome.SPLIT
    assert result.note and len(result.next_tasks) == 2
    assert ckan.plan(task.source)[0].scope == "source"
    assert all(spec.scope == "item" for spec in result.next_tasks)
    assert result.saved_count is result.expected_count is None
    assert calls[0].request.url.params["id"] == "building-permits"
    assert [child.params for child in result.next_tasks] == [
        {**item, "format": "csv"} for item in published
    ]
    assert all(
        child.kind == "resource"
        and child.host == "files.test"
        and child.expected_count is None
        for child in result.next_tasks
    )
    assert raw.put.call_count == staging.insert.call_count == 1


@pytest.mark.connector_check("counts")
def test_package_and_resource_do_not_claim_file_totals_are_permit_totals(
    task, open_portal
):
    task = replace(task, source=replace(task.source, reported_total=999))
    payload = package([resource()])
    payload["result"]["num_resources"] = 1
    with open_portal(task, lambda request: httpx.Response(200, json=payload)) as (
        fetch,
        *_,
    ):
        result = ckan.run(task, fetch)
    assert result.expected_count is result.saved_count is None
    assert result.next_tasks[0].expected_count is None
    child = replace(task, kind="resource", params=result.next_tasks[0].params)
    with open_portal(child, lambda request: httpx.Response(200, content=CSV)) as (
        fetch,
        *_,
    ):
        saved = ckan.run(child, fetch)
    assert saved.outcome is Outcome.DONE
    assert saved.expected_count is saved.saved_count is None


@pytest.mark.connector_check("split_coverage")
def test_generated_resource_snapshots_cover_parent_exactly_once(task, open_portal):
    @settings(max_examples=25, deadline=None, derandomize=True)
    @given(st.lists(st.integers(0, 1000), min_size=1, max_size=20, unique=True))
    def check(numbers):
        published = [resource(number) for number in numbers]
        with open_portal(
            task, lambda request: httpx.Response(200, json=package(published))
        ) as (fetch, *_):
            result = ckan.run(task, fetch)
        assert result.outcome is Outcome.SPLIT
        assert [child.params["id"] for child in result.next_tasks] == [
            item["id"] for item in published
        ]
        assert len({child.params["id"] for child in result.next_tasks}) == len(
            published
        )
        for child, item in zip(result.next_tasks, published, strict=True):
            assert child.params == {**item, "format": "csv"}
            assert child.host == "files.test"

    check()


@pytest.mark.parametrize(
    "status,body,content_type,error,outcome",
    [
        pytest.param(
            429,
            b"",
            "text/plain",
            RateLimitedError,
            Outcome.RETRY,
            marks=pytest.mark.connector_check("rate_limit"),
        ),
        pytest.param(
            503,
            b"",
            "text/plain",
            RateLimitedError,
            Outcome.RETRY,
            marks=pytest.mark.connector_check("unavailable"),
        ),
        pytest.param(
            200,
            b'<form><input type="password"></form>',
            "text/html",
            BlockedError,
            Outcome.BLOCKED,
            marks=pytest.mark.connector_check("login"),
        ),
        pytest.param(
            200,
            b'<script src="https://www.google.com/recaptcha/api.js"></script>',
            "text/html",
            BlockedError,
            Outcome.BLOCKED,
            marks=pytest.mark.connector_check("captcha"),
        ),
        pytest.param(
            404,
            b"",
            "text/plain",
            GoneError,
            Outcome.GONE,
            marks=pytest.mark.connector_check("gone"),
        ),
        pytest.param(
            200,
            b"<html><h1>Service unavailable</h1></html>",
            "text/html",
            TemporaryError,
            Outcome.RETRY,
            marks=pytest.mark.connector_check("fake_success"),
        ),
    ],
)
@pytest.mark.parametrize("kind", ["package", "resource"])
def test_faults_never_save_invalid_response(
    task, open_portal, status, body, content_type, error, outcome, kind
):
    task = replace(task, kind=kind, params=resource() if kind == "resource" else {})
    with open_portal(
        task,
        lambda request: httpx.Response(
            status,
            content=body,
            headers={"content-type": content_type, "retry-after": "3"},
        ),
    ) as (fetch, raw, staging, _):
        with pytest.raises(error) as failure:
            ckan.run(task, fetch)
        result = from_fetch_error(failure.value)
    assert result.outcome is outcome and result.note
    if status in (429, 503):
        assert result.retry_after_s == 3
    raw.put.assert_not_called()
    staging.insert.assert_not_called()


@pytest.mark.connector_check("missing_fields")
@pytest.mark.parametrize(
    "bad,reason",
    [
        ([resource(1, url="https://user:secret@invalid.test")], "credentials"),
        ([resource(1, format="HTML")], "unsupported"),
        ([resource(1), resource(1, url="https://alternate.test/file")], "repeats"),
    ],
)
def test_malformed_resource_retains_usable_siblings(task, open_portal, bad, reason):
    payload = package([resource(2), *bad, resource(3)])
    with open_portal(task, lambda _: httpx.Response(200, json=payload)) as (
        fetch,
        raw,
        staging,
        calls,
    ):
        result = ckan.run(task, fetch)
        assert result.outcome is Outcome.SPLIT
        good = [child for child in result.next_tasks if child.kind == "resource"]
        assert [child.params["id"] for child in good] == ["resource-2", "resource-3"]
        failures = [
            child for child in result.next_tasks if child.kind == "invalid_resource"
        ]
        assert len(failures) == len(bad)
        for index, child in enumerate(failures, start=1):
            assert child.scope == "item"
            assert child.params["package_task_id"] == task.task_id
            assert child.params["resource_index"] == index
            assert "secret" not in repr(child.params)
            failed = ckan.run(
                replace(task, kind=child.kind, params=child.params), fetch
            )
            assert failed.outcome is Outcome.BROKEN and reason in failed.note
        assert len(calls) == 1
        raw.put.assert_called_once()
        staging.insert.assert_called_once()


@pytest.mark.connector_check("missing_fields")
@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"success": True},
        package([]),
        package([{"id": "r"}]),
        package([resource(), resource()]),
        package([resource(format="HTML")]),
        package([resource(url="file:///tmp/permits.csv")]),
        {"success": True, "result": {"id": "another", "resources": [resource()]}},
    ],
)
def test_invalid_package_is_broken_before_storage(task, open_portal, payload):
    with (
        open_portal(task, lambda request: httpx.Response(200, json=payload)) as (
            fetch,
            raw,
            staging,
            _,
        ),
        pytest.raises(ShapeError) as failure,
    ):
        ckan.run(task, fetch)
    assert from_fetch_error(failure.value).outcome is Outcome.BROKEN
    raw.put.assert_not_called()
    staging.insert.assert_not_called()


@pytest.mark.parametrize(
    "descriptor,body",
    [
        (resource(size=len(CSV) + 1), CSV),
        (resource(format="PDF"), b"not a pdf"),
        (resource(format="JSON"), b'{"error":"not records"}'),
        (resource(format="JSON"), b'[{"permit_number":"P-1"}'),
        (resource(format="JSON"), b"[null]"),
        (resource(format="JSON"), b'[{"count":NaN}]'),
        (resource(format="JSON"), b"[] trailing"),
        (resource(), b"<html>not permit data</html>"),
    ],
)
def test_invalid_or_truncated_resource_is_broken_before_storage(
    task, open_portal, descriptor, body
):
    task = replace(task, kind="resource", params=descriptor)
    with (
        open_portal(task, lambda request: httpx.Response(200, content=body)) as (
            fetch,
            raw,
            staging,
            _,
        ),
        pytest.raises(ShapeError),
    ):
        ckan.run(task, fetch)
    raw.put.assert_not_called()
    staging.insert.assert_not_called()


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "utf-16", "utf-32"])
def test_large_json_resource_does_not_load_whole_document(
    task, open_portal, monkeypatch, encoding
):
    task = replace(task, kind="resource", params=resource(format="JSON"))

    def forbid_load(*args, **kwargs):
        raise AssertionError("whole JSON document loaded into memory")

    monkeypatch.setattr(ckan.json, "load", forbid_load)
    with open_portal(
        task,
        lambda request: httpx.Response(
            200, content='[{"permit":"P1","nested":[{}]}]'.encode(encoding)
        ),
    ) as (fetch, raw, staging, _):
        assert ckan.run(task, fetch).outcome is Outcome.DONE
    raw.put.assert_called_once()
    staging.insert.assert_called_once()


def test_resource_uses_actual_host_budget_and_redirect_host(task):
    task = replace(
        task, kind="resource", params=resource(url=RESOURCE, datastore_active=True)
    )
    hosts, staging = Mock(), Mock(spec=Staging)
    hosts.send_slot.return_value = nullcontext(0.0)
    raw = Mock(spec=RawStore, wraps=RawStore(Mock(), "test-raw"))
    with (
        respx.mock() as router,
        open_fetcher(task, ckan.version, hosts, raw, staging) as fetch,
    ):
        router.get(BASE + "/api/3/action/datastore_search").respond(
            200, json={"success": True, "result": {"total": 1, "records": []}}
        )
        router.get(RESOURCE).respond(
            302, headers={"Location": "https://cdn.test/file.csv"}
        )
        router.get("https://cdn.test/file.csv").respond(200, content=CSV)
        assert ckan.run(task, fetch).outcome is Outcome.DONE
    assert [call.args[0] for call in hosts.send_slot.call_args_list] == [
        "portal.test",
        "files.test",
        "cdn.test",
    ]
    assert staging.insert.call_args.args[0].final_url == "https://cdn.test/file.csv"


def test_plan_needs_no_fabricated_dates_or_record_counts(task):
    source = replace(task.source, date_from=None, date_to=None, reported_total=999)
    planned = ckan.plan(source)
    assert len(planned) == 1
    assert (planned[0].kind, planned[0].params, planned[0].host) == (
        "package",
        {},
        "portal.test",
    )
    assert planned[0].expected_count is None


def test_probe_records_public_sample_and_reported_datastore_total(task, open_portal):
    payload = package([resource(datastore_active=True)])

    def handler(request):
        if request.url.path.endswith("package_show"):
            return httpx.Response(200, json=payload)
        assert request.url.params["resource_id"] == "resource-1"
        return httpx.Response(
            200,
            json={
                "success": True,
                "result": {
                    "fields": [{"id": "permit_number"}],
                    "records": [{"permit_number": "P-1"}],
                    "total": 30,
                },
            },
        )

    with open_portal(task, handler) as (fetch, raw, staging, _):
        result = ckan.probe(BASE + "/dataset/building-permits", fetch)
    assert result.ok and result.reported_total == 30
    assert result.issuer_hint == "City of Example"
    assert result.earliest_date is None
    assert result.config["dataset_id"] == "building-permits"
    assert raw.put.call_count == staging.insert.call_count == 2


def test_probe_link_alone_does_not_claim_record_access(task, open_portal):
    with open_portal(
        task, lambda request: httpx.Response(200, json=package([resource()]))
    ) as (fetch, *_):
        result = ckan.probe(BASE + "/dataset/building-permits", fetch)
    assert not result.ok and result.reported_total is None


def test_probe_rejects_missing_fields_before_storage(task, open_portal):
    with (
        open_portal(
            task, lambda request: httpx.Response(200, json={"success": True})
        ) as (fetch, raw, staging, _),
        pytest.raises(ShapeError),
    ):
        ckan.probe(BASE + "/dataset/building-permits", fetch)
    raw.put.assert_not_called()
    staging.insert.assert_not_called()


def test_future_source_skips_planning_and_stale_task_cannot_fetch(task, monkeypatch):
    monkeypatch.setenv("BACKFILL_AS_OF", "2019-12-31")
    task = replace(task, source=replace(task.source, date_from=date(2020, 1, 1)))
    assert ckan.plan(task.source) == []
    fetch = Mock()
    result = ckan.run(task, fetch)
    assert result.outcome is Outcome.BROKEN and "BACKFILL_AS_OF" in result.note
    fetch.get.assert_not_called()


def test_package_declared_resource_count_must_match(task, open_portal):
    payload = package([resource()])
    payload["result"]["num_resources"] = 2
    with (
        open_portal(task, lambda request: httpx.Response(200, json=payload)) as (
            fetch,
            raw,
            staging,
            _,
        ),
        pytest.raises(ShapeError),
    ):
        ckan.run(task, fetch)
    raw.put.assert_not_called()
    staging.insert.assert_not_called()


@pytest.mark.connector_check("counts")
@pytest.mark.parametrize(
    "file_format,body,reported,observed,outcome",
    [
        ("CSV", CSV, 1, 1, Outcome.DONE),
        ("CSV", CSV, 2, 1, Outcome.RETRY),
        ("CSV", b"permit_number,issued_date\r\n", 0, 0, Outcome.DONE),
        ("CSV", b"permit_number,issued_date\r\n", 1, 0, Outcome.RETRY),
        (
            "CSV",
            b'permit_number,address\r\nP-1,"123 Example Street\nSuite 2"\r\n',
            1,
            1,
            Outcome.DONE,
        ),
        (
            "JSON",
            b'[{"permit_number":"P-1"},{"permit_number":"P-2"}]',
            2,
            2,
            Outcome.DONE,
        ),
        ("JSON", b'[{"permit_number":"P-1"}]', 2, 1, Outcome.RETRY),
        ("JSON", b"[]", 0, 0, Outcome.DONE),
        ("JSON", b"[]", 1, 0, Outcome.RETRY),
    ],
)
def test_datastore_resource_checks_fresh_total_against_downloaded_rows(
    task, open_portal, file_format, body, reported, observed, outcome
):
    task = replace(
        task,
        kind="resource",
        host="files.test",
        source=replace(task.source, reported_total=999),
        params=resource(format=file_format, datastore_active=True),
    )

    def handler(request):
        if request.url.host == "portal.test":
            assert request.url.path.endswith("/datastore_search")
            assert dict(request.url.params) == {
                "resource_id": "resource-1",
                "limit": "0",
            }
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "result": {
                        "resource_id": "resource-1",
                        "total": reported,
                        "records": [],
                    },
                },
            )
        assert str(request.url) == task.params["url"]
        return httpx.Response(200, content=body)

    with open_portal(task, handler) as (fetch, raw, staging, calls):
        result = ckan.run(task, fetch)
    assert result.outcome is outcome
    assert result.saved_count == observed
    assert result.expected_count == reported
    if outcome is Outcome.RETRY:
        assert result.note
    assert [call.request.url.host for call in calls] == ["portal.test", "files.test"]
    assert raw.put.call_count == staging.insert.call_count == 2
    saved = staging.insert.call_args_list[-1].args[0]
    assert saved.sha256 == sha256(body).hexdigest()
    assert saved.bytes == len(body)


@pytest.mark.parametrize(
    "result",
    [
        {},
        {"total": True, "records": []},
        {"total": -1, "records": []},
        {"total": 1, "records": [], "total_was_estimated": True},
        {"total": 1, "records": [{"permit_number": "P-1"}]},
        {"total": 1, "records": [], "resource_id": "different-resource"},
    ],
)
def test_invalid_datastore_count_never_downloads_resource(task, open_portal, result):
    task = replace(task, kind="resource", params=resource(datastore_active=True))
    with (
        open_portal(
            task,
            lambda request: httpx.Response(
                200, json={"success": True, "result": result}
            ),
        ) as (fetch, raw, staging, calls),
        pytest.raises(ShapeError),
    ):
        ckan.run(task, fetch)
    assert len(calls) == 1
    assert calls[0].request.url.host == "portal.test"
    raw.put.assert_not_called()
    staging.insert.assert_not_called()


@pytest.mark.parametrize(
    "body",
    [
        b"permit_number,address\nP-1\n",
        b'permit_number,address\nP-1,"unterminated\n',
    ],
)
def test_malformed_counted_csv_is_not_stored(task, open_portal, body):
    task = replace(task, kind="resource", params=resource(datastore_active=True))

    def handler(request):
        if request.url.host == "portal.test":
            return httpx.Response(
                200, json={"success": True, "result": {"total": 1, "records": []}}
            )
        return httpx.Response(200, content=body)

    with (
        open_portal(task, handler) as (fetch, raw, staging, _),
        pytest.raises(ShapeError),
    ):
        ckan.run(task, fetch)
    assert raw.put.call_count == staging.insert.call_count == 1


@pytest.mark.connector_check("counts")
def test_counted_truncation_with_declared_size_preserves_evidence_and_retries(
    task, open_portal
):
    task = replace(
        task, kind="resource", params=resource(datastore_active=True, size=len(CSV) * 2)
    )

    def handler(request):
        if request.url.host == "portal.test":
            return httpx.Response(
                200, json={"success": True, "result": {"total": 2, "records": []}}
            )
        return httpx.Response(200, content=CSV)

    with open_portal(task, handler) as (fetch, raw, staging, _):
        result = ckan.run(task, fetch)
    assert result.outcome is Outcome.RETRY
    assert (result.saved_count, result.expected_count) == (1, 2)
    assert raw.put.call_count == staging.insert.call_count == 2
    assert staging.insert.call_args.args[0].sha256 == sha256(CSV).hexdigest()
