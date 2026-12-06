"""Exercise ArcGIS REST wire responses through the real Fetcher."""

import copy
import json
import re
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path

import httpx
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from permits.connectors import arcgis
from permits.connectors.registry import build_registry
from permits.core.models import Outcome
from permits.fetch.errors import (
    BlockedError,
    GoneError,
    RateLimitedError,
    ShapeError,
    TemporaryError,
)
from permits.worker.outcomes import from_fetch_error

WIRE = json.loads(Path(__file__).with_name("wire.json").read_text())
URL = "https://portal.test/arcgis/rest/services/Permits/FeatureServer/7"


@pytest.fixture
def task(make_task, monkeypatch):
    monkeypatch.setenv("BACKFILL_AS_OF", "2020-01-31")
    return make_task(
        "arcgis", {"layer_url": URL}, kind="snapshot", params={"as_of": "2020-01-31"}
    )


def portal(
    effective_cap=None,
    *,
    pagination=True,
    records=None,
    cap=2,
    truncated=False,
    forced_more=None,
    malformed=None,
):
    layer = copy.deepcopy(WIRE["layer"])
    layer["maxRecordCount"] = cap
    layer["advancedQueryCapabilities"]["supportsPagination"] = pagination
    rows = copy.deepcopy(WIRE["records"] if records is None else records)

    def handle(request):
        if request.url.path == httpx.URL(URL).path:
            return httpx.Response(200, json=layer)
        assert request.url.path.endswith("/query")
        params = request.url.params
        selected = rows
        where = params.get("where", "1=1")
        lower = re.search(r"FID >= (-?\d+)", where)
        upper = re.search(r"FID <= (-?\d+)", where)
        if lower:
            selected = [
                row for row in selected if row["attributes"]["FID"] >= int(lower[1])
            ]
        if upper:
            selected = [
                row for row in selected if row["attributes"]["FID"] <= int(upper[1])
            ]
        dates = re.findall(r"TIMESTAMP '([\d-]+) 00:00:00'", where)
        if dates:
            bounds = [
                datetime.combine(
                    date.fromisoformat(value), datetime.min.time(), UTC
                ).timestamp()
                * 1000
                for value in dates
            ]
            first, last = bounds if len(bounds) == 2 else (float("-inf"), bounds[0])
            selected = [
                row
                for row in selected
                if first <= row["attributes"]["ISSUED_DATE"] < last
            ]
        if params.get("returnCountOnly") == "true":
            return httpx.Response(200, json={"count": len(selected)})
        if params.get("returnIdsOnly") == "true":
            return httpx.Response(
                200,
                json={
                    "objectIdFieldName": "FID",
                    "objectIds": [row["attributes"]["FID"] for row in selected],
                },
            )
        if "objectIds" in params:
            assert "resultRecordCount" not in params
            selected = [
                row
                for row in selected
                if str(row["attributes"]["FID"]) == params["objectIds"]
            ]
        if truncated:
            selected = selected[:-1]
        if pagination:
            assert params.get("orderByFields", "FID ASC") == "FID ASC"
        else:
            assert "resultOffset" not in params and "resultRecordCount" not in params
        offset = int(params.get("resultOffset", 0))
        limit = min(int(params.get("resultRecordCount", cap)), effective_cap or cap)
        page = selected[offset : offset + limit]
        more = (
            offset + len(page) < len(selected) if forced_more is None else forced_more
        )
        if malformed is not None:
            return httpx.Response(200, json=malformed)
        return httpx.Response(
            200,
            json={
                "objectIdFieldName": "FID",
                "fields": layer["fields"],
                "features": page,
                "exceededTransferLimit": more,
            },
        )

    return handle


@pytest.mark.connector_check("done")
def test_ordered_pages_save_all_geometry_and_provenance(task, open_portal):
    task = replace(task, scope="item")
    with open_portal(task, portal()) as (fetch, raw, staging, calls):
        result = build_registry()["arcgis"].run(task, fetch)
    assert result.outcome is Outcome.DONE
    assert result.saved_count == result.expected_count == 5
    assert raw.put.call_count == staging.insert.call_count == 5
    pages = [call for call in calls if "resultOffset" in call.request.url.params]
    assert [int(call.request.url.params["resultOffset"]) for call in pages] == [0, 2, 4]
    assert all(call.request.url.params["orderByFields"] == "FID ASC" for call in pages)
    assert all(call.request.url.params["returnGeometry"] == "true" for call in pages)
    for call in staging.insert.call_args_list:
        record = call.args[0]
        assert (
            record.connector == "arcgis" and record.connector_version == arcgis.version
        )
        assert record.task_id == task.task_id and record.origin == "crawler"


@pytest.mark.parametrize("cap,effective_cap", [(2, 2), (10, 2)])
def test_whole_layer_partitions_multi_page_results_into_items(
    task, open_portal, cap, effective_cap
):
    handler = portal(cap=cap, effective_cap=effective_cap)
    with open_portal(task, handler) as (fetch, *_):
        root = arcgis.run(task, fetch)
    assert root.outcome is Outcome.SPLIT
    assert root.expected_count == 5
    assert all(child.scope == "item" for child in root.next_tasks)
    left, right = root.next_tasks
    assert left.params["oid_min"] == 3
    assert left.params["oid_max"] + 1 == right.params["oid_min"]
    assert right.params["oid_max"] == 9000
    saved = []
    for child in root.next_tasks:
        branch = replace(task, params=child.params, scope=child.scope)
        with open_portal(branch, handler) as (fetch, *_):
            result = arcgis.run(branch, fetch)
        assert result.outcome is Outcome.DONE
        assert result.saved_count == result.expected_count
        saved.append(result.saved_count)
    assert sum(saved) == root.expected_count


@pytest.mark.connector_check("counts")
def test_count_mismatch_is_retry(task, open_portal):
    task = replace(task, scope="item")
    with open_portal(task, portal(truncated=True)) as (fetch, *_):
        result = arcgis.run(task, fetch)
    assert result.outcome is Outcome.RETRY and result.note
    assert result.saved_count == 4 and result.expected_count == 5


@pytest.mark.parametrize("pagination", [True, False])
def test_empty_layer_requires_validated_empty_page(task, open_portal, pagination):
    with open_portal(task, portal(records=[], pagination=pagination)) as (
        fetch,
        raw,
        staging,
        _,
    ):
        result = arcgis.run(task, fetch)
    assert result.outcome is Outcome.DONE
    assert result.saved_count == result.expected_count == 0
    assert raw.put.call_count == staging.insert.call_count == 3


@pytest.mark.connector_check("split")
def test_no_pagination_sparse_ids_split_and_download_exactly_once(task, open_portal):
    pending = [task]
    observed = []
    splits = 0
    while pending:
        current = pending.pop()
        with open_portal(current, portal(pagination=False)) as (fetch, _, _, calls):
            result = arcgis.run(current, fetch)
        if result.outcome is Outcome.SPLIT:
            splits += 1
            assert result.note
            pending.extend(
                replace(current, params=child.params) for child in result.next_tasks
            )
        else:
            assert result.outcome is Outcome.DONE
            for call in calls:
                if "outFields" in call.request.url.params:
                    observed.extend(
                        row["attributes"]["FID"]
                        for row in call.response.json()["features"]
                    )
    assert splits >= 2
    assert sorted(observed) == [3, 100, 1000, 1001, 9000]


@pytest.mark.connector_check("split_coverage")
def test_ranges_cover_generated_parent_without_gaps(task, open_portal):
    @settings(max_examples=40, deadline=None, derandomize=True)
    @given(lower=st.integers(-100000, 100000), width=st.integers(1, 100000))
    def check(lower, width):
        upper = lower + width
        rows = [
            {"attributes": {"FID": value, "PERMIT_NUMBER": f"FAKE-{value}"}}
            for value in (lower, upper)
        ]
        parent = replace(
            task,
            params={
                **task.params,
                "oid_min": lower,
                "oid_max": upper,
                "permit_type": "building",
            },
        )
        with open_portal(parent, portal(pagination=False, cap=1, records=rows)) as (
            fetch,
            *_,
        ):
            result = arcgis.run(parent, fetch)
        assert result.outcome is Outcome.SPLIT
        left, right = result.next_tasks
        assert left.params["oid_min"] == lower
        assert left.params["oid_max"] + 1 == right.params["oid_min"]
        assert right.params["oid_max"] == upper
        assert all(
            child.params["permit_type"] == "building"
            and child.host == task.host
            and child.kind == task.kind
            for child in result.next_tasks
        )

    check()


@pytest.mark.parametrize(
    ("fault", "error", "outcome"),
    [
        pytest.param(
            "rate_limit",
            RateLimitedError,
            Outcome.RETRY,
            marks=pytest.mark.connector_check("rate_limit"),
        ),
        pytest.param(
            "unavailable",
            RateLimitedError,
            Outcome.RETRY,
            marks=pytest.mark.connector_check("unavailable"),
        ),
        pytest.param(
            "login",
            BlockedError,
            Outcome.BLOCKED,
            marks=pytest.mark.connector_check("login"),
        ),
        pytest.param(
            "captcha",
            BlockedError,
            Outcome.BLOCKED,
            marks=pytest.mark.connector_check("captcha"),
        ),
        pytest.param(
            "gone", GoneError, Outcome.GONE, marks=pytest.mark.connector_check("gone")
        ),
        pytest.param(
            "missing_fields",
            ShapeError,
            Outcome.BROKEN,
            marks=pytest.mark.connector_check("missing_fields"),
        ),
        pytest.param(
            "fake_success",
            TemporaryError,
            Outcome.RETRY,
            marks=pytest.mark.connector_check("fake_success"),
        ),
    ],
)
def test_faults_reject_invalid_bytes_before_storage(
    task, open_portal, fault, error, outcome
):
    wire = WIRE["faults"][fault]

    def handle(request):
        return httpx.Response(
            wire["status"],
            text=wire["body"],
            headers={"Content-Type": wire["content_type"], "Retry-After": "7"},
        )

    with (
        open_portal(task, handle) as (fetch, raw, staging, _),
        pytest.raises(error) as failure,
    ):
        arcgis.run(task, fetch)
    result = from_fetch_error(failure.value)
    assert result.outcome is outcome and result.note
    if fault in {"rate_limit", "unavailable"}:
        assert result.retry_after_s == 7
    raw.put.assert_not_called()
    staging.insert.assert_not_called()


@pytest.mark.parametrize(
    "bad",
    [
        {},
        {"features": [{}]},
        {"features": [{"attributes": {"FID": True}}]},
        {"features": [{"attributes": {"FID": 3}}, {"attributes": {"FID": 3}}]},
        {"features": [{"attributes": {"FID": 100}}, {"attributes": {"FID": 3}}]},
        {"features": [], "exceededTransferLimit": "true"},
    ],
)
def test_invalid_pages_fail_before_storage(task, open_portal, bad):
    task = replace(task, scope="item")
    with (
        open_portal(task, portal(malformed=bad)) as (fetch, raw, staging, _),
        pytest.raises(ShapeError),
    ):
        arcgis.run(task, fetch)
    assert raw.put.call_count == staging.insert.call_count == 2


@pytest.mark.parametrize("pagination", [True, False])
def test_probe_to_plan_and_run(task, open_portal, pagination):
    with open_portal(task, portal(pagination=pagination)) as (fetch, *_):
        result = arcgis.probe(URL, fetch)
    assert result.ok and result.reported_total == 5
    assert (
        result.config["layer_url"] == URL
        and result.config["date_field"] == "ISSUED_DATE"
    )
    source = replace(task.source, config=result.config)
    specs = arcgis.plan(source)
    assert specs[0].scope == "source"
    assert specs[0].params == {"from": "2020-01-01", "to": "2020-01-31"}
    if pagination:
        window_task = replace(
            task, source=source, kind=specs[0].kind, params=specs[0].params
        )
        with open_portal(window_task, portal()) as (fetch, *_):
            split = arcgis.run(window_task, fetch)
        assert split.outcome is Outcome.SPLIT and split.expected_count == 5


def test_snapshot_plan_and_cutoff_windows(task, monkeypatch):
    specs = arcgis.plan(replace(task.source, date_from=None))
    assert specs[0].kind == "snapshot" and specs[0].params == {"as_of": "2020-01-31"}
    monkeypatch.setenv("BACKFILL_AS_OF", "2020-01-03")
    source = replace(
        task.source, config={**task.source.config, "date_field": "ISSUED_DATE"}
    )
    assert arcgis.plan(source)[0].params["to"] == "2020-01-03"
    assert arcgis.plan(replace(source, date_from=date(2020, 2, 1))) == []
    upper = arcgis.plan(replace(source, date_from=None))[0]
    assert upper.kind == "snapshot" and upper.params["to"] == "2020-01-03"


def test_date_window_filters_before_count_and_download(task, open_portal):
    source = replace(
        task.source, config={**task.source.config, "date_field": "ISSUED_DATE"}
    )
    task = replace(
        task,
        source=source,
        kind="window",
        params={"from": "2020-01-02", "to": "2020-01-03"},
    )
    with open_portal(task, portal()) as (fetch, *_):
        result = arcgis.run(task, fetch)
    assert (
        result.outcome is Outcome.DONE
        and result.saved_count == result.expected_count == 2
    )
    assert result.month_counts == {"2020-01": 2}


def test_legacy_effective_transfer_cap_splits(task, open_portal):
    rows = WIRE["records"][:2]
    with open_portal(
        task, portal(pagination=False, cap=10, effective_cap=1, records=rows)
    ) as (fetch, *_):
        result = arcgis.run(task, fetch)
    assert result.outcome is Outcome.SPLIT
    assert result.expected_count == 2
    assert (
        result.next_tasks[0].params["oid_max"] + 1
        == result.next_tasks[1].params["oid_min"]
    )


def test_probe_plans_upper_bound_when_earliest_date_unknown(
    task, open_portal, monkeypatch
):
    monkeypatch.setenv("BACKFILL_AS_OF", "2020-01-03")
    with open_portal(task, portal()) as (fetch, *_):
        discovered = arcgis.probe(URL, fetch)
    source = replace(task.source, config=discovered.config, date_from=None)
    spec = arcgis.plan(source)[0]
    assert spec.params == {"as_of": "2020-01-03", "to": "2020-01-03"}
    upper = replace(task, source=source, kind=spec.kind, params=spec.params)
    with open_portal(upper, portal(cap=3)) as (fetch, *_):
        result = arcgis.run(upper, fetch)
    assert (
        result.outcome is Outcome.DONE
        and result.saved_count == result.expected_count == 3
    )


def test_future_source_is_not_planned_even_without_date_field(task):
    assert arcgis.plan(replace(task.source, date_from=date(2020, 2, 1))) == []


def test_changed_cutoff_rejects_stale_snapshot(task, open_portal, monkeypatch):
    monkeypatch.setenv("BACKFILL_AS_OF", "2020-01-30")
    with (
        open_portal(task, portal()) as (fetch, *_),
        pytest.raises(ShapeError, match="BACKFILL_AS_OF"),
    ):
        arcgis.run(task, fetch)


def test_transfer_flag_continues_short_pages(task, open_portal):
    task = replace(task, scope="item")
    with open_portal(task, portal(effective_cap=1)) as (fetch, _, _, calls):
        result = arcgis.run(task, fetch)
    assert result.outcome is Outcome.DONE and result.saved_count == 5
    assert [
        int(call.request.url.params["resultOffset"])
        for call in calls
        if "resultOffset" in call.request.url.params
    ] == [0, 1, 2, 3, 4]


def test_repeated_page_rejected_before_storage(task, open_portal):
    task = replace(task, scope="item")
    handler = portal()

    def repeated(request):
        if request.url.params.get("resultOffset") == "2":
            return httpx.Response(
                200,
                json={"features": WIRE["records"][:2], "exceededTransferLimit": True},
            )
        return handler(request)

    with (
        open_portal(task, repeated) as (fetch, raw, staging, _),
        pytest.raises(ShapeError, match="ordered"),
    ):
        arcgis.run(task, fetch)
    assert raw.put.call_count == staging.insert.call_count == 3


@pytest.mark.parametrize(
    "body",
    [
        {"features": [], "exceededTransferLimit": True},
        {"features": [WIRE["records"][0]], "exceededTransferLimit": False},
    ],
)
def test_incomplete_pages_retry(task, open_portal, body):
    task = replace(task, scope="item")
    with open_portal(task, portal(malformed=body)) as (fetch, *_):
        result = arcgis.run(task, fetch)
    assert result.outcome is Outcome.RETRY and result.expected_count == 5


def test_transfer_flag_beyond_count_retries(task, open_portal):
    task = replace(task, scope="item")
    with open_portal(task, portal(forced_more=True)) as (fetch, *_):
        result = arcgis.run(task, fetch)
    assert result.outcome is Outcome.RETRY
    assert result.saved_count == result.expected_count == 5


def test_truncated_id_inventory_retries(task, open_portal):
    handler = portal(pagination=False)

    def truncated(request):
        if request.url.params.get("returnIdsOnly") == "true":
            return httpx.Response(200, json={"objectIds": [3, 100]})
        return handler(request)

    with open_portal(task, truncated) as (fetch, *_):
        result = arcgis.run(task, fetch)
    assert result.outcome is Outcome.RETRY and result.expected_count == 5


@pytest.mark.parametrize(
    ("body", "content_type", "error"),
    [
        (json.dumps(WIRE["layer"]), "application/xml", ShapeError),
        (
            '{"error":{"code":499,"message":"Token required"}}',
            "application/json",
            BlockedError,
        ),
    ],
)
def test_mime_and_auth_errors_never_save(task, open_portal, body, content_type, error):
    def handler(request):
        return httpx.Response(200, text=body, headers={"Content-Type": content_type})

    with open_portal(task, handler) as (fetch, raw, staging, _), pytest.raises(error):
        arcgis.run(task, fetch)
    raw.put.assert_not_called()
    staging.insert.assert_not_called()
