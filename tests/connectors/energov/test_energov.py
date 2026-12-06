"""Offline anonymous CSS API contract fixtures with invented records."""

import io
import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from permits.connectors import energov
from permits.core.models import Outcome, Source, Task
from permits.fetch.errors import GoneError, RateLimitedError

URL = "https://permits.example.gov/energov_prod/selfservice/"
API = URL + "api"
SHELL = "<title>SelfService Public Site</title><script>globals.webApiBaseUrl='/energov_prod/selfservice/api';globals.require_authentication=false;</script>"
DEFAULTS = {
    "Keyword": "",
    "SearchModule": 1,
    "FilterModule": 0,
    "PermitCriteria": {
        "PermitTypeId": None,
        "IssueDateFrom": None,
        "IssueDateTo": None,
        "PageNumber": 0,
        "PageSize": 0,
        "SortBy": None,
    },
    "PermitSortList": [{"Key": "relevance"}, {"Key": "PermitNumber.keyword"}],
}
HEADERS = {
    "tenantId": "1",
    "tenantName": "example",
    "Tyler-TenantUrl": "example",
    "Tyler-Tenant-Culture": "en-US",
}
TENANTS = json.dumps(
    {
        "Success": True,
        "Result": [
            {
                "TenantID": 1,
                "TenantName": "example",
                "TenantUrl": "example",
                "FriendlyTenantName": "Example City",
                "IsActive": True,
                "IsDeleted": False,
            }
        ],
    }
)
NOW = datetime(2020, 2, 1, tzinfo=UTC)


def envelope(result):
    return json.dumps({"Success": True, "StatusCode": 200, "Result": result})


def response(total=2, pages=1, ids=("EXAMPLE-1", "EXAMPLE-2"), **fields):
    return envelope(
        {
            "TotalFound": total,
            "TotalPages": pages,
            "EntityResults": [
                {
                    "CaseId": identity,
                    "CaseNumber": identity,
                    "ModuleName": 2,
                    "IssueDate": "2020-01-02T00:00:00",
                    **fields,
                }
                for identity in ids
            ],
        }
    )


class Fetch:
    def __init__(self, *values):
        self.values = iter(values)
        self.calls = []
        self.request_headers = []

    def response(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs.get("data")))
        self.request_headers.append(kwargs.get("headers"))
        value = next(self.values)
        if isinstance(value, Exception):
            raise value
        body = io.BytesIO(value.encode())
        if kwargs.get("validate"):
            kwargs["validate"](body)
        return SimpleNamespace(final_url=url, body=body)

    def get(self, url, **kwargs):
        return self.response("GET", url, **kwargs)

    def browser(self, url, **kwargs):
        return self.response("BROWSER", url, **kwargs)

    def post_json(self, url, **kwargs):
        return self.response("POST_JSON", url, **kwargs)


@pytest.fixture
def source():
    return Source(
        source_id="energov-example",
        issuer_id="example",
        platform="energov",
        config={
            "url": URL,
            "api_url": API,
            "max_results": 10000,
            "page_size": 100,
            "tenant_headers": HEADERS,
            "modules": ["permit"],
        },
        host="permits.example.gov",
        status="active",
        date_from=date(2020, 1, 1),
        date_to=date(2020, 3, 1),
        reported_total=None,
        last_success_at=None,
        notes=None,
        created_at=NOW,
    )


@pytest.fixture
def task(source):
    return Task(
        task_id=1,
        source=source,
        lane="http",
        kind="window",
        params={"from": "2020-01-01", "to": "2020-01-31", "module": "permit"},
        params_hash="fixture",
        parent_task_id=None,
        host=source.host,
        priority=100,
        status="running",
        attempts=1,
        max_attempts=8,
        next_attempt_at=NOW,
        lease_until=None,
        worker_id="fixture",
        outcome=None,
        last_error=None,
        expected_count=None,
        saved_count=None,
        created_at=NOW,
        finished_at=None,
    )


@pytest.mark.connector_check("done")
@pytest.mark.connector_check("counts")
def test_anonymous_search_preserves_default_criteria(task):
    fetch = Fetch(envelope(DEFAULTS), response())
    result = energov.run(task, fetch)
    assert result.outcome is Outcome.DONE
    assert result.saved_count == result.expected_count == 2
    assert result.month_counts == {"2020-01": 2}
    request = fetch.calls[-1][2]
    assert (request["SearchModule"], request["FilterModule"]) == (2, 2)
    assert request["SortBy"] == request["PermitCriteria"]["SortBy"] == "relevance"
    assert request["PermitCriteria"]["IssueDateFrom"] == "01/01/2020"
    assert fetch.request_headers == [HEADERS, HEADERS]
    assert request["PermitCriteria"]["PermitTypeId"] == "none"
    assert request["PermitCriteria"]["PermitStatusId"] == "none"


def test_all_pages_use_json_and_reuse_first_page(task):
    task.source.config["page_size"] = 1
    fetch = Fetch(
        envelope(DEFAULTS),
        response(total=2, pages=2, ids=("EXAMPLE-1",)),
        response(total=2, pages=2, ids=("EXAMPLE-2",)),
    )
    result = energov.run(task, fetch)
    assert result.outcome is Outcome.DONE
    assert [call[0] for call in fetch.calls] == ["GET", "POST_JSON", "POST_JSON"]
    assert fetch.calls[-1][2]["PageNumber"] == 2
    assert fetch.calls[-1][2]["PermitCriteria"]["PageNumber"] == 2


@pytest.mark.connector_check("counts")
def test_short_page_is_retry(task):
    result = energov.run(task, Fetch(envelope(DEFAULTS), response(ids=("EXAMPLE-1",))))
    assert result.outcome is Outcome.RETRY
    assert result.saved_count == 1
    assert result.expected_count == 2


@pytest.mark.connector_check("split")
@pytest.mark.connector_check("split_coverage")
@settings(suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(days=st.integers(min_value=1, max_value=3660))
def test_split_covers_parent_exactly(task, days):
    start = date(2000, 1, 1)
    end = start + timedelta(days=days)
    result = energov.run(
        replace(
            task,
            params={
                "from": start.isoformat(),
                "to": end.isoformat(),
                "module": "permit",
            },
        ),
        Fetch(envelope(DEFAULTS), response(total=10001, pages=101)),
    )
    assert result.outcome is Outcome.SPLIT
    left, right = result.next_tasks
    assert left.params["from"] == start.isoformat()
    assert right.params["to"] == end.isoformat()
    assert date.fromisoformat(left.params["to"]) + timedelta(
        days=1
    ) == date.fromisoformat(right.params["from"])


@pytest.mark.connector_check("missing_fields")
@pytest.mark.connector_check("fake_success")
@pytest.mark.parametrize(
    "body",
    [
        "<html>Error</html>",
        "{}",
        envelope({"TotalFound": 2, "EntityResults": []}),
        json.dumps({"Success": False, "Result": None}),
    ],
)
def test_malformed_search_never_done(task, body):
    result = energov.run(task, Fetch(envelope(DEFAULTS), body))
    assert result.outcome is Outcome.BROKEN
    assert result.note


@pytest.mark.parametrize(
    "rows",
    [
        response(ids=("EXAMPLE-1", "EXAMPLE-1")),
        response(IssueDate="2019-12-01"),
        response(IssueDate="bad"),
    ],
)
def test_bad_record_identity_or_date_never_done(task, rows):
    assert energov.run(task, Fetch(envelope(DEFAULTS), rows)).outcome is Outcome.BROKEN


def test_missing_issue_date_schedules_detail_without_inline_fetch(task):
    fetch = Fetch(
        envelope(DEFAULTS), response(total=1, ids=("EXAMPLE-1",), IssueDate=None)
    )
    result = energov.run(task, fetch)
    assert result.outcome is Outcome.DONE
    assert len(fetch.calls) == 2
    assert len(result.next_tasks) == 1
    child = result.next_tasks[0]
    assert child.scope == "item"
    assert child.kind == "detail"
    detail = replace(task, kind="detail", params=child.params)
    detail_result = energov.run(
        detail,
        Fetch(
            envelope(
                {
                    "PermitId": "EXAMPLE-1",
                    "PermitNumber": "EXAMPLE-1",
                    "IssueDate": "2020-01-02",
                }
            )
        ),
    )
    assert detail_result.outcome is Outcome.DONE
    assert detail_result.saved_count is None


def test_changing_result_count_is_broken(task):
    task.source.config["page_size"] = 1
    result = energov.run(
        task,
        Fetch(
            envelope(DEFAULTS),
            response(total=2, pages=2, ids=("EXAMPLE-1",)),
            response(total=3, pages=2, ids=("EXAMPLE-2",)),
        ),
    )
    assert result.outcome is Outcome.BROKEN


@pytest.mark.connector_check("login")
def test_api_auth_failure_is_blocked(task):
    result = energov.run(
        task,
        Fetch(
            envelope(DEFAULTS),
            json.dumps({"Success": False, "StatusCode": 401, "Result": None}),
        ),
    )
    assert result.outcome is Outcome.BLOCKED


@pytest.mark.connector_check("captcha")
def test_probe_captcha_blocked(make_task, open_portal):
    captcha = '<html><div class="g-recaptcha" data-sitekey="fixture"></div></html>'
    task = make_task("energov", {}, kind="probe", host="permits.example.gov")
    with open_portal(task, lambda _: httpx.Response(200, html=captcha)) as (
        fetch,
        raw,
        *_,
    ):
        result = energov.probe(URL, fetch)
        raw.put.assert_not_called()
    assert not result.ok
    assert result.access == "captcha"


@pytest.mark.connector_check("rate_limit")
@pytest.mark.connector_check("unavailable")
@pytest.mark.parametrize("status", [429, 503])
def test_retry_classification_reaches_worker(task, status):
    with pytest.raises(RateLimitedError) as error:
        energov.run(task, Fetch(RateLimitedError(f"HTTP {status}", 60)))
    assert error.value.retry_after_s == 60


@pytest.mark.connector_check("gone")
def test_gone_reaches_worker(task):
    with pytest.raises(GoneError):
        energov.run(task, Fetch(GoneError("HTTP404")))


@pytest.mark.parametrize("widget", ["", '<form><input type="password"></form>'])
def test_probe_verifies_anonymous_api_search(widget):
    secondary = envelope(
        {
            "SearchFilters": [{"FilterValue": 2, "FilterName": "Permit"}],
            "CaseTypes": [
                {"CaseTypeName": "Building Permit", "CategoryObjectName": "PERMIT"}
            ],
        }
    )
    fetch = Fetch(
        SHELL + widget,
        TENANTS,
        envelope(DEFAULTS),
        secondary,
        response(total=0, pages=0, ids=()),
    )
    result = energov.probe(URL, fetch)
    assert result.ok
    assert result.config["api_url"] == API
    assert result.config["modules"] == {
        "permit": {"date_field": "IssueDate", "filter_value": 2}
    }
    assert result.config["permit_type_evidence"] == "Building Permit"
    assert result.issuer_hint == "Example City"
    assert result.earliest_date is None
    assert fetch.calls[-1][1] == API + "/energov/search/search"


def test_probe_rejects_unconfigured_javascript_shell():
    result = energov.probe(URL, Fetch("<title>EnerGov</title>"))
    assert not result.ok
    assert "configuration" in result.notes


def test_monthly_plan_clips_to_cutoff(source, monkeypatch):
    monkeypatch.setenv("BACKFILL_AS_OF", "2020-02-02")
    tasks = energov.plan(source)
    assert all(spec.scope == "item" for spec in tasks)
    assert [task.params for task in tasks] == [
        {"from": "2020-01-01", "to": "2020-01-31", "module": "permit"},
        {"from": "2020-02-01", "to": "2020-02-02", "module": "permit"},
    ]
    assert all(task.host == source.host for task in tasks)


def test_missing_history_not_guessed(source):
    with pytest.raises(ValueError, match="earliest"):
        energov.plan(replace(source, date_from=None))


def test_plan_module_uses_apply_date_only(task):
    defaults = {**DEFAULTS, "PlanCriteria": {"PlanTypeId": None, "PlanStatusId": None}}
    task.source.config["modules"] = {"plan": {"date_field": "ApplyDate"}}
    plan_task = replace(task, params={**task.params, "module": "plan"})
    fetch = Fetch(
        envelope(defaults),
        response(ModuleName=3, ApplyDate="2020-01-02", IssueDate=None),
    )
    result = energov.run(plan_task, fetch)
    assert result.outcome is Outcome.DONE
    assert not result.next_tasks
    posted = fetch.calls[-1][2]
    assert posted["SearchModule"] == posted["FilterModule"] == 3
    assert posted["PlanCriteria"]["ApplyDateFrom"] == "01/01/2020"
    assert (
        posted["PlanCriteria"]["PlanTypeId"]
        == posted["PlanCriteria"]["PlanStatusId"]
        == "none"
    )


def test_module_specific_earliest_dates(source, monkeypatch):
    monkeypatch.setenv("BACKFILL_AS_OF", "2020-02-02")
    source.config.update(
        modules={"permit": {}, "plan": {}},
        module_earliest={"permit": "2020-01-20", "plan": "2020-02-01"},
    )
    planned = energov.plan(source)
    assert [
        (item.params["module"], item.params["from"], item.params["to"])
        for item in planned
    ] == [
        ("permit", "2020-01-20", "2020-01-31"),
        ("permit", "2020-02-01", "2020-02-02"),
        ("plan", "2020-02-01", "2020-02-02"),
    ]


def test_optional_evidence_does_not_create_detail_tasks(task):
    result = energov.run(
        task,
        Fetch(
            envelope(DEFAULTS),
            response(Description=None, AddressDisplay=None, CaseType=None),
        ),
    )
    assert result.outcome is Outcome.DONE
    assert result.saved_count == 2
    assert not result.next_tasks


def test_detail_mismatched_identity_is_broken_without_count(task):
    detail = replace(
        task,
        kind="detail",
        params={**task.params, "case_id": "EXAMPLE-1", "case_number": "EXAMPLE-1"},
    )
    result = energov.run(
        detail,
        Fetch(
            envelope(
                {
                    "PermitId": "OTHER",
                    "PermitNumber": "EXAMPLE-1",
                    "IssueDate": "2020-01-02",
                }
            )
        ),
    )
    assert result.outcome is Outcome.BROKEN
    assert result.saved_count is None


def test_cross_module_records_are_rejected(task):
    result = energov.run(task, Fetch(envelope(DEFAULTS), response(ModuleName=3)))
    assert result.outcome is Outcome.BROKEN


def test_tenant_secrets_rejected_before_fetch_archival():
    data = json.loads(TENANTS)
    data["Result"][0]["EmailPassword"] = "synthetic-do-not-archive"
    fetch = Fetch(SHELL, json.dumps(data))
    result = energov.probe(URL, fetch)
    assert not result.ok
    assert "credentials" in result.notes
    assert len(fetch.calls) == 2


def test_shell_route_selects_one_of_two_public_tenants():
    data = json.loads(TENANTS)
    tenant = data["Result"][0]
    data["Result"].insert(0, {**tenant, "TenantUrl": "other-city", "TenantID": 2})
    tenants = json.dumps(data)
    assert not energov.probe(URL, Fetch(SHELL, tenants)).ok
    shell = SHELL + "<script>globals.tenantUrl = 'example';</script>"
    secondary = envelope(
        {
            "SearchFilters": [{"FilterValue": 2}],
            "CaseTypes": [{"CaseTypeName": "Building", "CategoryObjectName": "PERMIT"}],
        }
    )
    fetch = Fetch(
        shell,
        tenants,
        envelope(DEFAULTS),
        secondary,
        response(total=0, pages=0, ids=()),
    )
    probe = energov.probe(URL, fetch)
    assert probe.ok, probe.notes
    assert probe.config["tenant_headers"] == HEADERS


def test_javascript_only_shell_uses_browser_before_api():
    secondary = envelope(
        {
            "SearchFilters": [{"FilterValue": 2}],
            "CaseTypes": [
                {"CaseTypeName": "Building Permit", "CategoryObjectName": "PERMIT"}
            ],
        }
    )
    fetch = Fetch(
        '<title>EnerGov</title><script src="app.js"></script>',
        SHELL,
        TENANTS,
        envelope(DEFAULTS),
        secondary,
        response(total=0, pages=0, ids=()),
    )
    result = energov.probe(URL, fetch)
    assert result.ok
    assert [method for method, _, _ in fetch.calls][:2] == ["GET", "BROWSER"]


def test_probe_earliest_has_no_arbitrary_lower_bound():
    secondary = envelope(
        {
            "SearchFilters": [{"FilterValue": 2}],
            "CaseTypes": [
                {"CaseTypeName": "Building Permit", "CategoryObjectName": "PERMIT"}
            ],
        }
    )
    fetch = Fetch(
        SHELL,
        TENANTS,
        envelope(DEFAULTS),
        secondary,
        response(total=1, pages=1, ids=("EXAMPLE-1",)),
    )
    result = energov.probe(URL, fetch)
    assert result.ok
    assert result.earliest_date == "2020-01-02"
    assert result.config["module_earliest"] == {"permit": "2020-01-02"}
    criteria = fetch.calls[-1][2]
    assert criteria["PermitCriteria"]["IssueDateFrom"] is None
    assert criteria["SortBy"] == "IssueDate"
    assert criteria["PageSize"] == 1


def test_proven_empty_module_does_not_inherit_other_module_history(source, monkeypatch):
    monkeypatch.setenv("BACKFILL_AS_OF", "2020-01-31")
    source.config.update(
        modules=["permit", "plan"],
        module_earliest={"permit": "2020-01-01"},
        module_reported_total={"permit": 2, "plan": 0},
        module_counts_as_of="2020-01-31",
    )
    planned = energov.plan(source)
    assert [item.params["module"] for item in planned] == ["permit"]


def test_empty_modules_need_no_invented_earliest_date(source, monkeypatch):
    monkeypatch.setenv("BACKFILL_AS_OF", "2020-01-31")
    source.config.update(
        module_reported_total={"permit": 0}, module_counts_as_of="2020-01-31"
    )
    assert energov.plan(replace(source, date_from=None)) == []


def test_empty_module_evidence_from_earlier_cutoff_requires_reprobe(
    source, monkeypatch
):
    monkeypatch.setenv("BACKFILL_AS_OF", "2020-01-31")
    source.config.update(
        module_reported_total={"permit": 0}, module_counts_as_of="2019-12-31"
    )
    with pytest.raises(energov.ShapeError, match="BACKFILL_AS_OF"):
        energov.plan(source)


def test_probe_gets_use_verified_tenant_headers():
    secondary = envelope(
        {
            "SearchFilters": [{"FilterValue": 2}],
            "CaseTypes": [
                {"CaseTypeName": "Building Permit", "CategoryObjectName": "PERMIT"}
            ],
        }
    )
    fetch = Fetch(
        SHELL,
        TENANTS,
        envelope(DEFAULTS),
        secondary,
        response(total=0, pages=0, ids=()),
    )
    assert energov.probe(URL, fetch).ok
    assert fetch.request_headers[:2] == [None, None]
    assert fetch.request_headers[2:] == [HEADERS, HEADERS, HEADERS]


def test_detail_get_uses_verified_tenant_headers(task):
    work = replace(
        task,
        kind="detail",
        params={**task.params, "case_id": "EXAMPLE-1", "case_number": "EXAMPLE-1"},
    )
    fetch = Fetch(
        envelope(
            {
                "PermitId": "EXAMPLE-1",
                "PermitNumber": "EXAMPLE-1",
                "IssueDate": "2020-01-02",
            }
        )
    )
    result = energov.run(work, fetch)
    assert result.outcome is Outcome.DONE
    assert fetch.request_headers == [HEADERS]
    assert fetch.calls[0][1] == API + "/energov/permits/EXAMPLE-1"
    assert result.saved_count is None


def test_authenticated_javascript_shell_blocks_before_browser_fallback():
    html = '<title>EnerGov SelfService</title><script>globals.require_authentication = true;</script><script src="app.js"></script>'
    fetch = Fetch(html)
    result = energov.probe(URL, fetch)
    assert not result.ok
    assert result.access == "login_required"
    assert [method for method, _, _ in fetch.calls] == ["GET"]


def test_rendered_authentication_flag_blocks_before_api_discovery():
    initial = '<title>EnerGov SelfService</title><script src="app.js"></script>'
    rendered = "<title>EnerGov SelfService</title><script>globals.require_authentication=true;</script>"
    fetch = Fetch(initial, rendered)
    result = energov.probe(URL, fetch)
    assert not result.ok
    assert result.access == "login_required"
    assert [method for method, _, _ in fetch.calls] == ["GET", "BROWSER"]
