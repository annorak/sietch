"""Probe access failures through the real shared Fetcher."""

from dataclasses import replace
from html import escape

import httpx
import pytest

from permits.connectors.registry import build_registry
from permits.fetch.errors import BrowserRequired


def test_probe_wire_failures(check_vendor_probe_error):
    check_vendor_probe_error("opengov")


@pytest.mark.connector_check("missing_fields")
def test_probe_rejects_form_without_native_date_controls(make_task, open_portal):
    url = "https://synthetic.example.gov/search"
    task = make_task(
        "opengov", {"url": url}, kind="probe", host="synthetic.example.gov"
    )
    with open_portal(
        task, lambda _: httpx.Response(200, html="<form><input name='q'></form>")
    ) as (fetch, *_):
        result = build_registry()["opengov"].probe(url, fetch)
    assert result.ok is False
    assert "date control" in result.notes


@pytest.mark.parametrize(
    "host", ["synthetic.viewpointcloud.com", "synthetic.portal.opengov.com"]
)
def test_public_module_search_establishes_earliest_and_plans_clipped_months(
    host, make_task, open_portal, monkeypatch
):
    monkeypatch.setenv("BACKFILL_AS_OF", "2020-02-02")
    url = f"https://{host}/"
    task = make_task("opengov", {"url": url}, kind="probe", host=host)
    modules = {
        "Building": ["2020-01-09", "2020-01-29"],
        "Planning": ["2020-02-01"],
        "Fire": [],
    }

    def page(start="", end="", module="Building", rows=()):
        options = "".join(
            f'<option value="{name}" {"selected" if name == module else ""}>{name}</option>'
            for name in modules
        )
        return f"""<title>City of Fixture</title>
        <form action="/records"><select name="module">{options}</select>
        <input type="date" name="date_from" value="{escape(start)}">
        <input type="date" name="date_to" value="{escape(end)}"></form>
        <p>{len(rows)} records</p><table><tr><th>Record Number</th><th>Issue Date</th></tr>
        {"".join(f"<tr><td>DEMO-{i}</td><td>{d}</td></tr>" for i, d in enumerate(rows))}
        </table>"""

    def serve(request):
        if request.url.path == "/":
            return httpx.Response(200, html=page())
        assert request.url.path == "/records"
        query = request.url.params
        start, end, module = query["date_from"], query["date_to"], query["module"]
        rows = [d for d in modules[module] if start <= d <= end]
        return httpx.Response(200, html=page(start, end, module, rows))

    connector = build_registry()["opengov"]
    with open_portal(task, serve) as (fetch, _, _, _):
        probe = connector.probe(url, fetch)
    assert probe.ok, probe.notes
    assert probe.earliest_date == "2020-01-09"
    assert probe.config["module_reported_total"] == {
        "Building": 2,
        "Planning": 1,
        "Fire": 0,
    }
    source = replace(task.source, config=probe.config, date_from=None, date_to=None)
    assert [spec.params for spec in connector.plan(source)] == [
        {"module": "Building", "from": "2020-01-09", "to": "2020-01-31"},
        {"module": "Building", "from": "2020-02-01", "to": "2020-02-02"},
        {"module": "Planning", "from": "2020-02-01", "to": "2020-02-02"},
    ]


def test_explicit_javascript_requirement_hands_probe_to_the_browser(
    make_task, open_portal
):
    url = "https://synthetic.viewpointcloud.com/"
    task = make_task(
        "opengov", {"url": url}, kind="probe", host="synthetic.viewpointcloud.com"
    )
    with (
        open_portal(
            task,
            lambda _: httpx.Response(
                200, html="<noscript>Please enable JavaScript</noscript>"
            ),
        ) as (fetch, _, _, _),
        pytest.raises(BrowserRequired),
    ):
        build_registry()["opengov"].probe(url, fetch)
