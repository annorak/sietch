"""Offline contract tests; synthetic responses use observed ACA control names."""

import io
from datetime import date
from itertools import pairwise
from unittest.mock import MagicMock as Mock

import httpx
import pytest
from hypothesis import given
from hypothesis import strategies as st

from permits.connectors.accela import Page, Portal, probe
from permits.connectors.accela_html import _rows
from permits.connectors.window import Window
from permits.core.models import Outcome
from permits.fetch.errors import BlockedError, ShapeError, TemporaryError

URL = "https://aca-prod.accela.com/EXAMPLE/Cap/CapHome.aspx?module=Building"
SEARCH = """<html><form action="CapHome.aspx?module=Building">
<input name="__VIEWSTATE" value="fixture-state">
<input name="ctl00$PlaceHolderMain$generalSearchForm$txtGSStartDate">
<input name="ctl00$PlaceHolderMain$generalSearchForm$txtGSEndDate">
<a href='javascript:WebForm_DoPostBackWithOptions(new WebForm_PostBackOptions("ctl00$PlaceHolderMain$btnNewSearch", "", true, "", "", false, true))'>Search</a>
</form></html>"""
WINDOW = Window(date(2020, 1, 1), date(2020, 1, 31))


def fetching(*responses):
    fetch = Mock()
    bodies = iter(responses)

    def request(url, **kwargs):
        kwargs["validate"](io.BytesIO(next(bodies).encode()))

    fetch.get.side_effect = request
    fetch.post.side_effect = request
    return fetch


def test_actual_search_control_and_postback_shape():
    fetch = fetching(
        SEARCH,
        '<html>Total records: 1<a href="export.csv">Export CSV</a></html>',
        "Record Number,Date,Address\nFAKE-1,01/10/2020,123 Example Street\n",
    )
    portal = Portal(URL, 1000)
    assert portal.count(fetch, WINDOW) == 1
    fields = fetch.post.call_args.kwargs["data"]
    assert fields["__VIEWSTATE"] == "fixture-state"
    assert fields["__EVENTTARGET"] == "ctl00$PlaceHolderMain$btnNewSearch"
    assert (
        fields["ctl00$PlaceHolderMain$generalSearchForm$txtGSStartDate"] == "01/01/2020"
    )
    assert portal.export(fetch, WINDOW) == {"2020-01": 1}
    assert fetch.get.call_count == 2


def test_staff_form_is_not_part_of_the_public_search_postback():
    staff = """<form action="/staff/login">
        <input type="hidden" name="__VIEWSTATE" value="staff-state">
        <input name="staff_account"><input name="staff_password" type="password">
        </form>"""
    fetch = fetching(
        SEARCH.replace("</html>", staff + "</html>"), "<html>No records found</html>"
    )
    assert Portal(URL, 1000).count(fetch, WINDOW) == 0
    assert fetch.post.call_args.args == (URL,)
    assert "staff_account" not in fetch.post.call_args.kwargs["data"]
    assert "staff_password" not in fetch.post.call_args.kwargs["data"]


def test_probe_checks_search_login_even_when_landing_is_public(make_task, open_portal):
    home = "<html><script>var x = [['URL','/EXAMPLE/Cap/CapHome.aspx?module=Building']]</script></html>"
    bodies = iter([home, '<html><form><input type="password" name="pw"></form></html>'])
    url = URL.split("/Cap/")[0]
    task = make_task("accela", {}, kind="probe", host="aca-prod.accela.com")
    with open_portal(task, lambda _: httpx.Response(200, html=next(bodies))) as (
        fetch,
        raw,
        *_,
    ):
        result = probe(url, fetch)
        assert raw.put.call_count == 1
    assert not result.ok
    assert result.access == "login_required"
    assert "Building" in result.config["modules"]


def test_module_navigation_from_actual_script_shape():
    page = Page(
        "<html><script>var x = [['URL','/EXAMPLE/Cap/CapHome.aspx?module=Building']]</script></html>"
    )
    assert page.links == [("/EXAMPLE/Cap/CapHome.aspx?module=Building", "module")]


@pytest.mark.parametrize(
    "row", [["A", "02/01/2020"], ["A", "bad-date"], ["", "01/01/2020"]]
)
def test_invalid_record_cannot_complete(row):
    with pytest.raises(ShapeError):
        _rows(["Record Number", "Date"], [row], WINDOW, set())


def test_duplicate_across_pages_is_rejected():
    seen = set()
    _rows(["Record Number", "Date"], [["A", "01/01/2020"]], WINDOW, seen)
    with pytest.raises(ShapeError, match="duplicate"):
        _rows(["Record Number", "Date"], [["A", "01/01/2020"]], WINDOW, seen)


def test_ambiguous_count_is_not_zero():
    with pytest.raises(ShapeError, match="count"):
        Portal(URL, 1000).count(
            fetching(SEARCH, "<html>Unexpected maintenance page</html>"), WINDOW
        )


def test_empty_has_explicit_evidence():
    portal = Portal(URL, 1000)
    fetch = fetching(SEARCH, "<html>No records found</html>")
    assert portal.count(fetch, WINDOW) == 0
    assert portal.export(fetch, WINDOW) == {}


def test_login_page_raises_blocked(make_task, open_portal):
    from permits.connectors.accela_html import _search_page

    task = make_task("accela", {}, kind="probe", host="aca-prod.accela.com")
    login = '<html><form><input name="pw" type="password"></form></html>'
    with open_portal(task, lambda _: httpx.Response(200, html=login)) as (
        fetch,
        raw,
        *_,
    ):
        with pytest.raises(BlockedError) as blocked:
            _search_page(fetch, URL)
        assert blocked.value.access == "login_required"
        raw.put.assert_not_called()


@pytest.mark.connector_check("done")
@pytest.mark.connector_check("counts")
def test_run_reconciles_counts(task):
    from permits.connectors.accela import run

    fetch = fetching(
        SEARCH,
        '<html>Showing 1-1 of 1<a href="export.csv">Download results</a></html>',
        "Record Number,Date,Address\nFAKE-1,01/01/2020,123 Example Street\n",
    )
    result = run(task, fetch)
    assert result.outcome == Outcome.DONE
    assert result.saved_count == result.expected_count == 1
    assert result.month_counts == {"2020-01": 1}


@pytest.mark.connector_check("counts")
def test_run_count_mismatch_retries(task):
    from permits.connectors.accela import run

    fetch = fetching(
        SEARCH,
        '<html>Showing 1-1 of 2<a href="export.csv">Download results</a></html>',
        "Record Number,Date\nFAKE-1,01/01/2020\n",
    )
    result = run(task, fetch)
    assert result.outcome == Outcome.RETRY
    assert result.saved_count == 1 and result.expected_count == 2


@pytest.mark.connector_check("split")
@pytest.mark.connector_check("split_coverage")
def test_run_split_retains_module_and_exact_coverage(task):
    from permits.connectors.accela import run

    result = run(task, fetching(SEARCH, "<html>Showing 1-10 of 11</html>"))
    assert result.outcome == Outcome.SPLIT
    assert [child.params for child in result.next_tasks] == [
        {"module": "Building", "from": "2020-01-01", "to": "2020-01-01"},
        {"module": "Building", "from": "2020-01-02", "to": "2020-01-02"},
    ]
    assert all(child.host == task.host for child in result.next_tasks)


@pytest.mark.connector_check("missing_fields")
@pytest.mark.connector_check("fake_success")
def test_missing_grid_schema_is_broken(task):
    from permits.connectors.accela import run
    from permits.worker.outcomes import from_fetch_error

    with pytest.raises(ShapeError) as caught:
        run(
            task,
            fetching(
                SEARCH,
                '<html>Showing 1-1 of 1<a href="export.csv">Download results</a></html>',
                "Wrong,Columns\nA,B\n",
            ),
        )
    assert from_fetch_error(caught.value).outcome == Outcome.BROKEN


@pytest.mark.parametrize(
    "error,outcome",
    [
        pytest.param("rate", "retry", marks=pytest.mark.connector_check("rate_limit")),
        pytest.param(
            "unavailable", "retry", marks=pytest.mark.connector_check("unavailable")
        ),
        pytest.param("login", "blocked", marks=pytest.mark.connector_check("login")),
        pytest.param(
            "captcha", "blocked", marks=pytest.mark.connector_check("captcha")
        ),
        pytest.param("gone", "gone", marks=pytest.mark.connector_check("gone")),
    ],
)
def test_fetch_failure_propagates_to_worker(task, error, outcome):
    from permits.connectors.accela import run
    from permits.fetch.errors import GoneError, RateLimitedError
    from permits.worker.outcomes import from_fetch_error

    errors = {
        "rate": RateLimitedError("HTTP 429"),
        "unavailable": TemporaryError("HTTP 503"),
        "login": BlockedError("login required"),
        "captcha": BlockedError("captcha"),
        "gone": GoneError("HTTP 404"),
    }
    fetch = Mock()
    fetch.get.side_effect = errors[error]
    with pytest.raises(type(errors[error])) as caught:
        run(task, fetch)
    result = from_fetch_error(caught.value)
    assert result.outcome.value == outcome and result.note


def test_nested_aca_grid_ignores_caption_and_pager_tables():
    page = Page("""<html><table id="ctl00_PlaceHolderMain_dgvPermitList_gdvPermitList">
<tr><td><table><tr><td>Showing 1-1 of 1</td></tr></table></td></tr>
<tr><th>Date</th><th>Record Number</th></tr>
<tr><td><span>01/01/2020</span></td><td><a href="CapDetail.aspx">FAKE-1</a></td></tr>
<tr><td><table><tr><td>Next</td></tr></table></td></tr>
</table></html>""")
    assert page.rows[1:3] == [["Date", "Record Number"], ["01/01/2020", "FAKE-1"]]


def test_pagination_replays_latest_form_state(task):
    from permits.connectors.accela import run

    first = """<html><form><input name="__VIEWSTATE" value="page-one">
Showing 1-1 of 2<table><tr><th>Record Number</th><th>Date</th></tr>
<tr><td>FAKE-1</td><td>01/01/2020</td></tr></table>
<a href="javascript:__doPostBack('pager','2')">Next &gt;</a></form></html>"""
    last = """<html>Showing 2-2 of 2<table><tr><th>Record Number</th><th>Date</th></tr>
<tr><td>FAKE-2</td><td>01/02/2020</td></tr></table></html>"""
    fetch = fetching(SEARCH, first, last)
    result = run(task, fetch)
    assert result.outcome == Outcome.DONE and result.saved_count == 2
    assert fetch.post.call_args.kwargs["data"]["__VIEWSTATE"] == "page-one"
    assert fetch.post.call_args.kwargs["data"]["__EVENTARGUMENT"] == "2"


def test_monthly_plan_clamps_cutoff_and_keeps_shared_host(source, monkeypatch):
    from dataclasses import replace
    from types import SimpleNamespace

    from permits.connectors import accela

    monkeypatch.setattr(
        accela,
        "load_settings",
        lambda: SimpleNamespace(backfill_as_of=date(2020, 3, 3)),
    )
    source = replace(
        source,
        date_from=date(2020, 1, 15),
        date_to=None,
        config={
            "modules": {
                "Building": URL,
                "Planning": URL.replace("Building", "Planning"),
            }
        },
    )
    tasks = accela.plan(source)
    assert all(spec.scope == "item" for spec in tasks)
    assert len(tasks) == 6
    assert [(t.params["from"], t.params["to"]) for t in tasks[:3]] == [
        ("2020-01-15", "2020-01-31"),
        ("2020-02-01", "2020-02-29"),
        ("2020-03-01", "2020-03-03"),
    ]
    assert {t.host for t in tasks} == {"aca-prod.accela.com"}


def test_export_postback_html_then_handler_csv():
    first = "<html>Showing 1-1 of 1<a href=\"javascript:__doPostBack('export4btnExport','')\">Download results</a></html>"
    fetch = fetching(
        SEARCH,
        first,
        '<html><input name="__VIEWSTATE" value="export"><iframe id="iframeExport"></iframe></html>',
        "Record Number,Date\nFAKE-1,01/01/2020\n",
    )
    portal = Portal(URL, 1000)
    portal.count(fetch, WINDOW)
    assert portal.export(fetch, WINDOW) == {"2020-01": 1}
    assert (
        fetch.get.call_args.args[0]
        == "https://aca-prod.accela.com/EXAMPLE/Export2CSV.ashx?flag=0"
    )


def test_detail_only_for_missing_required_fields(task):
    page = Page('<html><a href="CapDetail.aspx?capID1=FAKE">FAKE-1</a></html>')
    fetch = fetching()
    portal = Portal(URL, 1000, ("Record Type",))
    portal.page, portal.total = page, 1
    portal.require_details(["Record Number", "Record Type"], [["FAKE-1", ""]])
    tasks = portal.detail_tasks(fetch, task, WINDOW)
    assert len(tasks) == 1 and tasks[0].kind == "detail"
    assert tasks[0].params["required_fields"] == ["Record Type"]
    fetch.get.assert_not_called()
    portal = Portal(URL, 1000, ("Record Type",))
    portal.require_details(["Record Number", "Record Type"], [["FAKE-1", "Reroof"]])
    assert portal.detail_tasks(fetch, task, WINDOW) == []


def test_detail_identity_mismatch_fails(task):
    from dataclasses import replace

    from permits.connectors.accela import run

    task = replace(
        task,
        kind="detail",
        params={
            "url": "http://portal.test/Cap/CapDetail.aspx",
            "record_number": "FAKE-1",
            "required_fields": ["Status"],
        },
    )
    fetch = fetching(
        '<html><span id="ctl00_PlaceHolderMain_lblPermitNumber">WRONG</span></html>'
    )
    with pytest.raises(ShapeError, match="identity"):
        run(task, fetch)


def evidence_page(end, content, start=""):
    return (
        SEARCH.replace(
            'name="ctl00$PlaceHolderMain$generalSearchForm$txtGSStartDate">',
            f'name="ctl00$PlaceHolderMain$generalSearchForm$txtGSStartDate" value="{start}">',
        )
        .replace(
            'name="ctl00$PlaceHolderMain$generalSearchForm$txtGSEndDate">',
            f'name="ctl00$PlaceHolderMain$generalSearchForm$txtGSEndDate" value="{end}">',
        )
        .replace("</form>", content + "</form>")
    )


@pytest.mark.parametrize("sorted_count", ["Showing 1-1 of 1 ", ""])
def test_earliest_requires_empty_preceding_range_and_preserved_bounds(
    monkeypatch, sorted_count
):
    from types import SimpleNamespace

    from permits.connectors import accela

    monkeypatch.setattr(
        accela,
        "load_settings",
        lambda: SimpleNamespace(backfill_as_of=date(2020, 1, 31)),
    )
    rows = "<table><tr><th>Date</th><th>Record Number</th></tr><tr><td>01/10/2020</td><td>FAKE-1</td></tr></table>"
    result = evidence_page(
        "01/31/2020",
        "Showing 1-1 of 1<a href=\"javascript:__doPostBack('date','')\">Date</a>"
        + rows,
    )
    sorted_page = evidence_page("01/31/2020", sorted_count + rows)
    fetch = fetching(
        result, sorted_page, evidence_page("01/09/2020", "No records found")
    )
    assert accela._earliest(fetch, URL, Page(SEARCH)) == date(2020, 1, 10)
    assert (
        fetch.post.call_args.kwargs["data"][
            "ctl00$PlaceHolderMain$generalSearchForm$txtGSStartDate"
        ]
        == ""
    )
    assert (
        fetch.post.call_args.kwargs["data"][
            "ctl00$PlaceHolderMain$generalSearchForm$txtGSEndDate"
        ]
        == "01/09/2020"
    )


def test_earliest_rejects_portal_default_lower_bound(monkeypatch):
    from types import SimpleNamespace

    from permits.connectors import accela

    monkeypatch.setattr(
        accela,
        "load_settings",
        lambda: SimpleNamespace(backfill_as_of=date(2020, 1, 31)),
    )
    fetch = fetching(evidence_page("01/31/2020", "No records found", "01/01/2020"))
    with pytest.raises(ShapeError, match="changed the open lower bound"):
        accela._earliest(fetch, URL, Page(SEARCH))


def test_earliest_rejects_clamping_during_newest_first_fallback(monkeypatch):
    from types import SimpleNamespace

    from permits.connectors import accela

    monkeypatch.setattr(
        accela,
        "load_settings",
        lambda: SimpleNamespace(backfill_as_of=date(2020, 1, 31)),
    )
    result = evidence_page(
        "01/31/2020",
        "Showing 1-1 of 2<a href=\"javascript:__doPostBack('date','')\">Date</a><table><tr><th>Date</th><th>Record Number</th></tr><tr><td>01/10/2020</td><td>FAKE-1</td></tr></table>",
    )
    fetch = fetching(
        result,
        result,
        evidence_page(
            "01/09/2020",
            "Showing 1-1 of 1<table><tr><th>Date</th><th>Record Number</th></tr><tr><td>01/09/2020</td><td>FAKE-0</td></tr></table>",
        ),
        evidence_page("01/08/2020", "No records found", "01/01/2020"),
    )
    with pytest.raises(ShapeError, match="changed the open lower bound"):
        accela._earliest(fetch, URL, Page(SEARCH))


def test_hosted_landing_is_replaced_with_public_search_and_publisher_hint():
    html = SEARCH.replace(
        "<html>",
        "<html><h1>City of Example</h1><script>var x=[['URL','/EXAMPLE/Cap/CapHome.aspx?module=Building']]</script>",
    )
    fetch = fetching(html, html, "<html>No records found</html>")
    result = probe("https://aca.accela.com/EXAMPLE/Default.aspx", fetch)
    assert result.ok and result.issuer_hint == "City of Example"
    assert result.earliest_date is None and result.config["coverage_notes"]
    assert (
        fetch.get.call_args_list[0].args[0]
        == "https://aca.accela.com/EXAMPLE/Cap/CapHome.aspx"
    )
    assert "Building" in result.config["permit_type_evidence"]


def test_explicit_js_shell_requests_browser_hydration_only():
    from permits.connectors.accela_html import _search_page
    from permits.fetch.errors import BrowserRequired

    fetch = fetching("<html>Please enable JavaScript</html>")
    fetch.browser.side_effect = BrowserRequired("Needs browser lane")
    with pytest.raises(BrowserRequired):
        _search_page(fetch, URL)
    fetch.browser.assert_called_once()
    fetch = fetching("<html>Maintenance page</html>")
    with pytest.raises(ShapeError):
        _search_page(fetch, URL)
    fetch.browser.assert_not_called()


def test_export_confirmation_must_be_real_aca_export_form():
    first = "<html>Showing 1-1 of 1<a href=\"javascript:__doPostBack('export4btnExport','')\">Download results</a></html>"
    fetch = fetching(SEARCH, first, "<html>Internal server error</html>")
    portal = Portal(URL, 1000)
    portal.count(fetch, WINDOW)
    with pytest.raises(ShapeError, match="iframeExport"):
        portal.export(fetch, WINDOW)
    assert fetch.get.call_count == 1


def test_csv_missing_fields_queue_durable_details_from_later_grid_page(task):
    from dataclasses import replace

    from permits.connectors.accela import run

    source = replace(
        task.source, config={**task.source.config, "required_fields": ["Status"]}
    )
    task = replace(task, source=source)
    first = """<html>Showing 1-1 of 2<input name="__VIEWSTATE" value="page-one">
<a href="export.csv">Download results</a><a href="javascript:__doPostBack('next','2')">Next &gt;</a>
<a href="CapDetail.aspx?capID1=FAKE1">FAKE-1</a></html>"""
    second = """<html>Showing 2-2 of 2<table><tr><th>Record Number</th><th>Date</th></tr>
<tr><td><a href="CapDetail.aspx?capID1=FAKE2">FAKE-2</a></td><td>01/02/2020</td></tr></table></html>"""
    csv = "Record Number,Date,Status\nFAKE-1,01/01/2020,Done\nFAKE-2,01/02/2020,\n"
    fetch = fetching(SEARCH, first, csv, second)
    result = run(task, fetch)
    assert result.outcome == Outcome.DONE and result.saved_count == 2
    assert len(result.next_tasks) == 1
    detail = result.next_tasks[0]
    assert detail.scope == "item"
    assert detail.kind == "detail" and detail.params["record_number"] == "FAKE-2"
    assert detail.params["required_fields"] == ["Status"]
    assert detail.host == task.host
    assert all("CapDetail" not in call.args[0] for call in fetch.get.call_args_list)
    repeated = run(task, fetching(SEARCH, first, csv, second))
    assert repeated.next_tasks == result.next_tasks


def test_detail_task_saves_without_double_counting_window(task):
    from dataclasses import replace

    from permits.connectors.accela import run

    task = replace(
        task,
        kind="detail",
        params={
            "url": "http://portal.test/Cap/CapDetail.aspx?capID1=FAKE",
            "record_number": "FAKE-1",
            "required_fields": ["Status"],
        },
    )
    fetch = fetching(
        '<html><span id="ctl00_PlaceHolderMain_lblPermitNumber">FAKE-1</span><span id="ctl00_PlaceHolderMain_lblRecordStatus">Issued</span></html>'
    )
    result = run(task, fetch)
    assert result.outcome == Outcome.DONE
    assert result.saved_count is None and result.month_counts is None
    fetch.form_session.assert_called_once()


@given(st.integers(min_value=0, max_value=750))
def test_monthly_windows_exactly_cover_reviewed_range(days):
    from datetime import timedelta
    from types import SimpleNamespace

    from permits.connectors.accela import plan
    from permits.core.config import load_settings

    end = load_settings().backfill_as_of - timedelta(days=30)
    start = end - timedelta(days=days)
    source = SimpleNamespace(
        date_from=start, date_to=end, config={"modules": {"Building": URL}}
    )
    tasks = plan(source)
    assert tasks[0].params["from"] == start.isoformat()
    assert tasks[-1].params["to"] == end.isoformat()
    for left, right in pairwise(tasks):
        assert date.fromisoformat(left.params["to"]) + timedelta(
            days=1
        ) == date.fromisoformat(right.params["from"])
    assert (
        sum(
            (
                date.fromisoformat(task.params["to"])
                - date.fromisoformat(task.params["from"])
            ).days
            + 1
            for task in tasks
        )
        == days + 1
    )


def test_zero_count_with_visible_record_is_not_done(task):
    from permits.connectors.accela import run

    fetch = fetching(
        SEARCH,
        "<html>Showing 0-0 of 0<table><tr><th>Record Number</th><th>Date</th></tr><tr><td>FAKE-1</td><td>01/01/2020</td></tr></table></html>",
    )
    with pytest.raises(ShapeError, match="zero count"):
        run(task, fetch)


def test_pagination_rejects_changed_total(task):
    from permits.connectors.accela import run

    first = """<html>Showing 1-1 of 2<table><tr><th>Record Number</th><th>Date</th></tr><tr><td>FAKE-1</td><td>01/01/2020</td></tr></table><a href="page2">Next &gt;</a></html>"""
    second = """<html>Showing 2-2 of 3<table><tr><th>Record Number</th><th>Date</th></tr><tr><td>FAKE-2</td><td>01/02/2020</td></tr></table></html>"""
    with pytest.raises(TemporaryError, match="count changed"):
        run(task, fetching(SEARCH, first, second))


def test_form_does_not_submit_unclicked_action_buttons():
    page = Page(
        '<html><input type="submit" name="delete" value="Delete"><input type="checkbox" name="selected" value="1"><input name="__VIEWSTATE" value="state"></html>'
    )
    assert page.fields == {"__VIEWSTATE": "state"}


@pytest.mark.parametrize(
    "frame_src,query",
    [
        ("", "flag=0"),
        (' src="../Export2CSV.ashx?flag=73&amp;format=csv"', "flag=73&format=csv"),
    ],
)
def test_two_step_export_retains_grid_and_new_form_state_for_details(
    task, frame_src, query
):
    from dataclasses import replace

    from permits.connectors.accela import run

    url = "http://portal.test/agency/cap/caphome.aspx?module=Building"
    source = replace(
        task.source,
        config={"modules": {"Building": url}, "required_fields": ["Status"]},
    )
    task = replace(task, source=source)
    first = """<html>Showing 1-1 of 2<input name="__VIEWSTATE" value="grid-state">
<a href="javascript:__doPostBack('export4btnExport','')">Download results</a>
<a href="javascript:__doPostBack('next','2')">Next &gt;</a>
<a href="CapDetail.aspx?capID1=FAKE1">FAKE-1</a></html>"""
    confirmation = f'<html><input name="__VIEWSTATE" value="export-state"><iframe id="iframeExport"{frame_src}></iframe></html>'
    csv = "Record Number,Date,Status\nFAKE-1,01/01/2020,\nFAKE-2,01/02/2020,\n"
    second = """<html>Showing 2-2 of 2<table><tr><th>Record Number</th><th>Date</th></tr><tr><td><a href="CapDetail.aspx?capID1=FAKE2">FAKE-2</a></td><td>01/02/2020</td></tr></table></html>"""
    fetch = fetching(SEARCH, first, confirmation, csv, second)
    result = run(task, fetch)
    assert result.outcome == Outcome.DONE and result.saved_count == 2
    assert [spec.params["record_number"] for spec in result.next_tasks] == [
        "FAKE-1",
        "FAKE-2",
    ]
    assert [call.args[0] for call in fetch.get.call_args_list] == [
        url,
        "http://portal.test/agency/Export2CSV.ashx?" + query,
    ]
    assert fetch.post.call_count == 3
    assert fetch.post.call_args.kwargs["data"]["__VIEWSTATE"] == "export-state"
    assert fetch.post.call_args.kwargs["data"]["__EVENTTARGET"] == "next"


@pytest.mark.parametrize(
    "frame_src",
    [
        "https://other.test/Export2CSV.ashx?flag=0",
        "http://aca-prod.accela.com/EXAMPLE/Export2CSV.ashx?flag=0",
        "../Delete.aspx",
        "../Export2CSV.ashx#fragment",
    ],
)
def test_export_frame_must_be_same_origin_csv_handler(frame_src):
    first = "<html>Showing 1-1 of 1<a href=\"javascript:__doPostBack('export4btnExport','')\">Download results</a></html>"
    confirmation = f'<html><input name="__VIEWSTATE" value="export"><iframe id="iframeExport" src="{frame_src}"></iframe></html>'
    fetch = fetching(SEARCH, first, confirmation)
    portal = Portal(URL, 1000)
    portal.count(fetch, WINDOW)
    with pytest.raises(ShapeError):
        portal.export(fetch, WINDOW)
    assert fetch.get.call_count == 1


def test_probe_mixed_positive_and_proven_empty_modules_plans_only_positive(monkeypatch):
    from types import SimpleNamespace

    from permits.connectors import accela

    monkeypatch.setattr(
        accela,
        "load_settings",
        lambda: SimpleNamespace(backfill_as_of=date(2020, 1, 31)),
    )
    home = SEARCH.replace(
        "<html>",
        '<html><h1>City of Example</h1><a href="CapHome.aspx?module=Planning">Planning</a>',
    )
    result_page = evidence_page(
        "01/31/2020",
        "Showing 1-1 of 1<a href=\"javascript:__doPostBack('date','')\">Date</a><table><tr><th>Date</th><th>Record Number</th></tr><tr><td>01/10/2020</td><td>FAKE-1</td></tr></table>",
    )
    # Planning is discovered first from its observed link, then Building from URL.
    fetch = fetching(
        home,
        SEARCH,
        evidence_page("01/31/2020", "No records found"),
        result_page,
        result_page,
        evidence_page("01/09/2020", "No records found"),
    )
    result = probe(URL, fetch)
    assert result.ok and result.earliest_date == "2020-01-10"
    assert result.config["module_reported_total"] == {"Planning": 0}
    assert result.config["module_counts_as_of"] == "2020-01-31"
    source = SimpleNamespace(config=result.config, date_from=None, date_to=None)
    tasks = accela.plan(source)
    assert len(tasks) == 1
    assert tasks[0].params == {
        "module": "Building",
        "from": "2020-01-10",
        "to": "2020-01-31",
    }


def test_all_empty_modules_are_not_verified_as_record_source(monkeypatch):
    from types import SimpleNamespace

    from permits.connectors import accela

    monkeypatch.setattr(
        accela,
        "load_settings",
        lambda: SimpleNamespace(backfill_as_of=date(2020, 1, 31)),
    )
    result = probe(
        URL, fetching(SEARCH, evidence_page("01/31/2020", "No records found"))
    )
    assert not result.ok and result.reported_total == 0
    assert result.earliest_date is None and "All modules are empty" in result.notes
    assert result.config["module_reported_total"] == {"Building": 0}
    assert (
        accela.plan(SimpleNamespace(config=result.config, date_from=None, date_to=None))
        == []
    )


def test_unverified_empty_page_does_not_create_empty_module_evidence(monkeypatch):
    from types import SimpleNamespace

    from permits.connectors import accela

    monkeypatch.setattr(
        accela,
        "load_settings",
        lambda: SimpleNamespace(backfill_as_of=date(2020, 1, 31)),
    )
    result = probe(URL, fetching(SEARCH, "<html>No records found</html>"))
    assert result.config["module_reported_total"] == {}
    assert result.earliest_date is None
    with pytest.raises(ShapeError, match="evidenced earliest date"):
        accela.plan(SimpleNamespace(config=result.config, date_from=None, date_to=None))


def test_stale_empty_module_evidence_cannot_suppress_new_cutoff(monkeypatch):
    from types import SimpleNamespace

    from permits.connectors import accela

    monkeypatch.setattr(
        accela,
        "load_settings",
        lambda: SimpleNamespace(backfill_as_of=date(2020, 1, 31)),
    )
    source = SimpleNamespace(
        date_from=date(2000, 1, 1),
        date_to=None,
        config={
            "modules": {"Building": URL},
            "module_reported_total": {"Building": 0},
            "module_counts_as_of": "2019-12-31",
        },
    )
    with pytest.raises(ShapeError, match="must match BACKFILL_AS_OF"):
        accela.plan(source)


def test_actual_accela_saturated_count_marker_is_not_exact():
    from permits.connectors.accela_html import _total
    from permits.connectors.window import TruncatedCount

    page = Page(
        "<html><span>100+ Record results matching your search results</span><span>Showing 1-10 of 100+</span></html>"
    )
    assert _total(page) == TruncatedCount(100)
    with pytest.raises(ShapeError, match="contradictory"):
        _total(
            Page(
                "<html>100+ Record results matching your search results Showing 1-10 of 100</html>"
            )
        )


def test_saturated_window_splits_without_claiming_exact_parent_count(task):
    from permits.connectors.accela import run

    fetch = fetching(
        SEARCH,
        "<html>100+ Record results matching your search results Showing 1-10 of 100+</html>",
    )
    result = run(task, fetch)
    assert result.outcome == Outcome.SPLIT
    assert result.expected_count is None and result.saved_count is None
    assert len(result.next_tasks) == 2
    assert fetch.get.call_count == fetch.post.call_count == 1


def test_saturated_single_day_cannot_complete(task):
    from dataclasses import replace

    from permits.connectors.accela import run

    task = replace(task, params={**task.params, "to": task.params["from"]})
    result = run(task, fetching(SEARCH, "<html>Showing 1-10 of 100+</html>"))
    assert result.outcome == Outcome.BROKEN
    assert result.expected_count is None and "truncated" in result.note


@pytest.mark.parametrize(
    "oldest,has_sort", [(date(1998, 4, 7), True), (date(2020, 1, 20), False)]
)
def test_history_prefix_search_finds_verified_first_day(monkeypatch, oldest, has_sort):
    from datetime import datetime, timedelta
    from types import SimpleNamespace

    from permits.connectors import accela

    cutoff = date(2020, 1, 31)
    monkeypatch.setattr(
        accela, "load_settings", lambda: SimpleNamespace(backfill_as_of=cutoff)
    )
    fetch = Mock()
    previous_state = "fixture-state"
    calls = []

    def respond(url, **kwargs):
        nonlocal previous_state
        data = kwargs["data"]
        assert data["__VIEWSTATE"] == previous_state
        assert data["ctl00$PlaceHolderMain$generalSearchForm$txtGSStartDate"] == ""
        upper_text = data["ctl00$PlaceHolderMain$generalSearchForm$txtGSEndDate"]
        upper = datetime.strptime(upper_text, "%m/%d/%Y").date()
        calls.append(upper)
        count = (upper - oldest).days + 1
        if count <= 0:
            content = "No records found"
        else:
            label = "100+" if count > 100 else str(count)
            sort_link = (
                "<a href=\"javascript:__doPostBack('date','')\">Date</a>"
                if has_sort
                else ""
            )
            dates = (
                [upper]
                if count > 100
                else [upper - timedelta(days=offset) for offset in range(count)]
            )
            records = "".join(
                f"<tr><td>{day.strftime('%m/%d/%Y')}</td><td>FAKE-{index}</td></tr>"
                for index, day in enumerate(dates)
            )
            content = f"""Showing 1-{len(dates)} of {label}{sort_link}<table><tr><th>Date</th><th>Record Number</th></tr>{records}</table>"""
        previous_state = f"state-{len(calls)}"
        page = evidence_page(upper_text, content).replace(
            "fixture-state", previous_state
        )
        kwargs["validate"](io.BytesIO(page.encode()))

    fetch.post.side_effect = respond
    assert accela._earliest(fetch, URL, Page(SEARCH)) == oldest
    assert oldest - timedelta(days=1) in calls
    assert calls[-1] in {oldest, oldest - timedelta(days=1)}
    assert len(calls) < 48
    fetch.get.assert_not_called()


def test_observed_search_returned_no_results_notice_is_verified_zero():
    from permits.connectors.accela_html import _total

    notice = "Notice: Your search returned no results. Please modify your search criteria and try again."
    assert _total(Page("<html>" + notice + "</html>")) == 0
    with pytest.raises(ShapeError, match="contradicts"):
        _total(Page("<html>Showing 1-1 of 1 " + notice + "</html>"))
    with pytest.raises(ShapeError, match="contradicts"):
        _total(
            Page(
                '<html><a href="CapDetail.aspx?capID1=FAKE">FAKE-1</a>'
                + notice
                + "</html>"
            )
        )


@pytest.mark.parametrize("total", [2, 11])
def test_small_exact_history_pages_find_minimum_without_singleton_search(
    monkeypatch, total
):
    from datetime import timedelta
    from types import SimpleNamespace

    from permits.connectors import accela

    monkeypatch.setattr(
        accela,
        "load_settings",
        lambda: SimpleNamespace(backfill_as_of=date(2020, 1, 31)),
    )
    newest = evidence_page(
        "01/31/2020",
        "Showing 1-10 of 100+<a href=\"javascript:__doPostBack('date','')\">Date</a><table><tr><th>Date</th><th>Record Number</th></tr><tr><td>01/31/2020</td><td>FAKE-NEW</td></tr></table>",
    )
    dates = [date(2020, 1, 29) - timedelta(days=offset) for offset in range(total - 1)]
    rows = "".join(
        f"<tr><td>{day.strftime('%m/%d/%Y')}</td><td>FAKE-{index}</td></tr>"
        for index, day in enumerate(dates)
    )
    first = evidence_page(
        "01/29/2020",
        f"Showing 1-{total - 1} of {total}<table><tr><th>Date</th><th>Record Number</th></tr>{rows}</table><a href=\"javascript:__doPostBack('next','2')\">Next &gt;</a>",
    ).replace("fixture-state", "first-grid-state")
    second = evidence_page(
        "01/29/2020",
        f"Showing {total}-{total} of {total}<table><tr><th>Date</th><th>Record Number</th></tr><tr><td>01/01/2020</td><td>FAKE-OLDEST</td></tr></table>",
    ).replace("fixture-state", "last-grid-state")
    fetch = fetching(
        newest,
        newest,
        evidence_page("01/30/2020", "Showing 1-10 of 100+"),
        first,
        second,
        evidence_page("12/31/2019", "Your search returned no results."),
    )
    assert accela._earliest(fetch, URL, Page(SEARCH)) == date(2020, 1, 1)
    assert fetch.post.call_count == 6
    assert (
        fetch.post.call_args_list[-2].kwargs["data"]["__VIEWSTATE"]
        == "first-grid-state"
    )
    assert fetch.post.call_args.kwargs["data"]["__VIEWSTATE"] == "last-grid-state"
    uppers = [
        call.kwargs["data"]["ctl00$PlaceHolderMain$generalSearchForm$txtGSEndDate"]
        for call in fetch.post.call_args_list
    ]
    assert uppers[-1] == "12/31/2019"
    assert "01/01/2020" not in uppers


def test_singleton_detail_redirect_cannot_establish_empty_history(monkeypatch):
    from types import SimpleNamespace

    from permits.connectors import accela

    monkeypatch.setattr(
        accela,
        "load_settings",
        lambda: SimpleNamespace(backfill_as_of=date(2020, 1, 31)),
    )
    detail = (
        '<html><span id="ctl00_PlaceHolderMain_lblPermitNumber">FAKE-1</span></html>'
    )
    with pytest.raises(ShapeError, match="singleton detail redirect"):
        accela._earliest(fetching(detail), URL, Page(SEARCH))
