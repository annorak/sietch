"""Recorded WebForms exchanges with explicit fault injection at the HTTP boundary."""

import csv
import io
from dataclasses import replace
from datetime import date, timedelta
from hashlib import sha256
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest
from connectors.test_vendor_live import _verify_archived_window
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from permits.connectors import etrakit
from permits.core.config import load_settings
from permits.core.models import Outcome
from permits.fetch.errors import (
    BlockedError,
    GoneError,
    RateLimitedError,
    ShapeError,
    TemporaryError,
)
from permits.storage.raw import RawObject

RECORDINGS = Path(__file__).parent / "recordings"


@pytest.fixture
def dated_task(make_task):
    return make_task(
        "etrakit",
        {
            "search_url": "https://portal.test/eTRAKiT/Search/permit.aspx",
            "date_field": "Permit_Main.ISSUED",
        },
        kind="window",
        params={"from": "2025-11-17", "to": "2025-11-17"},
    )


def handler_for(
    city="balharbour",
    *,
    export_change=None,
    result_change=None,
    day="11/17/2025",
    result_name="result.html",
):
    def handler(request):
        fields = parse_qs(request.content.decode(), keep_blank_values=True)
        if request.method == "GET":
            assert request.url.path.endswith("/Search/permit.aspx")
            name = "search.html"
        elif fields.get("__EVENTTARGET") == ["ctl00$cplMain$btnSearch"]:
            assert fields["ctl00$cplMain$ddSearchBy"] == ["Permit_Main.ISSUED"]
            assert fields["ctl00$cplMain$ddSearchOper"] == ["EQUALS"]
            assert fields["ctl00$cplMain$txtSearchString"] == [day]
            assert fields["__VIEWSTATE"] == ["fixture-search-VIEWSTATE"]
            name = result_name
        else:
            assert fields["__EVENTTARGET"] == ["ctl00$cplMain$btnExportToExcel"]
            assert fields["__VIEWSTATE"] == ["fixture-result-VIEWSTATE"]
            name = "export.csv"
        raw = (RECORDINGS / city / name).read_bytes()
        if name == "export.csv" and export_change:
            raw = export_change(raw)
        if name == result_name and result_change:
            raw = result_change(raw)
        return httpx.Response(
            200,
            content=raw,
            headers={
                "Content-Type": "text/csv" if name.endswith("csv") else "text/html"
            },
        )

    return handler


@pytest.mark.connector_check("done")
@pytest.mark.connector_check("counts")
@pytest.mark.parametrize(("city", "total"), [("balharbour", 3), ("pinecrest", 19)])
def test_recorded_daily_export(city, total, dated_task, open_portal):
    with open_portal(dated_task, handler_for(city)) as (fetch, raw, staging, calls):
        result = etrakit.run(dated_task, fetch)
    assert result.outcome == Outcome.DONE
    assert result.saved_count == result.expected_count == total
    assert result.month_counts == {"2025-11": total}
    assert len(result.next_tasks) == total
    assert all(
        spec.kind == "detail" and spec.scope == "item" for spec in result.next_tasks
    )
    assert len(calls) == raw.put.call_count == staging.insert.call_count == 3


def test_fresh_window_replays_through_vendor_staging_gate(dated_task, open_portal):
    source = replace(
        dated_task.source,
        config={**dated_task.source.config, "base_url": "https://portal.test/eTRAKiT/"},
    )
    task = replace(dated_task, source=source)
    bodies = {}

    def archive(body, **_kwargs):
        data = body.read()
        digest = sha256(data).hexdigest()
        bodies[digest] = data
        return RawObject(digest, f"raw/sha256/{digest[:2]}/{digest}", len(data))

    with open_portal(task, handler_for()) as (fetch, raw, staging, _calls):
        raw.put.side_effect = archive
        result = etrakit.run(task, fetch)
    records = [call.args[0] for call in staging.insert.call_args_list]
    assert [record.method for record in records] == ["GET", "POST", "POST"]
    assert records[1].request_params["__EVENTTARGET"] == "ctl00$cplMain$btnSearch"
    assert (
        records[2].request_params["__EVENTTARGET"] == "ctl00$cplMain$btnExportToExcel"
    )
    completed = replace(
        task,
        status="done",
        saved_count=result.saved_count,
        expected_count=result.expected_count,
        month_counts=result.month_counts,
    )
    evidence = _verify_archived_window(completed, etrakit, records, bodies.__getitem__)
    assert evidence["saved_count"] == evidence["expected_count"] == 3
    assert evidence["pending_detail_specs"] == 3


@pytest.mark.parametrize(
    ("city", "issuer"),
    [("balharbour", "Bal Harbour Village"), ("pinecrest", "Village of Pinecrest")],
)
@pytest.mark.parametrize("direct", [True, False])
def test_recorded_dated_probe(
    city, issuer, direct, dated_task, open_portal, monkeypatch
):
    monkeypatch.setattr(
        etrakit,
        "load_settings",
        lambda: load_settings().model_copy(
            update={"backfill_as_of": date(2025, 11, 17)}
        ),
    )

    def handler(request):
        if request.method == "POST":
            return handler_for(city)(request)
        name = (
            "search.html" if request.url.path.endswith("permit.aspx") else "home.html"
        )
        return httpx.Response(
            200,
            content=(RECORDINGS / city / name).read_bytes(),
            headers={"Content-Type": "text/html"},
        )

    with open_portal(dated_task, handler) as (fetch, raw, staging, calls):
        url = "https://portal.test/eTRAKiT/" + ("Search/permit.aspx" if direct else "")
        result = etrakit.probe(url, fetch)
    assert result.ok and result.access == "public"
    assert result.config["date_field"] == "Permit_Main.ISSUED"
    assert result.earliest_date is result.reported_total is None
    assert result.issuer_hint == issuer
    assert result.config["permit_type_evidence"]
    assert (
        len(calls)
        == raw.put.call_count
        == staging.insert.call_count
        == (2 if direct else 3)
    )


@pytest.mark.connector_check("counts")
def test_short_export_retries(dated_task, open_portal):
    with open_portal(
        dated_task,
        handler_for(
            export_change=lambda raw: b"\n".join(raw.splitlines()[:-1]) + b"\n"
        ),
    ) as (fetch, _raw, _staging, _calls):
        result = etrakit.run(dated_task, fetch)
    assert result.outcome == Outcome.RETRY
    assert result.saved_count == 2 and result.expected_count == 3
    assert result.next_tasks == []


@pytest.mark.connector_check("done")
@pytest.mark.connector_check("counts")
def test_recorded_november_16_empty_day(dated_task, open_portal):
    task = replace(dated_task, params={"from": "2025-11-16", "to": "2025-11-16"})
    with open_portal(task, handler_for(day="11/16/2025", result_name="zero.html")) as (
        fetch,
        raw,
        staging,
        calls,
    ):
        result = etrakit.run(task, fetch)
    assert result.outcome == Outcome.DONE
    assert result.saved_count == result.expected_count == 0
    assert result.month_counts == {} and result.next_tasks == []
    assert len(calls) == raw.put.call_count == staging.insert.call_count == 2


@pytest.mark.parametrize(
    "change",
    [
        pytest.param(
            lambda raw: raw.replace(
                b'id="cplMain_lblNoSearchRslts"', b'id="unrecognized_empty_label"'
            ),
            id="mislabeled-empty",
        ),
        pytest.param(
            lambda raw: raw.replace(b"11/16/2025", b"11/17/2025"), id="wrong-date-echo"
        ),
        pytest.param(
            lambda raw: raw.replace(
                b"There were no results to match your search.",
                b"Your search returned 0 total record(s).",
            ),
            id="unverified-numeric-zero",
        ),
    ],
)
def test_empty_day_requires_recorded_label_and_request_echo(
    change, dated_task, open_portal
):
    task = replace(dated_task, params={"from": "2025-11-16", "to": "2025-11-16"})
    with (
        open_portal(
            task,
            handler_for(
                day="11/16/2025", result_name="zero.html", result_change=change
            ),
        ) as (fetch, raw, staging, calls),
        pytest.raises(ShapeError),
    ):
        etrakit.run(task, fetch)
    assert len(calls) == 2
    assert raw.put.call_count == staging.insert.call_count == 1


def test_duplicate_permit_number_cannot_create_details(dated_task, open_portal):
    def duplicate_number(raw):
        rows = list(csv.reader(io.StringIO(raw.decode("utf-8-sig"))))
        assert rows[1][0] != rows[2][0] and rows[1][-1] != rows[2][-1]
        rows[2][0] = rows[1][0]
        output = io.StringIO()
        csv.writer(output).writerows(rows)
        return output.getvalue().encode()

    with (
        open_portal(dated_task, handler_for(export_change=duplicate_number)) as (
            fetch,
            raw,
            staging,
            calls,
        ),
        pytest.raises(ShapeError, match="record identity"),
    ):
        etrakit.run(dated_task, fetch)
    assert len(calls) == 3
    assert raw.put.call_count == staging.insert.call_count == 2


def test_export_cannot_post_to_another_same_origin_path(dated_task, open_portal):
    with (
        open_portal(
            dated_task,
            handler_for(
                result_change=lambda raw: raw.replace(
                    b'action="./permit.aspx"', b'action="../unrelated.aspx"'
                )
            ),
        ) as (fetch, raw, staging, calls),
        pytest.raises(ShapeError, match="native search path"),
    ):
        etrakit.run(dated_task, fetch)
    assert len(calls) == 2
    assert raw.put.call_count == staging.insert.call_count == 2


@pytest.mark.connector_check("missing_fields")
def test_missing_csv_issue_date_is_broken(dated_task, open_portal):
    with (
        open_portal(
            dated_task,
            handler_for(
                export_change=lambda raw: raw.replace(b"ISSUED DATE", b"UNRECOGNIZED")
            ),
        ) as (fetch, raw, staging, _calls),
        pytest.raises(ShapeError),
    ):
        etrakit.run(dated_task, fetch)
    assert raw.put.call_count == staging.insert.call_count == 2


def test_wrong_export_day_is_broken(dated_task, open_portal):
    with (
        open_portal(
            dated_task,
            handler_for(
                export_change=lambda raw: raw.replace(b"11/17/2025", b"11/18/2025")
            ),
        ) as (fetch, _raw, _staging, _calls),
        pytest.raises(ShapeError),
    ):
        etrakit.run(dated_task, fetch)


def test_capped_day_cannot_complete(dated_task, open_portal):
    with open_portal(
        dated_task,
        handler_for(
            result_change=lambda raw: raw.replace(
                b"3 total record(s)", b"3 of 100 total records"
            )
        ),
    ) as (fetch, _raw, _staging, calls):
        result = etrakit.run(dated_task, fetch)
    assert result.outcome == Outcome.BROKEN
    assert "Single day" in result.note
    assert len(calls) == 2


@pytest.mark.connector_check("split_coverage")
@pytest.mark.connector_check("split")
@settings(suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(days=st.integers(min_value=1, max_value=60))
def test_month_split_exactly_covers_parent(days, dated_task):
    start = date(2020, 1, 1)
    end = start + timedelta(days=days)
    task = replace(
        dated_task, params={"from": start.isoformat(), "to": end.isoformat()}
    )
    result = etrakit.run(task, None)
    assert result.outcome == Outcome.SPLIT
    left, right = result.next_tasks
    assert left.params["from"] == start.isoformat()
    assert right.params["to"] == end.isoformat()
    assert date.fromisoformat(left.params["to"]) + timedelta(
        days=1
    ) == date.fromisoformat(right.params["from"])
    assert all(
        child.scope == "item" and child.host == task.host for child in result.next_tasks
    )


@pytest.mark.parametrize(
    ("status", "body", "error", "check"),
    [
        pytest.param(
            429,
            "Rate limited",
            RateLimitedError,
            "rate_limit",
            marks=pytest.mark.connector_check("rate_limit"),
        ),
        pytest.param(
            503,
            "Service unavailable",
            RateLimitedError,
            "unavailable",
            marks=pytest.mark.connector_check("unavailable"),
        ),
        pytest.param(
            404,
            "Not found",
            GoneError,
            "gone",
            marks=pytest.mark.connector_check("gone"),
        ),
        pytest.param(
            200,
            '<html><form><input type="password"></form></html>',
            BlockedError,
            "login",
            marks=pytest.mark.connector_check("login"),
        ),
        pytest.param(
            200,
            '<html><div class="g-recaptcha"></div><script src="https://www.google.com/recaptcha/api.js"></script></html>',
            BlockedError,
            "captcha",
            marks=pytest.mark.connector_check("captcha"),
        ),
        pytest.param(
            200,
            "<html><title>Service unavailable</title></html>",
            TemporaryError,
            "fake_success",
            marks=pytest.mark.connector_check("fake_success"),
        ),
    ],
)
def test_http_failures(status, body, error, check, dated_task, open_portal):
    with (
        open_portal(
            dated_task,
            lambda _: httpx.Response(
                status,
                text=body,
                headers={"Content-Type": "text/html", "Retry-After": "60"},
            ),
        ) as (fetch, raw, staging, calls),
        pytest.raises(error),
    ):
        etrakit.run(dated_task, fetch)
    assert len(calls) == 1
    assert raw.put.call_count == staging.insert.call_count == 0
