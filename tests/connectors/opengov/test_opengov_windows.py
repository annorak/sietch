"""Synthetic public HTML contract examples, not recorded OpenGov portal evidence."""

import hashlib
from datetime import date, timedelta

import httpx
import pytest

from permits.connectors.registry import build_registry
from permits.core.models import Outcome
from permits.fetch.errors import BlockedError
from permits.worker.outcomes import from_fetch_error

ENTRY = "https://synthetic.example.gov/opengov/search"
CSV_URL = "https://synthetic.example.gov/opengov/export.csv"
HEADERS = ["Record Number", "Issued Date", "Permit Type"]
FORM = """<!doctype html><html><title>Synthetic Building Permits</title><body>
<p>Invented offline example. This is not a real portal recording.</p>
<form action="/opengov/results" method="get">
<input type="date" name="from_date"><input type="date" name="to_date">
<button type="submit">Search</button></form></body></html>"""
CSV = (
    b"Permit Type,Record Number,Issued Date,Synthetic Note\r\n"
    b"Building,SYNTHETIC-001,2020-01-03,invented fixture\r\n"
    b"Building,SYNTHETIC-002,2020-01-27,invented fixture\r\n"
)


def result_page(total="Showing 1-1 of 2", *, empty=False):
    row = (
        ""
        if empty
        else ("<tr><td>SYNTHETIC-001</td><td>2020-01-03</td><td>Building</td></tr>")
    )
    return (
        "<html><title>Synthetic permit search</title><body><p>"
        + total
        + "</p><table><tr><th>Record Number</th><th>Issued Date</th>"
        + "<th>Permit Type</th></tr>"
        + row
        + '</table><a href="/opengov/export.csv">Export CSV</a>'
        + '<a rel="next" href="/opengov/results?page=2">Next</a></body></html>'
    )


@pytest.fixture
def window_task(make_task):
    return make_task(
        "opengov",
        {
            "url": ENTRY,
            "entry_url": ENTRY,
            "date_fields": ["from_date", "to_date"],
            "table_headers": HEADERS,
            "modules": {"Building": {}},
            "max_results": 10,
        },
        kind="window",
        host="synthetic.example.gov",
        params={"module": "Building", "from": "2020-01-01", "to": "2020-01-31"},
    )


def handler_for(page, *, csv_body=CSV):
    def handle(request):
        assert request.method == "GET"
        if str(request.url) == ENTRY:
            return httpx.Response(200, html=FORM)
        if request.url.path == "/opengov/results":
            assert request.url.params.get("page") is None, "CSV must precede paging"
            assert request.url.params["from_date"] == "2020-01-01"
            assert request.url.params["to_date"] == "2020-01-31"
            return httpx.Response(200, html=page)
        if str(request.url) == CSV_URL:
            return httpx.Response(
                200, content=csv_body, headers={"Content-Type": "text/csv"}
            )
        pytest.fail(f"Unexpected synthetic request: {request.url}")

    return handle


@pytest.mark.connector_check("done")
@pytest.mark.connector_check("counts")
def test_synthetic_csv_is_archived_unchanged_and_preferred_over_next_page(
    window_task, open_portal
):
    with open_portal(window_task, handler_for(result_page())) as (
        fetch,
        raw,
        staging,
        calls,
    ):
        result = build_registry()["opengov"].run(window_task, fetch)
        assert result.outcome is Outcome.DONE
        assert result.saved_count == result.expected_count == 2
        assert result.month_counts == {"2020-01": 2}
        assert [call.request.url.path for call in calls] == [
            "/opengov/search",
            "/opengov/results",
            "/opengov/export.csv",
        ]
        records = [call.args[0] for call in staging.insert.call_args_list]
        assert raw.put.call_count == len(records) == 3
        exported = records[-1]
        assert exported.url == exported.final_url == CSV_URL
        assert exported.method == "GET"
        assert exported.sha256 == hashlib.sha256(CSV).hexdigest()
        assert exported.bytes == len(CSV)
        assert exported.task_id == window_task.task_id
        assert exported.connector == "opengov"
        assert (
            exported.s3_key
            == "raw/sha256/" + exported.sha256[:2] + "/" + exported.sha256
        )


@pytest.mark.connector_check("counts")
def test_synthetic_truncated_export_cannot_satisfy_publisher_total(
    window_task, open_portal
):
    truncated = CSV.rsplit(b"Building,SYNTHETIC-002", 1)[0]
    with open_portal(window_task, handler_for(result_page(), csv_body=truncated)) as (
        fetch,
        _,
        _,
        _,
    ):
        result = build_registry()["opengov"].run(window_task, fetch)
    assert result.outcome in {Outcome.RETRY, Outcome.BROKEN}
    assert result.note


def test_synthetic_negative_publisher_count_is_not_reinterpreted_as_positive(
    window_task, open_portal
):
    with open_portal(window_task, handler_for(result_page("-1 records"))) as (
        fetch,
        _,
        _,
        calls,
    ):
        result = build_registry()["opengov"].run(window_task, fetch)
        assert result.outcome is Outcome.BROKEN
        assert result.note
        assert len(calls) == 2


@pytest.mark.connector_check("login")
@pytest.mark.parametrize(
    "login",
    [
        '<html><form><input type="password" name="password"></form></html>',
        "<html><p>Sign in to search.</p></html>",
    ],
)
def test_synthetic_login_at_search_is_blocked_before_archival(
    window_task, open_portal, login
):
    with open_portal(window_task, handler_for(login)) as (fetch, raw, staging, calls):
        try:
            result = build_registry()["opengov"].run(window_task, fetch)
        except BlockedError as error:
            result = from_fetch_error(error)
        assert result.outcome is Outcome.BLOCKED
        assert len(calls) == 2
        assert raw.put.call_count == staging.insert.call_count == 1


def test_staff_login_notice_does_not_hide_public_permit_results(
    window_task, open_portal
):
    page = result_page().replace(
        "<body>", "<body><header>Staff: sign in to continue.</header>"
    )
    with open_portal(window_task, handler_for(page)) as (fetch, *_):
        result = build_registry()["opengov"].run(window_task, fetch)
    assert result.outcome is Outcome.DONE
    assert result.saved_count == 2


def test_public_search_never_submits_a_password_control(window_task, open_portal):
    serve = handler_for(result_page())

    def handle(request):
        if str(request.url) == ENTRY:
            widget = '<input name="staff_pass" type="password" value="fixture-only">'
            return httpx.Response(200, html=FORM.replace("</form>", widget + "</form>"))
        assert "staff_pass" not in request.url.params
        return serve(request)

    with open_portal(window_task, handle) as (fetch, *_):
        result = build_registry()["opengov"].run(window_task, fetch)
    assert result.outcome is Outcome.DONE


@pytest.mark.connector_check("split")
@pytest.mark.connector_check("split_coverage")
def test_synthetic_over_cap_count_splits_before_export(window_task, open_portal):
    with open_portal(window_task, handler_for(result_page("Showing 1-1 of 11"))) as (
        fetch,
        _,
        _,
        calls,
    ):
        result = build_registry()["opengov"].run(window_task, fetch)
        assert result.outcome is Outcome.SPLIT
        assert result.expected_count == 11
        assert len(calls) == 2
    left, right = result.next_tasks
    assert left.params["from"] == "2020-01-01"
    assert right.params["to"] == "2020-01-31"
    assert date.fromisoformat(left.params["to"]) + timedelta(
        days=1
    ) == date.fromisoformat(right.params["from"])
    assert left.params["module"] == right.params["module"] == "Building"
    assert left.host == right.host == window_task.host


@pytest.mark.connector_check("done")
def test_synthetic_explicit_empty_result_needs_no_export(window_task, open_portal):
    with open_portal(
        window_task, handler_for(result_page("0 records. No records found", empty=True))
    ) as (fetch, _, _, calls):
        result = build_registry()["opengov"].run(window_task, fetch)
        assert result.outcome is Outcome.DONE
        assert result.saved_count == result.expected_count == 0
        assert result.month_counts == {}
        assert len(calls) == 2


@pytest.mark.connector_check("missing_fields")
def test_synthetic_export_without_issue_date_is_rejected_before_archival(
    window_task, open_portal
):
    invalid = b"Record Number,Permit Type\nSYNTHETIC-001,Building\n"
    with open_portal(window_task, handler_for(result_page(), csv_body=invalid)) as (
        fetch,
        raw,
        staging,
        calls,
    ):
        result = build_registry()["opengov"].run(window_task, fetch)
        assert result.outcome is Outcome.BROKEN
        assert result.note
        assert len(calls) == 3
        assert raw.put.call_count == staging.insert.call_count == 2
