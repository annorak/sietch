from dataclasses import replace
from datetime import date
from hashlib import sha256
from io import BytesIO
from unittest.mock import Mock
from zipfile import ZipFile

import httpx
import pytest
from hypothesis import given
from hypothesis import strategies as st

from permits.connectors import bulk_file
from permits.connectors.registry import build_registry
from permits.core.models import Outcome
from permits.discovery.fingerprints import load_fingerprints, match_platform
from permits.fetch.errors import (
    BlockedError,
    GoneError,
    RateLimitedError,
    ShapeError,
    TemporaryError,
)
from permits.storage.staging import FileValidators
from permits.worker.outcomes import from_fetch_error

URL = "https://files.example.test/permits.csv"
MODIFIED = "Fri, 03 Jan 2020 12:00:00 GMT"


@pytest.fixture
def task(make_task):
    source = make_task("bulk_file", {"url": URL}, kind="file")
    (spec,) = bulk_file.plan(source.source)
    return replace(source, params=spec.params, host=spec.host)


def archive():
    output = BytesIO()
    with ZipFile(output, "w") as zipped:
        zipped.writestr("permits.csv", b"id,year\nP1,2020\n")
    return output.getvalue()


@pytest.mark.connector_check("done")
@pytest.mark.connector_check("counts")
@pytest.mark.parametrize(
    ("suffix", "payload"),
    [
        ("csv", b"id,address\r\nA,\xff\r\n"),
        ("xls", bytes.fromhex("d0cf11e0a1b11ae1") + bytes(504)),
        ("xlsx", archive()),
        ("zip", archive()),
    ],
)
def test_probe_plan_and_save_unchanged_bytes(task, open_portal, suffix, payload):
    connector = build_registry()["bulk_file"]
    url = URL.replace(".csv", f".{suffix}")
    assert match_platform(url, None, load_fingerprints()) == connector.platform
    with open_portal(task, lambda request: httpx.Response(200, content=payload)) as (
        fetch,
        _,
        staging,
        _,
    ):
        probe = connector.probe(url, fetch)
        assert probe.ok and probe.access == "public"
        assert probe.reported_total is None
        (spec,) = connector.plan(replace(task.source, config=probe.config))
        result = connector.run(replace(task, params=spec.params, host=spec.host), fetch)
    assert result.outcome is Outcome.DONE
    assert result.saved_count is result.expected_count is None
    record = staging.insert.call_args.args[0]
    assert record.bytes == len(payload)
    assert record.sha256 == sha256(payload).hexdigest()
    assert record.s3_key.endswith(record.sha256)


def test_large_download_is_spooled_and_hashed_in_chunks(task, open_portal):
    chunk = b"permit,year\n" * 8192
    parts = 20

    async def chunks():
        for _ in range(parts):
            yield chunk

    with open_portal(task, lambda req: httpx.Response(200, content=chunks())) as (
        fetch,
        raw,
        staging,
        _,
    ):
        original = raw.put._mock_wraps

        def check_spool(body, **kwargs):
            assert body._rolled
            return original(body, **kwargs)

        raw.put.side_effect = check_spool
        assert bulk_file.run(task, fetch).outcome is Outcome.DONE
    record = staging.insert.call_args.args[0]
    assert record.bytes == len(chunk) * parts
    assert record.sha256 == sha256(chunk * parts).hexdigest()


@pytest.mark.connector_check("done")
@pytest.mark.connector_check("counts")
@pytest.mark.parametrize("path", ["/decision.pdf", "/download"])
def test_declared_pdf_saves_whole_document(task, open_portal, path):
    url = "https://files.example.test" + path
    source = replace(task.source, config={"url": url, "format": "pdf"})
    (spec,) = bulk_file.plan(source)
    payload = b"%PDF-1.7\nSigned certification\n%%EOF"
    with open_portal(task, lambda request: httpx.Response(200, content=payload)) as (
        fetch,
        _,
        staging,
        _,
    ):
        result = bulk_file.run(
            replace(task, source=source, params=spec.params, host=spec.host), fetch
        )
    assert result.outcome is Outcome.DONE
    assert result.saved_count is result.expected_count is None
    record = staging.insert.call_args.args[0]
    assert record.bytes == len(payload)
    assert record.sha256 == sha256(payload).hexdigest()


@pytest.mark.parametrize(
    ("payload", "error"),
    [
        (b"<html><title>Download unavailable</title></html>", ShapeError),
        (b'<form><input type="password"></form>', BlockedError),
        (
            b'<script src="https://www.google.com/recaptcha/api.js"></script>',
            BlockedError,
        ),
    ],
    ids=["html", "login", "captcha"],
)
def test_declared_pdf_rejects_html_and_access_barriers(
    task, open_portal, payload, error
):
    url = URL.replace(".csv", ".pdf")
    task = replace(task, params={"url": url, "format": "pdf"})
    with open_portal(
        task,
        lambda request: httpx.Response(
            200, content=payload, headers={"Content-Type": "application/pdf"}
        ),
    ) as (fetch, raw, staging, _):
        with pytest.raises(error):
            bulk_file.run(task, fetch)
        raw.put.assert_not_called()
        staging.insert.assert_not_called()


@pytest.mark.parametrize(
    ("etag", "modified"), [('"saved"', MODIFIED), (None, MODIFIED), ('"saved"', None)]
)
def test_revalidation_uses_only_the_saved_final_url(task, open_portal, etag, modified):
    target = "https://cdn.example.test/file.csv"

    def handler(request):
        if str(request.url) == URL:
            assert (
                "if-none-match" not in request.headers
                and "if-modified-since" not in request.headers
            )
            return httpx.Response(302, headers={"Location": target})
        assert str(request.url) == target
        assert request.headers.get("If-None-Match") == etag
        assert request.headers.get("If-Modified-Since") == modified
        return httpx.Response(304)

    with open_portal(task, handler) as (fetch, raw, staging, _):
        staging.file_validators.return_value = FileValidators(target, etag, modified)
        assert bulk_file.run(task, fetch).outcome is Outcome.DONE
        staging.file_validators.assert_called_once_with(
            task.source_id, URL, "csv", bulk_file.version
        )
        raw.put.assert_not_called()
        staging.insert.assert_not_called()


def case(name, status, body, headers, error, outcome):
    return pytest.param(
        status,
        body,
        headers,
        error,
        outcome,
        id=name,
        marks=pytest.mark.connector_check(name),
    )


def test_bad_validators_cannot_turn_a_changed_file_into_a_304(task, open_portal):
    def handler(request):
        assert "If-None-Match" not in request.headers
        assert "If-Modified-Since" not in request.headers
        return httpx.Response(200, content=b"id,year\nA,2020\n")

    with open_portal(task, handler) as (fetch, raw, staging, _):
        staging.file_validators.return_value = FileValidators(URL, "*", "invalid")
        assert bulk_file.run(task, fetch).outcome is Outcome.DONE
        raw.put.assert_called_once()


def test_conflicting_304_etag_is_retryable(task, open_portal):
    with open_portal(
        task, lambda req: httpx.Response(304, headers={"ETag": '"v2"'})
    ) as (fetch, raw, staging, _):
        staging.file_validators.return_value = FileValidators(URL, '"v1"', None)
        with pytest.raises(TemporaryError, match="ETag"):
            bulk_file.run(task, fetch)
        raw.put.assert_not_called()
        staging.insert.assert_not_called()


def test_incomplete_zip_with_valid_signature_is_retryable(task, open_portal):
    task = replace(task, params={"url": URL.replace(".csv", ".zip")})
    with open_portal(
        task, lambda req: httpx.Response(200, content=archive()[:-22])
    ) as (fetch, raw, staging, _):
        with pytest.raises(TemporaryError, match="end-of-directory"):
            bulk_file.run(task, fetch)
        raw.put.assert_not_called()
        staging.insert.assert_not_called()


@pytest.mark.parametrize(
    ("status", "body", "headers", "error", "outcome"),
    [
        case(
            "rate_limit",
            429,
            b"",
            {"Retry-After": "12"},
            RateLimitedError,
            Outcome.RETRY,
        ),
        case("unavailable", 503, b"", {}, RateLimitedError, Outcome.RETRY),
        case(
            "login",
            200,
            b'<form><input type="password"></form>',
            {},
            BlockedError,
            Outcome.BLOCKED,
        ),
        case(
            "captcha",
            200,
            b'<script src="https://www.google.com/recaptcha/api.js"></script>',
            {},
            BlockedError,
            Outcome.BLOCKED,
        ),
        case("gone", 404, b"", {}, GoneError, Outcome.GONE),
        case(
            "missing_fields",
            200,
            b'{"error":"missing download"}',
            {},
            ShapeError,
            Outcome.BROKEN,
        ),
        case(
            "fake_success",
            200,
            b"<html><title>503 Service Unavailable</title></html>",
            {},
            TemporaryError,
            Outcome.RETRY,
        ),
        case(
            "counts",
            200,
            b"id,name\n",
            {"Content-Length": "90"},
            TemporaryError,
            Outcome.RETRY,
        ),
        (206, b"id,name\n", {}, TemporaryError, Outcome.RETRY),
        (304, b"", {}, ShapeError, Outcome.BROKEN),
    ],
)
def test_invalid_responses_do_not_save(
    task, open_portal, status, body, headers, error, outcome
):
    with open_portal(
        task, lambda req: httpx.Response(status, content=body, headers=headers)
    ) as (fetch, raw, staging, _):
        with pytest.raises(error) as failure:
            bulk_file.run(task, fetch)
        result = from_fetch_error(failure.value)
        assert result.outcome is outcome and result.note
        raw.put.assert_not_called()
        staging.insert.assert_not_called()


@pytest.mark.connector_check("split")
@pytest.mark.connector_check("split_coverage")
def test_planned_file_set_covers_each_configured_download_once(task):
    assert bulk_file.plan(task.source)[0].scope == "source"

    @given(st.lists(st.integers(0, 999), min_size=2, max_size=15, unique=True))
    def partition(numbers):
        urls = [f"https://files-{n}.example.test/{n}.zip" for n in numbers]
        source = replace(task.source, config={"urls": urls})
        (parent,) = bulk_file.plan(source)
        assert parent.scope == "source"
        fetch = Mock()
        result = bulk_file.run(
            replace(task, source=source, kind=parent.kind, params=parent.params), fetch
        )
        assert result.outcome is Outcome.SPLIT and result.note
        assert [spec.params["url"] for spec in result.next_tasks] == urls
        assert all(spec.kind == "file" for spec in result.next_tasks)
        assert all(spec.scope == "item" for spec in result.next_tasks)
        assert [spec.host for spec in result.next_tasks] == [
            f"files-{n}.example.test" for n in numbers
        ]
        assert not fetch.mock_calls

    partition()


def test_plan_validates_url_set_and_cutoff(task, monkeypatch):
    with pytest.raises(ShapeError, match="unique"):
        bulk_file.plan(replace(task.source, config={"urls": [URL, URL]}))
    monkeypatch.setenv("BACKFILL_AS_OF", "2019-12-31")
    assert bulk_file.plan(replace(task.source, date_from=date(2020, 1, 1))) == []
