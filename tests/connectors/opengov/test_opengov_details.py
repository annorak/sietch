"""Invented HTML and CSV fixtures for selective, durable detail evidence."""

from dataclasses import replace
from urllib.parse import parse_qs

import httpx
import pytest

from permits.connectors.registry import build_registry
from permits.core.models import Outcome

ENTRY = "https://synthetic.example.gov/search"
HEADERS = ["Record Number", "Issued Date", "Permit Type"]
FORM = '<form action="/results" method="post"><input type="date" name="from_date"><input type="date" name="to_date"></form>'
CSV = b"Record Number,Issued Date,Status\nSYNTHETIC-001,2020-01-03,Issued\nSYNTHETIC-002,2020-01-27,\n"


def grid(identity, recorded, *, export=False, next_page=False, link=None):
    value = identity if link is None else f'<a href="{link}">{identity}</a>'
    return (
        "<p>2 records</p><table><tr><th>Record Number</th><th>Issued Date</th><th>Permit Type</th></tr>"
        + f"<tr><td>{value}</td><td>{recorded}</td><td>Building</td></tr></table>"
        + ('<a href="/export.csv">Export CSV</a>' if export else "")
        + ('<a rel="next" href="/results?page=2">Next</a>' if next_page else "")
    )


def detail(identity="SYNTHETIC-002", status="Issued"):
    return f"<table><tr><th>Record Number</th><td>{identity}</td></tr><tr><th>Status</th><td>{status}</td></tr><tr><th>Issued Date</th><td>2020-01-27</td></tr></table>"


@pytest.fixture
def window(make_task):
    return make_task(
        "opengov",
        {
            "entry_url": ENTRY,
            "date_fields": ["from_date", "to_date"],
            "table_headers": HEADERS,
            "modules": {"Building": {}},
            "max_results": 10,
            "required_fields": ["Status"],
        },
        kind="window",
        host="synthetic.example.gov",
        params={"module": "Building", "from": "2020-01-01", "to": "2020-01-31"},
    )


def window_handler(
    request, *, second_link="/records/observed-second", repeated=False, csv=CSV
):
    if request.url.path == "/search":
        return httpx.Response(
            200, html=FORM, headers={"Set-Cookie": "anonymous=fixture; Path=/"}
        )
    if request.method == "POST":
        fields = parse_qs(request.content.decode())
        assert fields["from_date"] == ["2020-01-01"]
        assert fields["to_date"] == ["2020-01-31"]
        assert request.headers["cookie"] == "anonymous=fixture"
        assert request.headers["referer"] == ENTRY
        return httpx.Response(
            200, html=grid("SYNTHETIC-001", "2020-01-03", export=True, next_page=True)
        )
    if request.url.path == "/export.csv":
        return httpx.Response(200, content=csv, headers={"Content-Type": "text/csv"})
    if request.url.path == "/results":
        assert request.url.params["page"] == "2"
        identity, recorded = (
            ("SYNTHETIC-001", "2020-01-03")
            if repeated
            else ("SYNTHETIC-002", "2020-01-27")
        )
        return httpx.Response(200, html=grid(identity, recorded, link=second_link))
    pytest.fail(f"Detail must be queued instead of fetched inline: {request.url}")


def test_csv_missing_configured_field_pages_lazily_and_queues_one_detail(
    window, open_portal
):
    with open_portal(window, window_handler) as (fetch, _, _, calls):
        result = build_registry()["opengov"].run(window, fetch)
        assert result.outcome is Outcome.DONE
        assert result.saved_count == result.expected_count == 2
        assert result.month_counts == {"2020-01": 2}
        assert [call.request.url.path for call in calls] == [
            "/search",
            "/results",
            "/export.csv",
            "/results",
        ]
    assert len(result.next_tasks) == 1
    spec = result.next_tasks[0]
    assert spec.scope == "item"
    assert spec.kind == "detail"
    assert spec.params["record_id"] == "SYNTHETIC-002"
    assert (
        spec.params["detail_url"]
        == "https://synthetic.example.gov/records/observed-second"
    )
    work = replace(window, kind="detail", params=spec.params)
    with open_portal(work, lambda request: httpx.Response(200, html=detail())) as (
        fetch,
        raw,
        staging,
        calls,
    ):
        enriched = build_registry()["opengov"].run(work, fetch)
        assert enriched.outcome is Outcome.DONE
        assert (
            enriched.saved_count
            is enriched.expected_count
            is enriched.month_counts
            is None
        )
        assert len(calls) == raw.put.call_count == staging.insert.call_count == 1
        assert staging.insert.call_args.args[0].task_kind == "detail"


def test_complete_csv_needs_no_grid_pages_or_details(window, open_portal):
    csv = CSV.replace(b"2020-01-27,\n", b"2020-01-27,Issued\n")
    with open_portal(window, lambda request: window_handler(request, csv=csv)) as (
        fetch,
        _,
        _,
        calls,
    ):
        result = build_registry()["opengov"].run(window, fetch)
        assert result.outcome is Outcome.DONE
        assert result.next_tasks == []
        assert len(calls) == 3


def test_unconfigured_optional_fields_do_not_trigger_detail_reads(window, open_portal):
    window.source.config.pop("required_fields")
    with open_portal(window, window_handler) as (fetch, _, _, calls):
        result = build_registry()["opengov"].run(window, fetch)
        assert result.outcome is Outcome.DONE
        assert result.next_tasks == []
        assert len(calls) == 3


@pytest.mark.parametrize(
    "link,repeated",
    [
        ("https://other.example/records/second", False),
        (None, False),
        ("/records/second", True),
    ],
)
def test_missing_details_cannot_use_unsafe_missing_or_repeated_grid_evidence(
    window, open_portal, link, repeated
):
    with open_portal(
        window,
        lambda request: window_handler(request, second_link=link, repeated=repeated),
    ) as (fetch, _, _, _):
        result = build_registry()["opengov"].run(window, fetch)
        assert result.outcome is Outcome.BROKEN
        assert result.note
        assert result.next_tasks == []


@pytest.mark.parametrize(
    "body",
    [
        detail(identity="OTHER-RECORD"),
        detail(status=""),
        detail().replace("2020-01-27", "2020-01-28"),
    ],
)
def test_detail_mismatch_or_missing_required_values_cannot_complete_or_archive(
    window, open_portal, body
):
    work = replace(
        window,
        kind="detail",
        params={
            **window.params,
            "record_id": "SYNTHETIC-002",
            "detail_url": "https://synthetic.example.gov/records/observed-second",
            "identity_field": "Record Number",
            "date_field": "Issued Date",
            "record_date": "2020-01-27",
            "required_fields": ["Status"],
        },
    )
    with open_portal(work, lambda _: httpx.Response(200, html=body)) as (
        fetch,
        raw,
        staging,
        calls,
    ):
        result = build_registry()["opengov"].run(work, fetch)
        assert result.outcome is Outcome.BROKEN
        assert result.saved_count is result.expected_count is None
        assert len(calls) == 1
        assert raw.put.call_count == staging.insert.call_count == 0


def test_detail_accepts_identity_labeled_horizontal_table(window, open_portal):
    body = "<table><tr><th>Record Number</th><th>Status</th></tr><tr><td>SYNTHETIC-002</td><td>Issued</td></tr></table>"
    work = replace(
        window,
        kind="detail",
        params={
            **window.params,
            "record_id": "SYNTHETIC-002",
            "detail_url": "https://synthetic.example.gov/records/observed-second",
            "identity_field": "Record Number",
            "date_field": "Issued Date",
            "record_date": "2020-01-27",
            "required_fields": ["Status"],
        },
    )
    with open_portal(work, lambda _: httpx.Response(200, html=body)) as (
        fetch,
        _,
        _,
        _,
    ):
        assert build_registry()["opengov"].run(work, fetch).outcome is Outcome.DONE


@pytest.mark.parametrize(
    "csv", [CSV.replace(b"SYNTHETIC-002", b""), CSV.replace(b"2020-01-27", b"")]
)
def test_missing_hard_identity_or_date_does_not_queue_untrusted_details(
    window, open_portal, csv
):
    with open_portal(window, lambda request: window_handler(request, csv=csv)) as (
        fetch,
        _,
        _,
        calls,
    ):
        result = build_registry()["opengov"].run(window, fetch)
        assert result.outcome is Outcome.BROKEN
        assert result.next_tasks == []
        assert len(calls) == 3


def test_grid_only_enriches_missing_values_and_honors_module_columns(
    window, open_portal
):
    window.source.config["module_headers"] = {"Building": [*HEADERS, "Status"]}

    def page(identity, recorded, status, *, link=None, next_page=False):
        value = identity if link is None else f'<a href="{link}">{identity}</a>'
        return (
            "<p>2 records</p><table><tr><th>Record Number</th><th>Issued Date</th><th>Permit Type</th><th>Status</th></tr>"
            + f"<tr><td>{value}</td><td>{recorded}</td><td>Building</td><td>{status}</td></tr></table>"
            + ('<a rel="next" href="/results?page=2">Next</a>' if next_page else "")
        )

    def handle(request):
        if request.url.path == "/search":
            return httpx.Response(200, html=FORM)
        if request.method == "POST":
            return httpx.Response(
                200, html=page("SYNTHETIC-001", "2020-01-03", "Issued", next_page=True)
            )
        assert request.url.params["page"] == "2"
        return httpx.Response(
            200,
            html=page(
                "SYNTHETIC-002", "2020-01-27", "", link="/records/observed-second"
            ),
        )

    with open_portal(window, handle) as (fetch, _, _, calls):
        result = build_registry()["opengov"].run(window, fetch)
        assert result.outcome is Outcome.DONE
        assert result.saved_count == result.expected_count == 2
        assert len(result.next_tasks) == 1
        assert result.next_tasks[0].params["record_id"] == "SYNTHETIC-002"
        assert len(calls) == 3


def test_unrelated_table_cannot_supply_required_record_fields(window, open_portal):
    body = "<table><tr><th>Record Number</th><td>SYNTHETIC-002</td></tr></table><table><tr><th>Status</th><td>Issued</td></tr></table>"
    work = replace(
        window,
        kind="detail",
        params={
            **window.params,
            "record_id": "SYNTHETIC-002",
            "detail_url": "https://synthetic.example.gov/records/observed-second",
            "identity_field": "Record Number",
            "date_field": "Issued Date",
            "record_date": "2020-01-27",
            "required_fields": ["Status"],
        },
    )
    with open_portal(work, lambda _: httpx.Response(200, html=body)) as (
        fetch,
        raw,
        _,
        _,
    ):
        result = build_registry()["opengov"].run(work, fetch)
        assert result.outcome is Outcome.BROKEN
        assert raw.put.call_count == 0
