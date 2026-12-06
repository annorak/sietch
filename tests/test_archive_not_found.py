"""Validate provider-defined empty responses through real Fetcher boundaries."""

import json
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import respx
from robots_cache import mock_robots_hosts
from test_archive_finder import COLLECTION, task

from permits.core.models import Outcome, Source
from permits.discovery.finders.archive import ArchiveFinder
from permits.fetch.errors import GoneError, ShapeError
from permits.fetch.fetcher import open_fetcher
from permits.fetch.replay import ReplayFetcher
from permits.storage.raw import RawStore
from permits.storage.staging import Staging

pytestmark = pytest.mark.finder_fixture("finder-common-crawl")
pytest_plugins = ("test_archive_finder",)


@pytest.fixture
def boundary(monkeypatch, entry):
    monkeypatch.setenv("USER_AGENT", "PermitsTest/1.0 (+https://agent.example/contact)")
    monkeypatch.setenv("CRAWLER_CONTACT_URL", "https://agent.example/contact")
    monkeypatch.setenv("COMMON_CRAWL_CACHE_DAYS", "7")
    objects = {}
    s3 = Mock()

    def put(*, Key, Body, IfNoneMatch, **kwargs):
        assert IfNoneMatch == "*"
        objects[Key] = Body.read()

    s3.put_object.side_effect = put
    staging = Mock(spec=Staging)
    staging.cached_get.return_value = None
    reserve = Mock()
    source = Mock(spec=Source, platform=ArchiveFinder.platform, issuer_id=None)

    def open_scope(**params):
        job = task(entry, **params)
        job.task_id = 37
        job.source_id = ArchiveFinder.platform
        job.source = source
        job.claim_deadline = None
        return job, open_fetcher(
            job,
            "1",
            mock_robots_hosts(),
            RawStore(s3, "fixture"),
            staging,
            reserve_send=reserve,
        )

    return SimpleNamespace(
        open=open_scope, staging=staging, objects=objects, reserve=reserve
    )


@pytest.mark.parametrize("field", ["error", "message"])
def test_no_captures_404_is_validated_empty_with_original_provenance(
    finder, entry, boundary, field
):
    body = json.dumps({field: f"No Captures found for: {entry.url}"}).encode()
    job, scope = boundary.open(collection=COLLECTION)
    with respx.mock(assert_all_mocked=True) as http, scope as fetch:
        route = http.get(f"https://{finder.host}/{COLLECTION}-index").respond(
            404, content=body, headers={"Content-Type": "application/json"}
        )
        result = finder.run(job, fetch)
    assert result.outcome == Outcome.DONE, result.note
    assert not result.candidates and not result.next_tasks
    assert result.finder_report["pages"] == 0
    assert result.finder_report["status_code"] == 404
    (record,) = boundary.staging.insert.call_args.args
    assert record.status_code == 404 and record.task_id == job.task_id
    assert record.sha256 == sha256(body).hexdigest()
    assert boundary.objects == {record.s3_key: body}
    assert result.finder_report["fetch_id"] == str(record.fetch_id)
    assert boundary.staging.insert.call_args.kwargs == {}
    assert route.call_count == boundary.reserve.call_count == 1


@pytest.mark.parametrize(
    ("document", "content_type"),
    [
        (
            {"error": "No Captures found for: https://unrelated.invalid/permits"},
            "application/json",
        ),
        ({"message": "Not Found"}, "application/json"),
        ({"error": "Unknown collection"}, "application/json"),
        ({}, "application/json"),
        (b"<html><title>Not found</title></html>", "text/html"),
        (b"", "application/json"),
        (b'{"error":', "application/json"),
    ],
)
def test_other_404_responses_remain_incomplete_without_storage(
    finder, boundary, document, content_type
):
    body = document if isinstance(document, bytes) else json.dumps(document).encode()
    job, scope = boundary.open(collection=COLLECTION)
    with respx.mock(assert_all_mocked=True) as http, scope as fetch:
        http.get(f"https://{finder.host}/{COLLECTION}-index").respond(
            404, content=body, headers={"Content-Type": content_type}
        )
        result = finder.run(job, fetch)
    assert result.outcome == Outcome.BROKEN
    assert not boundary.objects
    boundary.staging.insert.assert_not_called()


def test_counted_page_with_no_captures_404_is_still_incomplete(finder, entry, boundary):
    job, scope = boundary.open(collection=COLLECTION, pages=1, page=0)
    with respx.mock(assert_all_mocked=True) as http, scope as fetch:
        http.get(f"https://{finder.host}/{COLLECTION}-index").respond(
            404, json={"error": f"No Captures found for: {entry.url}"}
        )
        result = finder.run(job, fetch)
    assert result.outcome == Outcome.BROKEN
    assert "page count" in result.note
    (record,) = boundary.staging.insert.call_args.args
    assert record.status_code == 404
    assert result.finder_report["fetch_id"] == str(record.fetch_id)
    assert boundary.staging.insert.call_args.kwargs == {}


def test_ordinary_get_keeps_404_failure_semantics(entry, boundary):
    _, scope = boundary.open(collection=COLLECTION)
    validate = Mock()
    with respx.mock(assert_all_mocked=True) as http, scope as fetch:
        url = f"https://{ArchiveFinder.host}/{COLLECTION}-index"
        http.get(url).respond(
            404, json={"error": f"No Captures found for: {entry.url}"}
        )
        with pytest.raises(GoneError):
            fetch.get(url, validate=validate)
    validate.assert_not_called()
    assert not boundary.objects
    boundary.staging.insert.assert_not_called()


def test_validated_empty_replay_rechecks_body_and_preserves_status(
    finder, entry, boundary
):
    body = json.dumps({"error": f"No Captures found for: {entry.url}"}).encode()
    job, scope = boundary.open(collection=COLLECTION)
    with respx.mock(assert_all_mocked=True) as http, scope as fetch:
        http.get(f"https://{finder.host}/{COLLECTION}-index").respond(
            404, content=body, headers={"Content-Type": "application/json"}
        )
        assert finder.run(job, fetch).outcome == Outcome.DONE
    (record,) = boundary.staging.insert.call_args.args
    replay = ReplayFetcher([record], lambda digest: body)
    try:
        result = finder.run(job, replay)
        assert result.outcome == Outcome.DONE
        assert result.finder_report["fetch_id"] == str(record.fetch_id)
    finally:
        replay.close()
    ordinary = ReplayFetcher([record], lambda digest: body)
    try:
        with pytest.raises(ShapeError, match="successful full fetch"):
            ordinary.get(record.url, params=record.request_params)
    finally:
        ordinary.close()
    invalid = ReplayFetcher([record], lambda digest: b'{"message":"Not Found"}')
    try:
        result = finder.run(job, invalid)
        assert result.outcome == Outcome.BROKEN
    finally:
        invalid.close()


@pytest.mark.parametrize("case", ["collection_list", "success_error_document"])
def test_error_document_does_not_make_other_responses_empty(
    finder, entry, boundary, case
):
    job, scope = boundary.open(
        **({} if case == "collection_list" else {"collection": COLLECTION})
    )
    url = (
        finder.endpoint
        if case == "collection_list"
        else f"https://{finder.host}/{COLLECTION}-index"
    )
    with respx.mock(assert_all_mocked=True) as http, scope as fetch:
        http.get(url).respond(
            404 if case == "collection_list" else 200,
            json={"error": f"No Captures found for: {entry.url}"},
        )
        result = finder.run(job, fetch)
    assert result.outcome == Outcome.BROKEN
    assert not boundary.objects
    boundary.staging.insert.assert_not_called()


@pytest.mark.parametrize("case", ["case_folded", "wildcard"])
def test_no_captures_requires_exact_request_without_guessed_normalization(
    finder, entry, boundary, case
):
    echoed = entry.url.lower() if case == "case_folded" else entry.url + "*"
    job, scope = boundary.open(collection=COLLECTION)
    with respx.mock(assert_all_mocked=True) as http, scope as fetch:
        http.get(f"https://{finder.host}/{COLLECTION}-index").respond(
            404, json={"error": f"No Captures found for: {echoed}"}
        )
        result = finder.run(job, fetch)
    assert result.outcome == Outcome.BROKEN
    assert not boundary.objects


@pytest.mark.parametrize("destination", ["missing-index", "other-query"])
def test_redirected_404_cannot_claim_an_unrelated_endpoint_or_query_is_empty(
    finder, entry, boundary, destination
):
    from urllib.parse import urlencode

    endpoint = f"https://{finder.host}/{COLLECTION}-index"
    target = (
        f"https://{finder.host}/missing-index"
        if destination == "missing-index"
        else endpoint + "?" + urlencode({"url": "https://other.invalid/permits"})
    )
    job, scope = boundary.open(collection=COLLECTION)
    with respx.mock(assert_all_mocked=True) as http, scope as fetch:
        http.get(
            endpoint,
            params={
                "url": entry.url,
                "matchType": "prefix",
                "output": "json",
                "pageSize": 1,
                "showNumPages": "true",
            },
        ).respond(302, headers={"Location": target})
        http.get(target).respond(
            404, json={"error": f"No Captures found for: {entry.url}"}
        )
        result = finder.run(job, fetch)
    assert result.outcome == Outcome.BROKEN
    assert not boundary.objects


def test_not_found_opt_in_does_not_accept_post_responses(boundary):
    from permits.fetch.validators import ValidateNotFound

    _, scope = boundary.open(collection=COLLECTION)
    check = Mock()
    url = f"https://{ArchiveFinder.host}/{COLLECTION}-index"
    with respx.mock(assert_all_mocked=True) as http, scope as fetch:
        http.post(url).respond(404, json={"error": "No Captures found for: fixture"})
        with pytest.raises(GoneError):
            fetch.post(url, data={}, validate=ValidateNotFound(check))
    check.assert_not_called()
    assert not boundary.objects


def test_successful_opted_get_can_still_be_cached(finder, boundary):
    job, scope = boundary.open(collection=COLLECTION)
    with respx.mock(assert_all_mocked=True) as http, scope as fetch:
        http.get(f"https://{finder.host}/{COLLECTION}-index").respond(
            200, json={"pages": 1, "blocks": 1, "pageSize": 1}
        )
        result = finder.run(job, fetch)
    assert result.outcome == Outcome.DONE and result.next_tasks
    assert boundary.staging.insert.call_args.kwargs["cache_key"]


def test_partial_404_is_rejected_before_archiving(finder, entry, boundary):
    job, scope = boundary.open(collection=COLLECTION)
    with respx.mock(assert_all_mocked=True) as http, scope as fetch:
        http.get(f"https://{finder.host}/{COLLECTION}-index").respond(
            404,
            json={"error": f"No Captures found for: {entry.url}"},
            headers={"Content-Range": "bytes 0-1/100"},
        )
        result = finder.run(job, fetch)
    assert result.outcome == Outcome.RETRY
    assert not boundary.objects
