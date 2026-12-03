import json
from pathlib import Path

import httpx
import pytest

from permits.connectors.registry import build_registry
from permits.core.models import Outcome

FILES = Path(__file__).with_name("recordings")
API = "https://energov.richmondgov.com/energov_prod/selfservice/api"


@pytest.mark.connector_check("done")
@pytest.mark.connector_check("counts")
def test_richmond_public_permits_reconcile_across_pages(make_task, open_portal):
    tenant = json.loads((FILES / "richmond-tenants.json").read_bytes())["Result"][0]
    headers = {
        "tenantId": str(tenant["TenantID"]),
        "tenantName": tenant["TenantName"],
        "Tyler-TenantUrl": tenant["TenantUrl"],
        "Tyler-Tenant-Culture": "en-US",
    }
    task = make_task(
        "energov",
        {"api_url": API, "tenant_headers": headers, "modules": ["permit", "plan"]},
        kind="window",
        host="energov.richmondgov.com",
        params={"from": "2024-06-03", "to": "2024-06-04", "module": "permit"},
    )

    def serve(request):
        assert all(request.headers[key] == value for key, value in headers.items())
        if request.method == "GET":
            assert str(request.url) == API + "/energov/search/criteria"
            file = "richmond-criteria.json"
        else:
            assert str(request.url) == API + "/energov/search/search"
            payload = json.loads(request.content)
            criteria = payload["PermitCriteria"]
            assert payload["SearchModule"] == payload["FilterModule"] == 2
            assert (criteria["IssueDateFrom"], criteria["IssueDateTo"]) == (
                "06/03/2024",
                "06/04/2024",
            )
            assert criteria["PermitTypeId"] == criteria["PermitStatusId"] == "none"
            assert criteria["PageNumber"] == payload["PageNumber"]
            file = f"richmond-page{payload['PageNumber']}.json"
        return httpx.Response(
            200,
            content=(FILES / file).read_bytes(),
            headers={"Content-Type": "application/json"},
        )

    with open_portal(task, serve) as (fetch, raw, staging, calls):
        result = build_registry()["energov"].run(task, fetch)
        assert result.outcome == Outcome.DONE, result.note
        assert result.saved_count == result.expected_count == 121
        assert result.month_counts == {"2024-06": 121}
        assert len(calls) == raw.put.call_count == staging.insert.call_count == 3


@pytest.mark.connector_check("captcha")
def test_miami_challenge_stops_probe(make_task, open_portal):
    url = "https://energov.miamidade.gov/EnerGov_Prod/SelfService/"
    task = make_task("energov", {}, kind="probe", host="energov.miamidade.gov")
    with open_portal(
        task,
        lambda _: httpx.Response(403, html=(FILES / "miami-access.html").read_text()),
    ) as (fetch, raw, staging, calls):
        result = build_registry()["energov"].probe(url, fetch)
        assert not result.ok and result.access != "public"
        assert len(calls) == 1
        raw.put.assert_not_called()
        staging.insert.assert_not_called()


def test_richmond_probe_finds_both_modules_and_their_history(
    monkeypatch, make_task, open_portal
):
    monkeypatch.setenv("BACKFILL_AS_OF", "2026-11-30")
    url = "https://energov.richmondgov.com/EnerGov_Prod/selfservice/"
    task = make_task("energov", {}, kind="probe", host="energov.richmondgov.com")
    pages = {
        url: "richmond-shell.html",
        API + "/tenants/gettenantslist": "richmond-tenants.json",
        API + "/energov/search/criteria": "richmond-criteria.json",
        API
        + "/SelfServiceSecondaryData/GlobalSearchSecondaryData": "richmond-secondary.json",
    }

    def serve(request):
        if str(request.url) not in {url, API + "/tenants/gettenantslist"}:
            assert request.headers["tenantId"] == "1"
            assert request.headers["tenantName"] == "richmondvaprod"
        if request.method == "POST":
            assert str(request.url) == API + "/energov/search/search"
            payload = json.loads(request.content)
            module, field = {2: ("permit", "IssueDate"), 3: ("plan", "ApplyDate")}[
                payload["SearchModule"]
            ]
            criteria = payload[module.title() + "Criteria"]
            assert criteria[field + "From"] is None
            assert criteria[field + "To"] == "11/30/2026"
            assert criteria["SortBy"] == field and criteria["SortAscending"]
            assert criteria["PageSize"] == 1
            filename = f"richmond-{module}-earliest.json"
        else:
            filename = pages[str(request.url)]
        return httpx.Response(
            200,
            content=(FILES / filename).read_bytes(),
            headers={
                "Content-Type": "text/html"
                if filename.endswith(".html")
                else "application/json"
            },
        )

    with open_portal(task, serve) as (fetch, raw, staging, calls):
        result = build_registry()["energov"].probe(url, fetch)
        assert result.ok, result.notes
        assert result.config["module_earliest"] == {
            "permit": "1920-04-04",
            "plan": "1901-01-01",
        }
        assert result.config["module_reported_total"] == {
            "permit": 511741,
            "plan": 229418,
        }
        assert result.earliest_date == "1901-01-01"
        assert len(calls) == raw.put.call_count == staging.insert.call_count == 6


@pytest.mark.connector_check("done")
@pytest.mark.connector_check("counts")
def test_charleston_public_permits_reconcile_three_pages(make_task, open_portal):
    recording = json.loads((FILES / "charleston-window.json").read_bytes())
    api = recording["api_url"]
    headers = {
        "tenantId": "fixture-charleston",
        "tenantName": "fixture-charleston",
        "Tyler-TenantUrl": "fixture-charleston",
        "Tyler-Tenant-Culture": "en-US",
    }
    task = make_task(
        "energov",
        {"api_url": api, "tenant_headers": headers, "modules": ["permit"]},
        kind="window",
        host="eplweb.charlestoncounty.gov",
        params={"from": "2024-06-03", "to": "2024-06-04", "module": "permit"},
    )
    requested_pages = []

    def serve(request):
        assert all(request.headers[key] == value for key, value in headers.items())
        if request.method == "GET":
            assert str(request.url) == api + "/energov/search/criteria"
            response = recording["criteria"]
        else:
            assert str(request.url) == api + "/energov/search/search"
            payload = json.loads(request.content)
            criteria = payload["PermitCriteria"]
            assert payload["SearchModule"] == payload["FilterModule"] == 2
            assert (criteria["IssueDateFrom"], criteria["IssueDateTo"]) == (
                "06/03/2024",
                "06/04/2024",
            )
            page = payload["PageNumber"]
            assert criteria["PageNumber"] == page
            assert criteria["PageSize"] == payload["PageSize"] == 100
            requested_pages.append(page)
            response = recording["pages"][page - 1]
        return httpx.Response(200, json=response)

    with open_portal(task, serve) as (fetch, raw, staging, calls):
        result = build_registry()["energov"].run(task, fetch)
        assert result.outcome == Outcome.DONE, result.note
        assert result.saved_count == result.expected_count == 231
        assert result.month_counts == {"2024-06": 231}
        assert not result.next_tasks
        assert requested_pages == [1, 2, 3]
        assert len(calls) == raw.put.call_count == staging.insert.call_count == 4
