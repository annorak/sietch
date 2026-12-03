import json
from datetime import date
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest

from permits.connectors.registry import build_registry
from permits.core.models import Outcome

FILES = Path(__file__).with_name("recordings")
URL = "https://aca-prod.accela.com/MANTECA/Cap/CapHome.aspx?module=Building&TabName=Building"


@pytest.mark.connector_check("done")
@pytest.mark.connector_check("counts")
@pytest.mark.parametrize(
    "agency,first,last,expected",
    [
        ("MANTECA", "2026-11-02", "2026-11-04", 37),
        ("SACRAMENTO", "2026-11-07", "2026-11-07", 8),
    ],
)
def test_recorded_download_reconciles(
    make_task, open_portal, agency, first, last, expected
):
    prefix = agency.lower()
    url = f"https://aca-prod.accela.com/{agency}/Cap/CapHome.aspx?module=Building&TabName=Building"

    def serve(request):
        if request.url.path.endswith("Export2CSV.ashx"):
            assert request.method == "GET"
            assert request.url.path == f"/{agency}/Export2CSV.ashx"
            assert parse_qs(request.url.query.decode()) == {"flag": ["0"]}
            assert request.headers["Cookie"] == "session=fixture"
            return httpx.Response(
                200,
                content=(FILES / f"{prefix}-export.csv").read_bytes(),
                headers={"Content-Type": "text/csv"},
            )
        assert request.url.path.endswith("/Cap/CapHome.aspx")
        headers = {"Content-Type": "text/html"}
        if request.method == "GET":
            filename = f"{prefix}-search.html"
            headers["Set-Cookie"] = f"session=fixture; Path=/{agency}/"
        else:
            assert request.headers["Referer"].startswith(
                f"https://aca-prod.accela.com/{agency}/"
            )
            assert request.headers["Cookie"] == "session=fixture"
            form = parse_qs(request.content.decode())
            if form["__EVENTTARGET"][0].endswith("btnNewSearch"):
                assert form[
                    "ctl00$PlaceHolderMain$generalSearchForm$txtGSStartDate"
                ] == [date.fromisoformat(first).strftime("%m/%d/%Y")]
                assert form["ctl00$PlaceHolderMain$generalSearchForm$txtGSEndDate"] == [
                    date.fromisoformat(last).strftime("%m/%d/%Y")
                ]
                filename = f"{prefix}-results.html"
            else:
                assert form["__EVENTTARGET"][0].endswith("4btnExport")
                filename = f"{prefix}-export-ready.html"
        return httpx.Response(
            200, content=(FILES / filename).read_bytes(), headers=headers
        )

    task = make_task(
        "accela",
        {"modules": {"Building": url}, "max_results": 1000},
        kind="window",
        params={"module": "Building", "from": first, "to": last},
        host="aca-prod.accela.com",
    )
    with open_portal(task, serve) as (fetch, raw, staging, calls):
        result = build_registry()["accela"].run(task, fetch)
        assert result.outcome == Outcome.DONE, result.note
        assert result.saved_count == result.expected_count == expected
        assert result.month_counts == {"2026-11": expected}
        assert not result.next_tasks
        assert len(calls) == raw.put.call_count == staging.insert.call_count == 4
        assert len({call.request.url.host for call in calls}) == 1
        assert [call.request.method for call in calls] == ["GET", "POST", "POST", "GET"]
        assert (
            "set-cookie"
            not in staging.insert.call_args_list[0].args[0].response_headers
        )


def test_santa_barbara_advertises_five_modules():
    from permits.connectors.accela import Page

    page = Page((FILES / "santabarbara-search.html").read_text())
    assert {
        parse_qs(httpx.URL(link).query.decode())["module"][0]
        for link, _ in page.links
        if "module=" in link
    } == {
        "Building",
        "Planning",
        "PublicWorks",
        "Fire",
        "SpecialEvent",
    }


@pytest.mark.connector_check("split")
def test_manteca_truncated_search_never_completes_at_one_hundred(
    make_task, open_portal
):
    task = make_task(
        "accela",
        {"modules": {"Building": URL}, "max_results": 1000},
        kind="window",
        params={"module": "Building", "from": "2026-11-01", "to": "2026-11-30"},
        host="aca-prod.accela.com",
    )

    def serve(request):
        filename = (
            "manteca-search.html" if request.method == "GET" else "manteca-capped.html"
        )
        return httpx.Response(200, html=(FILES / filename).read_text())

    with open_portal(task, serve) as (fetch, raw, staging, calls):
        result = build_registry()["accela"].run(task, fetch)
        assert result.outcome == Outcome.SPLIT, result.note
        assert result.expected_count is None
        assert len(result.next_tasks) == 2
        assert len(calls) == raw.put.call_count == staging.insert.call_count == 2


def test_manteca_reports_an_empty_historical_range(make_task, open_portal):
    task = make_task(
        "accela",
        {"modules": {"Building": URL}},
        kind="window",
        params={"module": "Building", "from": "1982-01-01", "to": "1982-01-20"},
        host="aca-prod.accela.com",
    )

    def serve(request):
        filename = (
            "manteca-search.html" if request.method == "GET" else "manteca-empty.html"
        )
        return httpx.Response(200, html=(FILES / filename).read_text())

    with open_portal(task, serve) as (fetch, raw, staging, calls):
        result = build_registry()["accela"].run(task, fetch)
        assert result.outcome == Outcome.DONE, result.note
        assert result.expected_count == result.saved_count == 0
        assert len(calls) == raw.put.call_count == staging.insert.call_count == 2


def test_manteca_oldest_day_has_empty_preceding_prefix(
    monkeypatch, make_task, open_portal
):
    from permits.connectors.accela import _earliest, _search_page

    monkeypatch.setenv("BACKFILL_AS_OF", "2026-11-30")
    pages = json.loads((FILES / "manteca-history.json").read_text())
    responses = iter(enumerate(pages))
    task = make_task("accela", {}, kind="probe", host="aca-prod.accela.com")

    def serve(request):
        index, response = next(responses)
        assert str(request.url) == URL
        if index:
            assert request.method == "POST"
            form = parse_qs(request.content.decode(), keep_blank_values=True)
            assert form["__VIEWSTATE"] == [f"sample-{index}"]
            assert form["ctl00$PlaceHolderMain$generalSearchForm$txtGSEndDate"] == [
                response["end"]
            ]
        return httpx.Response(200, html=response["body"])

    with open_portal(task, serve) as (fetch, raw, staging, calls), fetch.form_session():
        assert _earliest(fetch, URL, _search_page(fetch, URL)) == date(2001, 1, 14)
        assert (
            len(calls) == raw.put.call_count == staging.insert.call_count == len(pages)
        )
