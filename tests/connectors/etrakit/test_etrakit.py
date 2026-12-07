"""eTRAKiT planning and acceptance tests. These are not portal recordings."""

from dataclasses import replace
from datetime import date
from pathlib import Path

import httpx
import pytest

from permits.connectors import etrakit
from permits.connectors.registry import disabled_platforms
from permits.core.config import load_settings
from permits.fetch.errors import ShapeError
from permits.fetch.policy import policy_for_platform

RECORDINGS = Path(__file__).parent / "recordings"


@pytest.fixture
def task(make_task):
    return make_task(
        "etrakit",
        {
            "search_url": "https://portal.test/eTRAKiT/Search/permit.aspx",
            "date_field": "Permit_Main.ISSUED",
        },
        kind="window",
        params={"from": "2020-01-01", "to": "2020-01-31"},
    )


def test_plan_daily_items_across_leap_day(task):
    source = replace(task.source, date_from=date(2020, 2, 28), date_to=date(2020, 3, 1))
    planned = etrakit.plan(source)
    assert [spec.params for spec in planned] == [
        {"from": "2020-02-28", "to": "2020-02-28"},
        {"from": "2020-02-29", "to": "2020-02-29"},
        {"from": "2020-03-01", "to": "2020-03-01"},
    ]
    assert all(spec.scope == "item" and spec.host == "portal.test" for spec in planned)


def test_plan_does_not_guess_earliest_history(task):
    with pytest.raises(ShapeError, match="reviewed date_from"):
        etrakit.plan(replace(task.source, date_from=None))


def test_plan_clips_at_configured_cutoff(task):
    cutoff = load_settings().backfill_as_of
    source = replace(task.source, date_from=cutoff, date_to=date.max)
    assert [spec.params for spec in etrakit.plan(source)] == [
        {"from": cutoff.isoformat(), "to": cutoff.isoformat()}
    ]


def test_production_requires_terms_and_three_receipts():
    settings = load_settings().model_copy(update={"environment": "prod"})
    assert "etrakit" in disabled_platforms(settings, [etrakit])
    assert policy_for_platform("etrakit") == "crawl"


@pytest.mark.parametrize(
    "href",
    [
        "https://external.test/Search/permit.aspx",
        "http://portal.test/Search/permit.aspx",
        "https://user@portal.test/Search/permit.aspx",
        "https://portal.test/profile.aspx",
    ],
)
def test_probe_refuses_unrelated_link(href, task, open_portal):
    home = (
        (RECORDINGS / "balharbour/home.html")
        .read_bytes()
        .replace(b'href="Search/permit.aspx"', f'href="{href}"'.encode())
    )
    with open_portal(
        task,
        lambda request: httpx.Response(
            200, content=home, headers={"Content-Type": "text/html"}
        ),
    ) as (fetch, _, _, calls):
        result = etrakit.probe("https://portal.test/eTRAKiT/", fetch)
    assert not result.ok and len(calls) == 1


def test_observed_anonymous_search_capabilities(task, open_portal):
    def handler(request):
        name = (
            "morganhill_search"
            if request.url.path.endswith("permit.aspx")
            else "morganhill_home"
        )
        return httpx.Response(
            200,
            content=(RECORDINGS / f"{name}.html").read_bytes(),
            headers={"Content-Type": "text/html"},
        )

    with open_portal(task, handler) as (fetch, raw, staging, calls):
        result = etrakit.probe("https://portal.test/etrakit/", fetch)
    assert not result.ok
    assert result.access == "public"
    assert "date_field" not in result.config
    assert len(calls) == raw.put.call_count == staging.insert.call_count == 2


@pytest.mark.connector_check("login")
@pytest.mark.parametrize("city", ["modesto", "eldorado"])
def test_observed_search_login_is_blocked(city, task, open_portal):
    def handler(request):
        name = (
            f"{city}_search"
            if request.url.path.endswith("permit.aspx")
            else "morganhill_home"
        )
        return httpx.Response(
            200,
            content=(RECORDINGS / f"{name}.html").read_bytes(),
            headers={"Content-Type": "text/html"},
        )

    with open_portal(task, handler) as (fetch, raw, staging, calls):
        result = etrakit.probe("https://portal.test/etrakit/", fetch)
    assert not result.ok
    assert result.access == "login_required"
    assert len(calls) == 2
    assert raw.put.call_count == staging.insert.call_count == 1
