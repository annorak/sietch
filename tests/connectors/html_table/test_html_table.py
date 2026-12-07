"""Offline HTML fixtures archived through the real Fetcher."""

from dataclasses import replace
from hashlib import sha256

import httpx
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import ValidationError

from permits.connectors import html_table
from permits.core.models import Outcome
from permits.fetch.errors import (
    BlockedError,
    GoneError,
    RateLimitedError,
    ShapeError,
    TemporaryError,
)
from permits.worker.outcomes import from_fetch_error

URL = "https://portal.test/permits"
CONFIG = {
    "url": URL,
    "table_selector": "#permits",
    "required_headers": ["Permit", "Issued"],
}


def page(numbers=(1,), following=None, *, header="Permit", extra=""):
    rows = "".join(
        f"<tr><td>P-{number}</td><td>2020-01-01</td></tr>" for number in numbers
    )
    link = f'<a rel="next" href="{following}">Next</a>' if following else ""
    return (
        f'<html><h1>City of Example</h1><table id="permits"><thead><tr><th>{header}</th><th>Issued</th></tr></thead><tbody>{rows}</tbody></table>{link}{extra}</html>'
    ).encode()


def response(body):
    return httpx.Response(
        200, content=body, headers={"Content-Type": "text/html; charset=utf-8"}
    )


@pytest.fixture
def task(make_task):
    return make_task(
        "html_table", CONFIG, kind="page", params={"url": URL, "visited": []}
    )


@pytest.mark.connector_check("done")
@pytest.mark.connector_check("counts")
def test_archives_whole_page_counts_data_rows_and_preserves_provenance(
    task, open_portal
):
    body = page((1, 2)).replace(
        b"<html>",
        b'<html><header><form action="/staff/login">'
        b'<input type="password" name="password"></form></header>',
    )
    task = replace(
        task, expected_count=2, source=replace(task.source, reported_total=999)
    )
    with open_portal(task, lambda _: response(body)) as (fetch, raw, staging, calls):
        result = html_table.run(task, fetch)
        raw.put.call_args.args[0].seek(0)
        assert raw.put.call_args.args[0].read() == body
    assert result.outcome is Outcome.DONE
    assert result.saved_count == result.expected_count == 2
    assert not result.next_tasks
    assert len(calls) == raw.put.call_count == staging.insert.call_count == 1
    record = staging.insert.call_args.args[0]
    assert record.sha256 == sha256(body).hexdigest()
    assert record.bytes == len(body)
    assert (
        record.connector == "html_table"
        and record.connector_version == html_table.version
    )
    assert record.task_id == task.task_id and record.task_params == task.params


@pytest.mark.connector_check("split")
def test_pagination_schedules_one_child_with_page_local_count(task, open_portal):
    # Appendix B.1 permits pagination or SPLIT; a page owns only its own rows.
    with open_portal(task, lambda _: response(page((1, 2), "?page=2"))) as (fetch, *_):
        result = html_table.run(task, fetch)
    assert result.outcome is Outcome.DONE and result.saved_count == 2
    assert result.expected_count is None
    (child,) = result.next_tasks
    assert html_table.plan(task.source)[0].scope == "source"
    assert child.scope == "item"
    assert (
        child.kind == "page"
        and child.host == "portal.test"
        and child.expected_count is None
    )
    assert child.params == {
        "url": URL + "?page=2",
        "visited": [URL],
        "headers": ["Permit", "Issued"],
    }


@pytest.mark.connector_check("split_coverage")
def test_generated_pagination_chains_cover_every_page_and_row_once(task, open_portal):
    @settings(max_examples=20, deadline=None, derandomize=True)
    @given(st.lists(st.integers(min_value=1, max_value=5), min_size=1, max_size=8))
    def check(counts):
        current = task
        fetched_urls = []
        saved_rows = 0
        for index, count in enumerate(counts):
            following = f"?page={index + 2}" if index + 1 < len(counts) else None
            body = page(tuple(range(index * 10, index * 10 + count)), following)
            with open_portal(current, lambda _, body=body: response(body)) as (
                fetch,
                raw,
                staging,
                calls,
            ):
                result = html_table.run(current, fetch)
            assert result.outcome is Outcome.DONE and result.saved_count == count
            assert raw.put.call_count == staging.insert.call_count == 1
            fetched_urls.append(str(calls[0].request.url))
            saved_rows += result.saved_count
            if following:
                (child,) = result.next_tasks
                current = replace(
                    current,
                    params=child.params,
                    kind=child.kind,
                    expected_count=child.expected_count,
                )
            else:
                assert not result.next_tasks
        assert saved_rows == sum(counts)
        assert fetched_urls == [URL] + [
            f"{URL}?page={index}" for index in range(2, len(counts) + 1)
        ]
        assert len(set(fetched_urls)) == len(counts)

    check()


@pytest.mark.parametrize(
    "status,body,error,outcome,key",
    [
        pytest.param(
            429,
            b"",
            RateLimitedError,
            Outcome.RETRY,
            "rate_limit",
            marks=pytest.mark.connector_check("rate_limit"),
        ),
        pytest.param(
            503,
            b"",
            RateLimitedError,
            Outcome.RETRY,
            "unavailable",
            marks=pytest.mark.connector_check("unavailable"),
        ),
        pytest.param(
            404,
            b"",
            GoneError,
            Outcome.GONE,
            "gone",
            marks=pytest.mark.connector_check("gone"),
        ),
        pytest.param(
            200,
            b'<form><input type="password"></form>',
            BlockedError,
            Outcome.BLOCKED,
            "login",
            marks=pytest.mark.connector_check("login"),
        ),
        pytest.param(
            200,
            b'<script src="https://www.google.com/recaptcha/api.js"></script>',
            BlockedError,
            Outcome.BLOCKED,
            "captcha",
            marks=pytest.mark.connector_check("captcha"),
        ),
        pytest.param(
            200,
            b"<html><h1>Service unavailable</h1></html>",
            TemporaryError,
            Outcome.RETRY,
            "fake_success",
            marks=pytest.mark.connector_check("fake_success"),
        ),
        pytest.param(
            200,
            b"<html><table><tr><td>Not permits</td></tr></table></html>",
            ShapeError,
            Outcome.BROKEN,
            "missing_fields",
            marks=pytest.mark.connector_check("missing_fields"),
        ),
    ],
)
@pytest.mark.parametrize("operation", ["run", "probe"])
def test_faults_never_save_invalid_pages(
    task, open_portal, status, body, error, outcome, key, operation
):
    with (
        open_portal(
            task,
            lambda _: httpx.Response(
                status,
                content=body,
                headers={"Content-Type": "text/html", "Retry-After": "60"},
            ),
        ) as (fetch, raw, staging, _),
        pytest.raises(error) as caught,
    ):
        if operation == "run":
            html_table.run(task, fetch)
        else:
            html_table.probe_configured(html_table.HtmlTableConfig(**CONFIG), fetch)
    result = from_fetch_error(caught.value)
    assert result.outcome is outcome and result.note
    if key in {"rate_limit", "unavailable"}:
        assert result.retry_after_s == 60
    assert raw.put.call_count == staging.insert.call_count == 0


@pytest.mark.parametrize(
    "body",
    [
        page((), extra=""),
        page((1,), header="Status"),
        page((1,)).replace(b"<td>P-1</td>", b'<td colspan="2">No results</td>'),
        page((1,)).replace(b"<td>2020-01-01</td>", b""),
        page((1,)) + page((2,)),
    ],
)
def test_ambiguous_shape_never_claims_done(task, open_portal, body):
    with (
        open_portal(task, lambda _: response(body)) as (fetch, raw, staging, _),
        pytest.raises(ShapeError),
    ):
        html_table.run(task, fetch)
    assert raw.put.call_count == staging.insert.call_count == 0


def test_explicit_empty_table_is_zero_rows(task, open_portal):
    task = replace(
        task, source=replace(task.source, config={**CONFIG, "empty_selector": ".empty"})
    )
    with open_portal(
        task, lambda _: response(page((), extra='<p class="empty">No permits</p>'))
    ) as (fetch, *_):
        result = html_table.run(task, fetch)
    assert result.outcome is Outcome.DONE and result.saved_count == 0


@pytest.mark.parametrize(
    "following", [URL, "#top", "https://other.test/permits", "javascript:next()"]
)
def test_bad_pagination_fails_visibly(task, open_portal, following):
    with (
        open_portal(task, lambda _: response(page(following=following))) as (
            fetch,
            *_,
        ),
        pytest.raises(ShapeError),
    ):
        html_table.run(task, fetch)


def test_cycle_and_page_limit_stop_continuation(task, open_portal):
    task = replace(task, params={"url": URL + "?page=2", "visited": [URL]})
    with (
        open_portal(task, lambda _: response(page(following=URL))) as (fetch, *_),
        pytest.raises(ShapeError, match="repeats"),
    ):
        html_table.run(task, fetch)
    task = replace(
        task,
        source=replace(task.source, config={**CONFIG, "max_pages": 1}),
        params={"url": URL, "visited": []},
    )
    with (
        open_portal(task, lambda _: response(page(following="?page=2"))) as (
            fetch,
            *_,
        ),
        pytest.raises(ShapeError, match="max_pages"),
    ):
        html_table.run(task, fetch)


def test_changed_headers_and_mismatched_count_fail(task, open_portal):
    for changed in [
        replace(task, expected_count=2),
        replace(task, params={**task.params, "headers": ["Permit", "Type"]}),
    ]:
        with (
            open_portal(changed, lambda _: response(page())) as (fetch, *_),
            pytest.raises(ShapeError),
        ):
            html_table.run(changed, fetch)


def test_configured_probe_and_plan_do_not_guess_record_totals(task, open_portal):
    with open_portal(task, lambda _: response(page((1, 2)))) as (fetch, *_):
        probe = html_table.probe_configured(html_table.HtmlTableConfig(**CONFIG), fetch)
    assert (
        probe.ok
        and probe.issuer_hint == "City of Example"
        and probe.reported_total is None
    )
    assert probe.config["required_headers"] == ["Permit", "Issued"]
    (spec,) = html_table.plan(task.source)
    assert (
        spec.kind == "page"
        and spec.params == task.params
        and spec.expected_count is None
    )


@pytest.mark.parametrize(
    "attribute, publisher",
    [
        ('property="og:site_name"', "US EPA"),
        ('name="publisher"', "Bureau of Reclamation, Lower Colorado Region"),
    ],
)
def test_listing_with_publisher_in_site_metadata(
    task, open_portal, attribute, publisher
):
    body = (
        page()
        .replace(b"City of Example", b"Permit decisions")
        .replace(
            b"<html>",
            f'<html><head><meta {attribute} content="{publisher}"></head>'.encode(),
        )
    )
    with open_portal(task, lambda _: response(body)) as (fetch, *_):
        probe = html_table.probe_configured(html_table.HtmlTableConfig(**CONFIG), fetch)
    assert probe.issuer_hint == publisher


@pytest.mark.parametrize(
    "changes",
    [
        {"max_pages": 0},
        {"required_headers": [" "]},
        {"required_headers": ["Permit", " permit "]},
        {"table_selector": "["},
        {"next_selector": ""},
        {"url": "javascript:bad()"},
        {"unknown": True},
    ],
)
def test_config_rejects_invalid_declarations(changes):
    with pytest.raises(ValidationError):
        html_table.HtmlTableConfig(**{**CONFIG, **changes})


@pytest.mark.parametrize("operation", ["run", "probe"])
@pytest.mark.parametrize(
    "target", ["https://other.test/permits", "http://portal.test/permits"]
)
def test_terminal_redirect_cannot_leave_source_origin(
    task, open_portal, target, operation
):
    def handler(request):
        return (
            httpx.Response(302, headers={"Location": target})
            if str(request.url) == URL
            else response(page())
        )

    with (
        open_portal(task, handler) as (fetch, *_),
        pytest.raises(ShapeError, match="origin"),
    ):
        if operation == "run":
            html_table.run(task, fetch)
        else:
            html_table.probe_configured(html_table.HtmlTableConfig(**CONFIG), fetch)


def test_probe_uses_publisher_title_with_generic_heading_and_preserves_reviewed_headers(
    task, open_portal
):
    body = page().replace(
        b"<h1>City of Example</h1>",
        b"<title>City of Example</title><h1>Search results</h1>",
    )
    config = html_table.HtmlTableConfig(**{**CONFIG, "required_headers": ["permit"]})
    with open_portal(task, lambda _: response(body)) as (fetch, *_):
        probe = html_table.probe_configured(config, fetch)
    assert probe.issuer_hint == "City of Example"
    assert probe.config["required_headers"] == ["permit"]


@pytest.mark.parametrize(
    "footer",
    [
        b"<tfoot><tr><td>Total</td><td>2</td></tr></tfoot>",
        b"<tfoot><tr><th>Total</th><th>2</th></tr></tfoot>",
    ],
)
def test_footer_totals_are_not_permits_or_column_headers(task, open_portal, footer):
    body = page((1, 2)).replace(b"</table>", footer + b"</table>")
    with open_portal(task, lambda _: response(body)) as (fetch, raw, staging, _):
        result = html_table.run(task, fetch)
    assert result.outcome is Outcome.DONE and result.saved_count == 2
    assert raw.put.call_count == staging.insert.call_count == 1


def test_redirect_is_one_page_and_relative_next_uses_final_document_url(
    task, open_portal
):
    final = "https://portal.test/archive/index.html"
    following = "https://portal.test/archive/page2.html"
    task = replace(task, source=replace(task.source, config={**CONFIG, "max_pages": 2}))

    def first(request):
        if str(request.url) == URL:
            return httpx.Response(302, headers={"Location": final})
        assert str(request.url) == final
        return response(page((1, 2), "page2.html"))

    with open_portal(task, first) as (fetch, raw, staging, calls):
        result = html_table.run(task, fetch)
    assert result.outcome is Outcome.DONE and result.saved_count == 2
    assert len(calls) == 2 and raw.put.call_count == staging.insert.call_count == 1
    (child,) = result.next_tasks
    assert child.params["url"] == following
    assert child.params["visited"] == [final]
    current = replace(task, params=child.params, kind=child.kind)
    with open_portal(current, lambda _: response(page((3,)))) as (
        fetch,
        raw,
        staging,
        calls,
    ):
        terminal = html_table.run(current, fetch)
    assert str(calls[0].request.url) == following
    assert terminal.outcome is Outcome.DONE and terminal.saved_count == 1
    assert not terminal.next_tasks
    assert raw.put.call_count == staging.insert.call_count == 1
