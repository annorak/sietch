import asyncio
import gzip
import hashlib
import socket
import time
from concurrent.futures import CancelledError
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from itertools import pairwise, repeat
from os import fstat
from threading import Event
from unittest.mock import AsyncMock, Mock, call
from urllib.parse import parse_qs

import httpx
import pytest
import respx
from prometheus_client import REGISTRY
from robots_cache import mock_robots_hosts

from permits.core.models import Source, Task
from permits.fetch.errors import (
    BlockedError,
    GoneError,
    HostBusyError,
    PlainForbiddenError,
    RateLimitedError,
    ShapeError,
    TemporaryError,
)
from permits.fetch.fetcher import open_fetcher
from permits.fetch.validators import require_json_keys, validate_pdf
from permits.storage.raw import RawObject, RawStore
from permits.storage.staging import Staging

URL = "https://city.example/permits"
HOST = "city.example"
USER_AGENT = "PermitsTest/1.0 (+https://agent.example/contact)"


async def wire_chunks(chunks):
    for chunk in chunks:
        yield chunk


@pytest.fixture
def hosts():
    return mock_robots_hosts()


@pytest.fixture
def raw():
    return Mock(spec=RawStore, wraps=RawStore(Mock(), "test-raw"))


@pytest.fixture
def staging():
    return Mock(spec=Staging)


@pytest.fixture
def task(monkeypatch):
    monkeypatch.setenv("USER_AGENT", USER_AGENT)
    monkeypatch.setenv("CRAWLER_CONTACT_URL", "https://agent.example/contact")
    source = Mock(
        spec=Source, source_id="city-records", issuer_id="city", platform="ckan"
    )
    return Mock(
        spec=Task,
        task_id=37,
        lane="http",
        source=source,
        source_id=source.source_id,
        host="catalog.example",
        kind="download",
        params={"year": 2020},
        claim_deadline=None,
    )


@pytest.fixture
def fetch_scope(task, hosts, raw, staging):
    return open_fetcher(task, "3.2", hosts, raw, staging)


@pytest.fixture
def fetch(fetch_scope):
    with fetch_scope as fetcher:
        yield fetcher


def test_catalog_key_is_scoped_to_search_and_removed_on_redirect(
    task, hosts, raw, staging, monkeypatch
):
    monkeypatch.setenv("DATA_GOV_API_KEY", "fixture-only")
    task.source.platform = "finder-data-gov"
    search = "https://api.gsa.gov/technology/datagov/v4/search"
    with open_fetcher(task, "1", hosts, raw, staging) as fetch, respx.mock() as router:
        catalog = router.get(search).respond(302, headers={"Location": URL})
        portal = router.get(URL).respond(200, json={"results": []})
        fetch.get(search, params={"q": "permits"})

    assert catalog.calls.last.request.headers["X-Api-Key"] == "fixture-only"
    assert "X-Api-Key" not in portal.calls.last.request.headers
    assert "fixture-only" not in repr(staging.insert.call_args)


@pytest.mark.parametrize(
    ("status", "error"),
    [
        (401, BlockedError),
        (403, PlainForbiddenError),
        (404, GoneError),
        (410, GoneError),
        (429, RateLimitedError),
        (503, RateLimitedError),
        (500, TemporaryError),
        (502, TemporaryError),
    ],
)
def test_http_errors(fetch, hosts, raw, staging, status, error):
    with respx.mock() as router:
        route = router.get(URL).respond(status, headers={"Retry-After": "75"})
        with pytest.raises(error) as failure:
            fetch.get(URL)
    assert type(failure.value) is error
    if error is RateLimitedError:
        assert failure.value.retry_after_s == 75
    assert route.call_count == 1
    hosts.send_slot.assert_called_once_with(HOST)
    hosts.record_response.assert_called_once_with(HOST, succeeded=False)
    raw.put.assert_not_called()
    staging.insert.assert_not_called()


@pytest.mark.parametrize(
    ("html", "error", "reason"),
    [
        ("<html>Forbidden</html>", PlainForbiddenError, "HTTP 403"),
        (
            "<html><title>Service unavailable</title></html>",
            PlainForbiddenError,
            "HTTP 403",
        ),
        ('<html><input type="password"></html>', BlockedError, "password"),
        (
            '<html><script src="https://www.google.com/recaptcha/api.js"></script></html>',
            BlockedError,
            "CAPTCHA",
        ),
    ],
)
def test_forbidden_response_checks_access_before_classification(
    fetch, raw, staging, html, error, reason
):
    with respx.mock() as router:
        router.get(URL).respond(403, html=html)
        with pytest.raises(error, match=reason):
            fetch.get(URL)
    raw.put.assert_not_called()
    staging.insert.assert_not_called()


@pytest.mark.parametrize(
    ("body", "mime", "validator", "error"),
    [
        (
            b'<html><form><input type="password"></form></html>',
            "text/html",
            None,
            BlockedError,
        ),
        (
            b'<html><script src="https://www.google.com/recaptcha/api.js"></script></html>',
            "text/html",
            None,
            BlockedError,
        ),
        (
            b"<html><title>503 Service Unavailable</title></html>",
            "text/html",
            None,
            TemporaryError,
        ),
        (b"<html>Permit portal</html>", "application/pdf", validate_pdf, ShapeError),
        (
            b'{"total": 1}',
            "application/json",
            lambda body: require_json_keys("records")(body),
            ShapeError,
        ),
    ],
    ids=["login", "captcha", "soft-error", "fake-pdf", "missing-json-key"],
)
def test_invalid_success_response(
    fetch, hosts, raw, staging, body, mime, validator, error
):
    with respx.mock() as router:
        router.get(URL).respond(200, content=body, headers={"Content-Type": mime})
        with pytest.raises(error):
            fetch.get(URL, validate=validator)
    hosts.record_response.assert_called_once_with(HOST, succeeded=False)
    raw.put.assert_not_called()
    staging.insert.assert_not_called()


def test_metrics_count_each_request_and_only_staged_bytes(fetch, staging):
    def requests():
        return (
            REGISTRY.get_sample_value(
                "permits_fetch_request_seconds_count", {"method": "GET"}
            )
            or 0
        )

    def saved_bytes():
        return REGISTRY.get_sample_value("permits_fetch_staged_bytes_total") or 0

    def successes():
        return (
            REGISTRY.get_sample_value(
                "permits_http_requests_total",
                {"host": "city.example", "result": "success"},
            )
            or 0
        )

    before_requests, before_bytes = requests(), saved_bytes()
    before_success = successes()
    payload = b"permit export"
    with respx.mock() as router:
        router.get(URL).respond(302, headers={"Location": "/export"})
        router.get("https://city.example/export").respond(200, content=payload)
        fetch.get(URL)
        staging.insert.side_effect = RuntimeError("staging unavailable")
        with pytest.raises(RuntimeError, match="staging unavailable"):
            fetch.get(URL)

    assert requests() - before_requests == 4
    assert successes() - before_success == 4
    assert saved_bytes() - before_bytes == len(payload)


def test_lease_loss_during_validation_stops_persistence_and_new_requests(
    task, hosts, raw, staging
):
    lease_lost = Event()
    with (
        open_fetcher(
            task, "3.2", hosts, raw, staging, lease_lost=lease_lost
        ) as fetcher,
        respx.mock() as router,
    ):
        route = router.get(URL).respond(200, content=b"permit export")
        with pytest.raises(CancelledError):
            fetcher.get(URL, validate=lambda body: lease_lost.set())
        with pytest.raises(CancelledError):
            fetcher.get(URL)

    assert route.call_count == 1
    hosts.send_slot.assert_called_once_with(HOST)
    hosts.record_response.assert_not_called()
    raw.put.assert_not_called()
    staging.insert.assert_not_called()


def test_wrong_content_type(fetch, raw, staging):
    with respx.mock() as router:
        router.get(URL).respond(200, text="permit export")
        with pytest.raises(ShapeError):
            fetch.get(URL, expected_content_type="application/json")
    raw.put.assert_not_called()
    staging.insert.assert_not_called()


@pytest.mark.parametrize(
    ("status", "headers", "html"),
    [
        (200, {"Cf-Mitigated": "challenge"}, '<a href="permits.pdf">Permits</a>'),
        (
            200,
            {},
            '<script src="/cdn-cgi/challenge-platform/h/g/orchestrate/chl_page/v1"></script>',
        ),
        (
            403,
            {},
            '<script src="/cdn-cgi/challenge-platform/h/b/orchestrate/chl_page/v1"></script>',
        ),
        (503, {}, '<script src="https://js.hcaptcha.com/1/api.js"></script>'),
        (
            403,
            {},
            '<p>One moment please</p><script src="https://js.hcaptcha.com/1/api.js"></script>',
        ),
        (
            503,
            {},
            '<title>Verify you are human</title><script src="/cdn-cgi/challenge-platform/h/g/check.js"></script>',
        ),
    ],
)
def test_interstitial_precedes_content(fetch, raw, staging, status, headers, html):
    validate = Mock(side_effect=AssertionError("interstitial reached the validator"))
    with respx.mock() as router:
        router.get(URL).respond(status, html=html, headers=headers)
        with pytest.raises(BlockedError) as error:
            fetch.get(URL, validate=validate)
    assert error.value.reason == "captcha"
    validate.assert_not_called()
    raw.put.assert_not_called()
    staging.insert.assert_not_called()


@pytest.mark.parametrize(
    ("html", "reason"),
    [
        ('<form><input type="password"></form>', "login_required"),
        ('<div class="g-recaptcha" data-sitekey="public"></div>', "captcha"),
        (
            '<script src="https://www.google.com/recaptcha/api.js?render=site-key"></script>',
            None,
        ),
        ("<html></html>", None),
    ],
)
def test_listing_shape_failure_diagnosed_after_validation(
    fetch, raw, staging, html, reason
):
    shape_error = ShapeError("Missing permit report links")
    validate = Mock(side_effect=shape_error)
    with respx.mock() as router:
        router.get(URL).respond(html=html)
        with pytest.raises(BlockedError if reason else ShapeError) as error:
            fetch.get(URL, validate=validate)
    validate.assert_called_once()
    if reason:
        assert error.value.reason == reason
    else:
        assert error.value is shape_error
    raw.put.assert_not_called()
    staging.insert.assert_not_called()


@pytest.mark.parametrize("status", [403, 503])
def test_score_script_preserves_http_failure(fetch, status):
    html = '<script src="https://www.google.com/recaptcha/api.js?render=site-key"></script>'
    with respx.mock() as router:
        router.get(URL).respond(status, html=html, headers={"Retry-After": "70"})
        with pytest.raises(
            PlainForbiddenError if status == 403 else RateLimitedError
        ) as error:
            fetch.get(URL)
    if status == 503:
        assert error.value.retry_after_s == 70


def test_unreadable_503_preserves_retry_after(fetch, raw, staging):
    with respx.mock() as router:
        router.get(URL).respond(
            503,
            content=b"encoded",
            headers={"Content-Encoding": "unknown", "Retry-After": "80"},
        )
        with pytest.raises(RateLimitedError) as error:
            fetch.get(URL)
    assert error.value.retry_after_s == 80
    raw.put.assert_not_called()
    staging.insert.assert_not_called()


@pytest.mark.parametrize("encoding", ["br", "gzip"])
def test_unreadable_403_preserves_forbidden_observation(fetch, raw, staging, encoding):
    from permits.core.models import Outcome
    from permits.worker.outcomes import from_fetch_error

    with respx.mock() as router:
        router.get(URL).respond(
            403, headers={"Content-Encoding": encoding}, content=b""
        )
        with pytest.raises(PlainForbiddenError) as error:
            fetch.get(URL)
    result = from_fetch_error(error.value)
    assert result.outcome is Outcome.RETRY
    assert result.plain_403
    raw.put.assert_not_called()
    staging.insert.assert_not_called()


def test_public_report_with_interactive_widget_round_trips_through_replay(
    fetch, staging
):
    from permits.fetch.replay import ReplayFetcher

    link = b'<a href="/may.pdf">May permits</a>'
    html = b"<main>" + link + b'</main><form><div class="h-captcha"></div></form>'

    def require_report(body):
        if link not in body.read():
            raise ShapeError("Missing May permit report")

    with respx.mock() as router:
        router.get(URL).respond(content=html, content_type="text/html")
        page = fetch.get(URL, validate=require_report)
    assert page.body.read() == html
    record = staging.insert.call_args.args[0]
    replay = ReplayFetcher([record], lambda digest: html)
    try:
        assert replay.get(URL, validate=require_report).body.read() == html
    finally:
        replay.close()


@pytest.mark.parametrize(
    ("headers", "wire_body", "error"),
    [
        ({"Content-Type": "application/pdf"}, b"<html>Listing</html>", ShapeError),
        ({"Content-Encoding": "unknown"}, b"encoded data", ShapeError),
        ({"Content-Encoding": "gzip"}, gzip.compress(b"record")[:-5], TemporaryError),
    ],
    ids=["declared-pdf", "unsupported-encoding", "truncated-gzip"],
)
def test_invalid_stream_rejected_before_persistence(
    fetch, raw, staging, headers, wire_body, error
):
    with respx.mock() as router:
        router.get(URL).mock(
            side_effect=lambda request: httpx.Response(
                200, headers=headers, content=wire_chunks([wire_body])
            )
        )
        with pytest.raises(error):
            fetch.get(URL)
    raw.put.assert_not_called()
    staging.insert.assert_not_called()


def test_concatenated_gzip_members_preserve_all_body_bytes(fetch, raw):
    expected = b"record one\nrecord two\n"
    wire_body = gzip.compress(b"record one\n") + gzip.compress(b"record two\n")

    def upload(body, *, content_type, check_active):
        check_active()
        assert body.read() == expected
        digest = hashlib.sha256(expected).hexdigest()
        return RawObject(digest, f"raw/sha256/{digest[:2]}/{digest}", len(expected))

    raw.put.side_effect = upload
    with respx.mock() as router:
        router.get(URL).mock(
            return_value=httpx.Response(
                200,
                headers={"Content-Encoding": "gzip"},
                content=wire_chunks([wire_body]),
            )
        )
        result = fetch.get(URL)
    assert result.body.read() == expected


def test_already_buffered_httpx_gzip_body(fetch):
    content = b"permit"
    with respx.mock(using="httpx") as router:
        router.get(URL).mock(
            side_effect=lambda request: httpx.Response(
                200,
                headers={"Content-Encoding": "gzip"},
                content=gzip.compress(content),
                request=request,
            )
        )
        result = fetch.get(URL)
    assert result.body.read() == content


def test_retry_after_http_date(fetch, monkeypatch):
    now = datetime(2026, 6, 10, tzinfo=UTC)
    clock = Mock(wraps=datetime)
    clock.now.return_value = now
    monkeypatch.setattr("permits.fetch.fetcher.datetime", clock)
    with respx.mock() as router:
        router.get(URL).respond(
            429,
            headers={
                "Retry-After": format_datetime(now + timedelta(seconds=90), usegmt=True)
            },
        )
        with pytest.raises(RateLimitedError) as failure:
            fetch.get(URL)
    assert failure.value.retry_after_s == 90


def test_unexpected_validator_failure_reaches_worker(fetch, raw, staging):
    def broken_validator(body):
        raise RuntimeError("parser bug")

    with respx.mock() as router:
        router.get(URL).respond(200, json={"records": []})
        with pytest.raises(RuntimeError, match="parser bug"):
            fetch.get(URL, validate=broken_validator)
    raw.put.assert_not_called()
    staging.insert.assert_not_called()


def test_post_redirect_and_stage_decoded_response(fetch_scope, hosts, raw, staging):
    archive_url = "https://files.example/export"
    payload = b"%PDF-1.7\npermit data"
    digest = hashlib.sha256(payload).hexdigest()
    key = f"raw/sha256/{digest[:2]}/{digest}"

    def upload(body, *, content_type, check_active):
        check_active()
        assert content_type == "application/pdf"
        assert body.read() == payload
        staging.insert.assert_not_called()
        return RawObject(digest, key, len(payload))

    def serve_file(request):
        assert hosts.send_slot.call_args_list == [call(HOST), call("files.example")]
        assert request.headers["User-Agent"] == USER_AGENT
        assert request.extensions["timeout"]["connect"] == 10
        assert request.extensions["timeout"]["read"] == 60
        return httpx.Response(
            200,
            headers={"Content-Type": "application/pdf", "Content-Encoding": "gzip"},
            content=wire_chunks([gzip.compress(payload)]),
        )

    raw.put.side_effect = upload
    with respx.mock() as router, fetch_scope as fetcher:
        route = router.post(URL).respond(303, headers={"Location": archive_url})
        router.get(archive_url).mock(side_effect=serve_file)
        result = fetcher.post(URL, data={"year": "2020"}, validate=validate_pdf)
        assert parse_qs(route.calls[0].request.content.decode()) == {"year": ["2020"]}
        assert result.body.read() == payload
        assert (result.final_url, result.status_code) == (archive_url, 200)
        assert (result.sha256, result.s3_key) == (digest, key)
        raw.put.assert_called_once()
        staging.insert.assert_called_once()
        record = staging.insert.call_args.args[0]
        assert record.fetch_id == result.fetch_id
        assert (record.url, record.final_url, record.method) == (
            URL,
            archive_url,
            "POST",
        )
        assert record.request_params == {"year": "2020"}
        assert (record.task_id, record.task_kind, record.task_params) == (
            37,
            "download",
            {"year": 2020},
        )
        assert (record.source_id, record.issuer_id) == ("city-records", "city")
        assert (record.origin, record.connector, record.connector_version) == (
            "crawler",
            "ckan",
            "3.2",
        )
        assert record.fetched_at.utcoffset() == timedelta(0)
        assert record.status_code == 200
        assert httpx.Headers(record.response_headers)["Content-Encoding"] == "gzip"
        assert (record.sha256, record.s3_key, record.bytes) == (
            digest,
            key,
            len(payload),
        )
        assert hosts.record_response.call_args_list == [
            call(HOST, succeeded=True),
            call("files.example", succeeded=True),
        ]
    assert result.body.closed


def test_host_busy_preserves_send_time_and_never_sends(fetch, hosts, raw, staging):
    next_slot = datetime.now(UTC) + timedelta(minutes=2)
    hosts.send_slot.side_effect = HostBusyError(next_slot)
    request_count = REGISTRY.get_sample_value(
        "permits_fetch_request_seconds_count", {"method": "GET"}
    )
    with respx.mock() as router:
        with pytest.raises(HostBusyError) as failure:
            fetch.get(URL)
        assert not router.calls
    assert failure.value.send_at == next_slot
    hosts.record_response.assert_not_called()
    raw.put.assert_not_called()
    staging.insert.assert_not_called()
    assert (
        REGISTRY.get_sample_value(
            "permits_fetch_request_seconds_count", {"method": "GET"}
        )
        == request_count
    )


def test_waits_for_slot_exactly_sixty_seconds_ahead(fetch, hosts, monkeypatch):
    sleep = AsyncMock()
    monkeypatch.setattr("permits.fetch.fetcher.asyncio.sleep", sleep)
    hosts.send_slot.return_value = nullcontext(60.0)

    def serve(request):
        sleep.assert_awaited_once_with(60)
        return httpx.Response(204)

    with respx.mock() as router:
        router.get(URL).mock(side_effect=serve)
        assert fetch.get(URL).status_code == 204


def test_get_preserves_query_and_encodes_multivalued_params(fetch, staging):
    params = {"name": "East & West", "level": ["city", "county"]}
    with respx.mock() as router:
        route = router.get(host=HOST).respond(200, json={"records": []})
        result = fetch.get(URL + "?view=public", params=params)
    sent = route.calls[0].request.url
    assert parse_qs(sent.query.decode()) == {
        "view": ["public"],
        "name": ["East & West"],
        "level": ["city", "county"],
    }
    assert result.final_url == str(sent)
    assert staging.insert.call_args.args[0].request_params == params


def test_public_fetch_does_not_reuse_cookies_from_an_earlier_call(fetch):
    with respx.mock() as router:
        router.get(URL).respond(200, headers={"Set-Cookie": "session=first; Path=/"})
        unrelated = router.get(URL + "/other").respond(200)
        fetch.get(URL)
        fetch.get(URL + "/other")
    assert "cookie" not in unrelated.calls[0].request.headers


@pytest.mark.parametrize("error", [httpx.ReadTimeout, httpx.ConnectError])
def test_transport_exhaustion(fetch, hosts, raw, staging, error):
    with respx.mock() as router:
        route = router.get(URL).mock(side_effect=error("connection interrupted"))
        with pytest.raises(TemporaryError):
            fetch.get(URL)
    assert route.call_count == 3
    assert hosts.send_slot.call_args_list == [call(HOST)] * 3
    assert hosts.record_response.call_args_list == [call(HOST, succeeded=False)] * 3
    raw.put.assert_not_called()
    staging.insert.assert_not_called()


@pytest.mark.parametrize(
    ("errno", "error", "attempts"),
    [(socket.EAI_NONAME, GoneError, 1), (socket.EAI_AGAIN, TemporaryError, 3)],
)
def test_dns_errors(fetch, hosts, raw, staging, monkeypatch, errno, error, attempts):
    lookup = Mock(side_effect=socket.gaierror(errno, "lookup failed"))
    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    with pytest.raises(error):
        fetch.get(URL)
    assert lookup.call_count == attempts
    assert hosts.send_slot.call_args_list == [call(HOST)] * attempts
    hosts.record_response.assert_any_call(HOST, succeeded=False)
    raw.put.assert_not_called()
    staging.insert.assert_not_called()


def test_redirect_limit(fetch, hosts, raw, staging):
    with respx.mock() as router:
        route = router.get(host=HOST).mock(
            side_effect=lambda request: httpx.Response(
                302, headers={"Location": f"/hop-{len(router.calls) + 1}"}
            )
        )
        with pytest.raises((TemporaryError, ShapeError)):
            fetch.get(URL)
        assert route.call_count == 6
    assert hosts.send_slot.call_args_list == [call(HOST)] * 6
    raw.put.assert_not_called()
    staging.insert.assert_not_called()


def test_five_307_redirects_replay_post_form(fetch, hosts):
    with respx.mock() as router:
        urls = [URL] + [f"https://{HOST}/part/{i}" for i in range(1, 6)]
        for original, target in pairwise(urls):
            router.post(original).respond(307, headers={"Location": target})
        router.post(urls[-1]).respond(201, json={"created": True})
        result = fetch.post(URL, data={"permit": "A & B"})
        assert result.status_code == 201
        assert result.final_url == urls[-1]
        for request, _ in router.calls:
            assert parse_qs(request.content.decode()) == {"permit": ["A & B"]}
    assert hosts.send_slot.call_args_list == [call(HOST)] * 6
    assert hosts.record_response.call_args_list == [call(HOST, succeeded=True)] * 6


def test_transfer_deadline(fetch, hosts, raw, staging, monkeypatch):
    clock = Mock(wraps=time)
    clock.monotonic.return_value = 0
    monkeypatch.setattr("permits.fetch.fetcher.time", clock)

    async def slow_body():
        yield b"start"
        clock.monotonic.return_value += 1801
        yield b"end"

    with respx.mock() as router:
        router.get(URL).mock(
            side_effect=lambda request: httpx.Response(200, content=slow_body())
        )
        with pytest.raises(TemporaryError):
            fetch.get(URL)
    hosts.record_response.assert_any_call(HOST, succeeded=False)
    raw.put.assert_not_called()
    staging.insert.assert_not_called()


def test_large_download_uses_claim_budget(task, hosts, raw, staging, monkeypatch):
    task.claim_deadline = datetime.now(UTC) + timedelta(hours=6)
    clock = Mock(wraps=time)
    clock.monotonic.return_value = 0
    monkeypatch.setattr("permits.fetch.fetcher.time", clock)

    async def progressing_body():
        for _ in range(40):
            clock.monotonic.return_value += 60
            yield b"x" * (64 * 1024)

    with open_fetcher(task, "1", hosts, raw, staging) as fetch, respx.mock() as router:
        router.get(URL).mock(
            side_effect=lambda request: httpx.Response(200, content=progressing_body())
        )
        fetch.get(URL)
    raw.put.assert_called_once()
    staging.insert.assert_called_once()


def test_trickling_download_fails_throughput_floor(fetch, raw, staging, monkeypatch):
    clock = Mock(wraps=time)
    clock.monotonic.return_value = 0
    monkeypatch.setattr("permits.fetch.fetcher.time", clock)

    async def trickle():
        for _ in range(4):
            clock.monotonic.return_value += 30
            yield b"x"

    with respx.mock() as router:
        router.get(URL).mock(
            side_effect=lambda request: httpx.Response(200, content=trickle())
        )
        with pytest.raises(TemporaryError, match="throughput"):
            fetch.get(URL)
    raw.put.assert_not_called()
    staging.insert.assert_not_called()


def test_trickling_robots_fails_throughput_floor(
    task, hosts, raw, staging, monkeypatch
):
    task.source.platform = "pdf_listing"
    clock = Mock(wraps=time)
    clock.monotonic.return_value = 0
    monkeypatch.setattr("permits.fetch.fetcher.time", clock)

    async def trickle():
        for chunk in (b"User-agent: *\n", b"Allow: /\n", b"#a", b"#b"):
            clock.monotonic.return_value += 30
            yield chunk

    with (
        open_fetcher(task, "1", hosts, raw, staging) as fetch,
        respx.mock(assert_all_called=False) as router,
    ):
        router.get("https://city.example/robots.txt").mock(
            side_effect=lambda request: httpx.Response(200, content=trickle())
        )
        target = router.get(URL).respond(200, json={"permits": []})
        with pytest.raises(TemporaryError, match="throughput"):
            fetch.get(URL)
    assert not target.called
    raw.put.assert_not_called()
    staging.insert.assert_not_called()


@pytest.mark.parametrize("elapsed", [6 * 3600, 6 * 3600 - 299])
def test_claim_budget_reserves_persistence_time(
    task, hosts, raw, staging, monkeypatch, elapsed
):
    task.claim_deadline = datetime.now(UTC) + timedelta(hours=6)
    clock = Mock(wraps=time)
    clock.monotonic.return_value = 0
    monkeypatch.setattr("permits.fetch.fetcher.time", clock)

    async def late_body():
        clock.monotonic.return_value += elapsed
        yield b"x" * (64 * 1024)

    with open_fetcher(task, "1", hosts, raw, staging) as fetch, respx.mock() as router:
        router.get(URL).mock(
            side_effect=lambda request: httpx.Response(200, content=late_body())
        )
        with pytest.raises(TemporaryError, match="deadline"):
            fetch.get(URL)
    raw.put.assert_not_called()
    staging.insert.assert_not_called()


def test_initial_burst_does_not_subsidize_trickle(fetch, raw, monkeypatch):
    clock = Mock(wraps=time)
    clock.monotonic.return_value = 0
    monkeypatch.setattr("permits.fetch.fetcher.time", clock)

    async def burst_then_trickle():
        clock.monotonic.return_value = 60
        yield b"x" * (1024 * 1024)
        clock.monotonic.return_value = 120
        yield b"x"

    with respx.mock() as router:
        router.get(URL).mock(
            side_effect=lambda request: httpx.Response(
                200, content=burst_then_trickle()
            )
        )
        with pytest.raises(TemporaryError, match="throughput"):
            fetch.get(URL)
    raw.put.assert_not_called()


def test_deadline_cancels_pending_body_read(fetch, hosts, raw, staging, monkeypatch):
    elapsed = 0
    clock = Mock(wraps=time)
    clock.monotonic.side_effect = lambda: time.monotonic() + elapsed
    monkeypatch.setattr("permits.fetch.fetcher.time", clock)

    class DelayedChunk(httpx.SyncByteStream, httpx.AsyncByteStream):
        started = False
        resumed = False

        def __iter__(self):
            nonlocal elapsed
            self.started = True
            elapsed = 1802
            self.resumed = True
            yield b"late"

        async def __aiter__(self):
            nonlocal elapsed
            self.started = True
            loop = asyncio.get_running_loop()
            original_time = loop.time
            monkeypatch.setattr(loop, "time", lambda: original_time() + elapsed)

            def advance_clock():
                nonlocal elapsed
                elapsed = 1802

            loop.call_soon(advance_clock)
            await asyncio.sleep(1801)
            self.resumed = True
            yield b"late"

    stream = DelayedChunk()
    with respx.mock() as router:
        router.get(URL).mock(return_value=httpx.Response(200, stream=stream))
        with pytest.raises(TemporaryError):
            fetch.get(URL)
    assert stream.started
    assert not stream.resumed
    hosts.record_response.assert_called_once_with(HOST, succeeded=False)
    raw.put.assert_not_called()
    staging.insert.assert_not_called()


def test_retry_discards_partial_body(fetch, hosts, raw, staging):
    async def interrupted():
        yield b"partial"
        raise httpx.ReadError("connection reset by peer")

    def upload(body, *, content_type, check_active):
        check_active()
        assert body.read() == b"complete"
        digest = hashlib.sha256(b"complete").hexdigest()
        return RawObject(digest, f"raw/sha256/{digest[:2]}/{digest}", 8)

    raw.put.side_effect = upload
    with respx.mock() as router:
        route = router.get(URL, params={"page": "2"}).mock(
            side_effect=[
                httpx.Response(200, content=interrupted()),
                httpx.Response(200, content=b"complete"),
            ]
        )
        result = fetch.get(URL, params={"page": "2"})
    assert route.call_count == 2
    assert hosts.send_slot.call_args_list == [call(HOST), call(HOST)]
    assert result.body.read() == b"complete"
    raw.put.assert_called_once()
    staging.insert.assert_called_once()
    assert hosts.record_response.call_args == call(HOST, succeeded=True)


def test_large_stream_is_on_disk_before_upload_and_closes_at_scope_exit(
    fetch_scope, raw
):
    chunk = b"p" * (64 * 1024)
    chunks = 256
    length = len(chunk) * chunks

    def upload(body, *, content_type, check_active):
        check_active()
        # fileno() can roll an in-memory spool onto disk, so check its name first.
        assert body.name is not None
        assert fstat(body.fileno()).st_size == length
        assert body.read(len(chunk)) == chunk
        return RawObject("a" * 64, "raw/sha256/aa/" + "a" * 64, length)

    raw.put.side_effect = upload
    with respx.mock() as router, fetch_scope as fetcher:
        router.get(URL).mock(
            return_value=httpx.Response(
                200,
                headers={"Content-Type": "application/octet-stream"},
                content=wire_chunks(repeat(chunk, chunks)),
            )
        )
        result = fetcher.get(URL)
        result.body.seek(-len(chunk), 2)
        assert result.body.read() == chunk
    assert result.body.closed


def test_json_search_records_public_tenant_and_replays(fetch, staging):
    from permits.fetch.replay import ReplayFetcher

    data = {"nested": {"page": 2}}
    headers = {"tenantId": "7"}
    with respx.mock() as router:
        route = router.post(URL).respond(json={"TotalFound": 0})
        saved = fetch.post_json(URL, data=data, headers=headers)
    assert route.calls.last.request.headers["tenantId"] == "7"
    assert route.calls.last.request.headers["content-type"] == "application/json"
    record = staging.insert.call_args.args[0]
    replay = ReplayFetcher([record], lambda _: saved.body.read())
    try:
        assert replay.post_json(URL, data=data, headers=headers).sha256 == saved.sha256
    finally:
        replay.close()


def test_get_replay_distinguishes_public_tenants(fetch, staging):
    from permits.fetch.replay import ReplayFetcher

    query = {"status": "issued"}
    with respx.mock() as router:
        route = router.get(URL, params=query).respond(json={"PermitId": "example"})
        saved = fetch.get(URL, params=query, headers={"tenantId": "2"})
    assert route.calls.last.request.headers["tenantid"] == "2"
    record = staging.insert.call_args.args[0]
    replay = ReplayFetcher([record], lambda _: saved.body.read())
    try:
        with pytest.raises(ShapeError, match="No archived response"):
            replay.get(URL, params=query, headers={"tenantid": "3"})
        assert (
            replay.get(URL, params=query, headers={"tenantid": "2"}).sha256
            == saved.sha256
        )
    finally:
        replay.close()


def test_browser_request_on_http_lane_needs_handoff(fetch):
    from permits.fetch.errors import BrowserRequired

    with pytest.raises(BrowserRequired):
        fetch.browser(URL)


def test_pdf_listing_checks_robots_before_fetching_listing(task, hosts, raw, staging):
    task.source.platform = "pdf_listing"
    with respx.mock(assert_all_called=False) as router:
        policy = router.get("https://city.example/robots.txt").respond(
            text="User-agent: *\nDisallow: /permits\n"
        )
        listing = router.get(URL).respond(html="<a href='may.pdf'>May permits</a>")
        with (
            open_fetcher(task, "1", hosts, raw, staging) as fetch,
            pytest.raises(BlockedError, match="robots"),
        ):
            fetch.get(URL)

    assert policy.call_count == 1
    assert listing.call_count == 0


@pytest.mark.parametrize("status", [400, 401, 403, 404, 410, 451])
def test_unavailable_robots_allows_listing(status, task, hosts, raw, staging):
    task.source.platform = "html_table"
    with respx.mock() as router, open_fetcher(task, "1", hosts, raw, staging) as fetch:
        router.get("https://city.example/robots.txt").respond(status, html="login")
        listing = router.get(URL).respond(text="public")
        assert fetch.get(URL).body.read() == b"public"
        assert listing.call_count == 1
    assert hosts.send_slot.call_args_list == [call(HOST), call(HOST)]


@pytest.mark.parametrize(
    "response", [429, 500, 503, 599, httpx.ConnectError, httpx.ReadTimeout]
)
def test_unreachable_robots_retries_without_sending_target(
    response, task, hosts, raw, staging
):
    task.source.platform = "directory_index"
    with respx.mock() as router:
        policy = router.get("https://city.example/robots.txt")
        if isinstance(response, int):
            policy.respond(response, headers={"Retry-After": "90000"})
        else:
            policy.mock(side_effect=response("unreachable"))
        with (
            open_fetcher(task, "1", hosts, raw, staging) as fetch,
            pytest.raises(TemporaryError, match="robots.txt unreachable") as error,
        ):
            fetch.get(URL)
        assert error.value.retry_after_s >= (
            90000 if isinstance(response, int) else 86400
        )
        with (
            open_fetcher(task, "1", hosts, raw, staging) as fetch,
            pytest.raises(HostBusyError),
        ):
            fetch.get(URL)
        assert policy.call_count == len(router.calls) == 1
    raw.put.assert_not_called()


@pytest.mark.parametrize(
    ("media_type", "body"),
    [
        ("text/html", b"User-agent: *\nDisallow: /\n"),
        ("text/plain", b"\xef\xbb\xbf  <!DOCTYPE html>\nUser-agent: *\nDisallow: /\n"),
        ("text/plain", b"\xff\xfe garbage"),
    ],
)
def test_html_or_unparseable_robots_allows_pages(
    media_type, body, task, hosts, raw, staging
):
    task.source.platform = "new-connector"
    with respx.mock() as router, open_fetcher(task, "1", hosts, raw, staging) as fetch:
        router.get("https://city.example/robots.txt").respond(
            content=body, content_type=media_type
        )
        router.get(URL).respond(text="public")
        assert fetch.get(URL).body.read() == b"public"


def test_600_kib_robots_uses_first_500_kib_across_tasks(task, hosts, raw, staging):
    task.source.platform = "accela"
    prefix = b"User-agent: *\nDisallow: /hidden\n#"
    policy = prefix.ljust(500 * 1024 - 1, b" ") + b"\nDisallow: /permits\n"
    policy = policy.ljust(600 * 1024, b" ")
    with respx.mock() as router:
        rules = router.get("https://city.example/robots.txt").respond(content=policy)
        router.get(URL).respond(text="public")
        with open_fetcher(task, "1", hosts, raw, staging) as fetch:
            assert fetch.get(URL).body.read() == b"public"
        task.task_id += 1
        with open_fetcher(task, "1", hosts, raw, staging) as fetch:
            with pytest.raises(BlockedError) as error:
                fetch.get("https://city.example/hidden")
            assert error.value.reason == "robots"
        assert rules.call_count == 1
    assert [row.args[0].url for row in staging.insert.call_args_list] == [URL]


def test_robots_stops_reading_after_the_parse_limit(task, hosts, raw, staging):
    task.source.platform = "pdf_listing"

    async def long_policy():
        yield b"User-agent: *\nDisallow: /permits\n#".ljust(500 * 1024, b" ")
        raise httpx.ReadError("reader requested bytes beyond the robots limit")

    with respx.mock() as router, open_fetcher(task, "1", hosts, raw, staging) as fetch:
        router.get("https://city.example/robots.txt").mock(
            return_value=httpx.Response(200, content=long_policy())
        )
        with pytest.raises(BlockedError, match="robots"):
            fetch.get(URL)
    raw.put.assert_not_called()


def test_robots_does_not_apply_a_truncated_allow_rule(task, hosts, raw, staging):
    task.source.platform = "pdf_listing"
    rule = b"\nAllow: /permits"
    policy = b"User-agent: *\nDisallow: /permits\n#".ljust(500 * 1024 - len(rule))
    with (
        respx.mock(assert_all_called=False) as router,
        open_fetcher(task, "1", hosts, raw, staging) as fetch,
    ):
        router.get("https://city.example/robots.txt").respond(
            content=policy + rule + b"/open\n"
        )
        listing = router.get(URL).respond(text="private")
        with pytest.raises(BlockedError):
            fetch.get(URL)
        assert listing.call_count == 0


def test_robots_keeps_the_last_rule_at_exact_chunked_eof(task, hosts, raw, staging):
    task.source.platform = "html_table"
    last = b"\nDisallow: /permits"
    policy = b"User-agent: *\n#".ljust(500 * 1024 - len(last)) + last
    with (
        respx.mock(assert_all_called=False) as router,
        open_fetcher(task, "1", hosts, raw, staging) as fetch,
    ):
        router.get("https://city.example/robots.txt").mock(
            return_value=httpx.Response(200, content=wire_chunks([policy]))
        )
        listing = router.get(URL).respond(text="private")
        with pytest.raises(BlockedError):
            fetch.get(URL)
        assert listing.call_count == 0
    assert staging.insert.call_args.args[0].sha256 == hashlib.sha256(policy).hexdigest()


@pytest.mark.parametrize(
    ("status", "span"),
    [(206, "bytes 40-44/45"), (206, "bytes 0-4/100"), (200, "bytes 0-4/100")],
)
def test_incomplete_robots_range_retries(status, span, task, hosts, raw, staging):
    task.source.platform = "pdf_listing"
    with (
        respx.mock(assert_all_called=False) as router,
        open_fetcher(task, "1", hosts, raw, staging) as fetch,
    ):
        router.get("https://city.example/robots.txt").respond(
            status, content=b"# end", headers={"Content-Range": span}
        )
        listing = router.get(URL).respond(text="private")
        with pytest.raises(TemporaryError):
            fetch.get(URL)
        assert listing.call_count == 0
    raw.put.assert_not_called()


@pytest.mark.parametrize("complete", [True, False])
def test_robots_uses_a_range_covering_the_required_prefix(
    complete, task, hosts, raw, staging
):
    task.source.platform = "pdf_listing"
    body = b"User-agent: *\nDisallow: /permits\n"
    if not complete:
        body = body.ljust(500 * 1024, b" ")
    total = len(body) if complete else len(body) + 100
    with respx.mock() as router, open_fetcher(task, "1", hosts, raw, staging) as fetch:
        router.get("https://city.example/robots.txt").respond(
            206,
            content=body,
            headers={"Content-Range": f"bytes 0-{len(body) - 1}/{total}"},
        )
        with pytest.raises(BlockedError, match="robots"):
            fetch.get(URL)
    assert raw.put.call_count == int(complete)


def test_robots_redirect_does_not_share_the_active_form_session(
    task, hosts, raw, staging
):
    task.source.platform = "accela"
    mirror = "https://mirror.example/page"
    with respx.mock() as router, open_fetcher(task, "1", hosts, raw, staging) as fetch:
        router.get("https://city.example/robots.txt").respond(404)
        entry = router.get(URL).respond(
            text="form", headers={"Set-Cookie": "portal=original; Path=/"}
        )
        router.get("https://mirror.example/robots.txt").respond(
            302, headers={"Location": "https://city.example/mirror-policy"}
        )
        policy = router.get("https://city.example/mirror-policy").respond(
            text="User-agent: *\nAllow: /",
            headers={"Set-Cookie": "portal=policy; Path=/"},
        )
        router.get(mirror).respond(text="form help")
        with fetch.form_session():
            fetch.get(URL)
            fetch.get(mirror)
            fetch.get(URL)
        assert "cookie" not in policy.calls.last.request.headers
        assert entry.calls.last.request.headers["cookie"] == "portal=original"


def test_product_groups_and_crawl_delay_use_the_configured_token(
    task, hosts, raw, staging
):
    task.source.platform = "opengov"
    rules = (
        "User-agent: *\nDisallow: /\n"
        "User-agent: agent.example\nDisallow: /permits\nCrawl-delay: 90\n"
        "User-agent: PERMITSTEST\nAllow: /permits\nCrawl-delay: 2.0001\n"
        "User-agent: PermitsTest\nDisallow: /private\n"
    )
    with respx.mock() as router, open_fetcher(task, "1", hosts, raw, staging) as fetch:
        router.get("https://city.example/robots.txt").respond(text=rules)
        router.get(URL).respond(text="public")
        assert fetch.get(URL).body.read() == b"public"
        with pytest.raises(BlockedError):
            fetch.get("https://city.example/private")
    assert hosts.raise_crawl_delay.call_args == call(HOST, 2001)


@pytest.mark.parametrize("redirects", [5, 6])
def test_robots_redirect_limit_applies_to_original_origin(
    redirects, task, hosts, raw, staging
):
    task.source.platform = "pdf_listing"
    origin = "https://publisher.example"
    with respx.mock(assert_all_called=False) as router:
        src = "https://city.example/robots.txt"
        for i in range(redirects):
            dest = f"{origin}/policy{i}"
            router.get(src).respond(302, headers={"Location": dest})
            src = dest
        final = router.get(src).respond(text="User-agent: *\nDisallow: /permits\n")
        page = router.get(URL).respond(text="public")
        with open_fetcher(task, "1", hosts, raw, staging) as fetch:
            if redirects == 5:
                with pytest.raises(BlockedError):
                    fetch.get(URL)
            else:
                assert fetch.get(URL).body.read() == b"public"
        assert final.call_count == (redirects == 5)
        assert page.call_count == (redirects == 6)
    assert hosts.send_slot.call_args_list == [
        call(HOST),
        *[call("publisher.example")] * 5,
        *([call(HOST)] if redirects == 6 else []),
    ]


def test_published_data_skips_robots(fetch, hosts):
    with respx.mock() as router:
        router.get(URL).respond(text="public")
        assert fetch.get(URL).body.read() == b"public"
    assert hosts.send_slot.call_args_list == [call(HOST)]
    hosts.robots_cache.assert_not_called()


def test_native_opengov_host_checks_policy_with_incorrect_discovery_guess(
    task, hosts, raw, staging
):
    task.source.platform = "discovery-verify"
    task.params = {"platform_guess": "ckan"}
    origin = "https://countyoflakeca.portal.opengov.com"
    with open_fetcher(task, "1", hosts, raw, staging) as fetch, respx.mock() as router:
        policy = router.get(origin + "/robots.txt").respond(
            text="User-agent: *\nDisallow: /\n"
        )
        with pytest.raises(BlockedError, match="robots.txt disallows"):
            fetch.get(origin + "/search")
        assert policy.call_count == len(router.calls) == 1


def test_vendor_redirect_checks_the_destination_policy_before_fetching(
    task, hosts, raw, staging
):
    task.source.platform = "accela"
    target = "https://publisher.example/permits"
    with open_fetcher(task, "1", hosts, raw, staging) as fetch, respx.mock() as router:
        router.get("https://city.example/robots.txt").respond(404)
        router.get(URL).respond(302, headers={"Location": target})
        router.get("https://publisher.example/robots.txt").respond(
            text="User-agent: *\nDisallow: /permits\n"
        )
        with pytest.raises(BlockedError, match="robots.txt disallows"):
            fetch.get(URL)
    assert hosts.send_slot.call_args_list == [
        call(HOST),
        call(HOST),
        call("publisher.example"),
    ]
    assert staging.insert.call_count == raw.put.call_count == 1
    assert (
        staging.insert.call_args.args[0].url == "https://publisher.example/robots.txt"
    )


@pytest.mark.parametrize(
    ("fragment", "requires_login"),
    [
        (
            b'<div class="results" ng-repeat="row in rows"><span class="permit-no">Permit 42</span></div>',
            False,
        ),
        (
            (
                b'<header><form><input type="password"></form></header>'
                b"<table><tr><td><span>Permit 42</span></td></tr></table>"
            ),
            False,
        ),
        (
            b'<form action="/staff"><label>Password<input type="password"></label></form>',
            True,
        ),
    ],
    ids=["text-fragment", "public-table-with-staff-login", "login"],
)
def test_browser_hydrates_through_metered_fetches(
    task, hosts, raw, staging, fragment, requires_login
):
    from permits.fetch.fetcher import BROWSER_INTERNAL_GET_NOTE
    from permits.fetch.replay import ReplayFetcher

    task.lane = "browser"
    bodies = {}

    def store(body, **kwargs):
        data = body.read()
        digest = hashlib.sha256(data).hexdigest()
        bodies[digest] = data
        return RawObject(digest, f"raw/{digest}", len(data))

    raw.put.side_effect = store

    def requires(marker):
        def validate(body):
            if marker not in body.read():
                raise ShapeError(f"Missing {marker!r}")

        return validate

    shell = b'<html><body><main></main><script src="/load.js"></script></body></html>'
    script = (
        b'const xhr = new XMLHttpRequest(); xhr.open("GET", "/permit-fragment");'
        b'xhr.onload = () => {document.querySelector("main").innerHTML = xhr.responseText};'
        b"xhr.send()"
    )
    validate = requires(b"Permit 42</span>")
    document = requires(b'<script src="/load.js">')
    post_shape = requires(b"<main>Search complete</main>")
    latest_shape = requires(b"<main>Latest connector response</main>")

    with respx.mock() as router, open_fetcher(task, "1", hosts, raw, staging) as fetch:
        router.get(URL).mock(
            side_effect=[
                httpx.Response(
                    200,
                    content=shell,
                    headers={
                        "Content-Type": "text/html",
                        "Set-Cookie": "session=fixture; Path=/",
                    },
                ),
                httpx.Response(200, html="<main>Latest connector response</main>"),
            ]
        )
        router.get("https://city.example/load.js").respond(
            content=script,
            content_type="application/javascript",
        )
        router.get("https://city.example/permit-fragment").respond(
            content=fragment, content_type="text/html"
        )
        with fetch.form_session():
            if requires_login:
                with pytest.raises(BlockedError) as gate:
                    fetch.browser(URL, validate=validate, validate_document=document)
                assert gate.value.reason == "login_required"
                assert raw.put.call_count == staging.insert.call_count == 2
                assert fragment not in bodies.values()
                return
            postback = router.post(URL).respond(html="<main>Search complete</main>")
            result = fetch.browser(URL, validate=validate, validate_document=document)
            assert b"Permit 42</span>" in result.body.read()
            fetch.post(URL, data={"query": "permits"}, validate=post_shape)
            latest = fetch.get(URL, validate=latest_shape)
            assert latest.body.read() == b"<main>Latest connector response</main>"
        assert postback.calls.last.request.headers["referer"] == URL
        assert postback.calls.last.request.headers["cookie"] == "session=fixture"
    records = [c.args[0] for c in staging.insert.call_args_list]
    assert [r.method for r in records] == [
        "GET",
        "GET",
        "GET",
        "BROWSER",
        "POST",
        "GET",
    ]
    assert hosts.send_slot.call_args_list == [call(HOST)] * 5
    assert [record.note for record in records] == [
        BROWSER_INTERNAL_GET_NOTE,
        BROWSER_INTERNAL_GET_NOTE,
        BROWSER_INTERNAL_GET_NOTE,
        "Rendered DOM snapshot",
        None,
        None,
    ]
    assert bodies[records[0].sha256] != bodies[records[-1].sha256]
    assert [bodies[r.sha256] for r in records[:3]] == [shell, script, fragment]
    replay = ReplayFetcher(records, bodies.__getitem__)
    try:
        assert replay.browser(URL, validate=validate).sha256 == result.sha256
        assert (
            replay.post(URL, data={"query": "permits"}, validate=post_shape).body.read()
            == b"<main>Search complete</main>"
        )
        assert replay.get(URL, validate=latest_shape).sha256 == latest.sha256
    finally:
        replay.close()


def test_verify_wrong_api_guess_obeys_unknown_page_robots(task, hosts, raw, staging):
    from test_discovery_verification import task as candidate

    from permits.core.models import Outcome
    from permits.discovery.verify import VerifyConnector

    task.source.platform = "discovery-verify"
    task.params = candidate(url=URL, platform_guess="ckan").params
    with open_fetcher(task, "1", hosts, raw, staging) as fetch, respx.mock() as router:
        policy = router.get("https://city.example/robots.txt").respond(
            text="User-agent: *\nDisallow: /permits\n"
        )
        result = VerifyConnector().run(task, fetch)
        assert result.outcome is Outcome.BLOCKED
        assert result.verification.reason == "robots"
        assert list(router.calls) == list(policy.calls)


@pytest.mark.parametrize(
    ("mirror_host", "ambiguous"),
    [("mirror.example", False), ("mirror.portal.opengov.com", True)],
)
def test_verify_published_api_redirect_keeps_its_policy(
    task, hosts, raw, staging, mirror_host, ambiguous
):
    from test_discovery_verification import META, METADATA, RECORDS
    from test_discovery_verification import task as candidate

    from permits.discovery.verify import VerifyConnector

    task.source.platform = "discovery-verify"
    task.params = candidate(platform_guess=None).params
    mirror = f"https://{mirror_host}/api/views/abcd-1234.json"
    with open_fetcher(task, "1", hosts, raw, staging) as fetch, respx.mock() as router:
        router.get(META).respond(302, headers={"Location": mirror})
        router.get(mirror).respond(json=METADATA)
        router.get(RECORDS, params={"$limit": 1}).respond(
            json=[{"permit_number": "P-001"}]
        )
        router.get(RECORDS, params={"$select": "count(*) AS total"}).respond(
            json=[{"total": "1"}]
        )
        if ambiguous:
            router.get(f"https://{mirror_host}/robots.txt").respond(
                text="User-agent: *\nDisallow: /\n"
            )
        result = VerifyConnector().run(task, fetch)
        exchanges = [call.request.url for call in router.calls]
        assert str(exchanges[1]) == mirror
    expected_hosts = [
        "data.example.gov",
        mirror_host,
        "data.example.gov",
        "data.example.gov",
    ]
    if ambiguous:
        assert result.verification.blocked and result.verification.reason == "robots"
        assert exchanges[-1].path == "/robots.txt"
        expected_hosts.append(mirror_host)
    else:
        assert result.verification.status == "verified"
        assert result.verification.reported_total == 1
        hosts.robots_cache.assert_not_called()
    assert [call.args[0] for call in hosts.send_slot.call_args_list] == expected_hosts
