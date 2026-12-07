import json
import re
from dataclasses import replace
from datetime import date, timedelta
from hashlib import sha256
from operator import ge, lt
from unittest.mock import Mock

import httpx
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from permits.checks.tier1 import evaluate_checks
from permits.connectors import socrata
from permits.core.models import Outcome
from permits.fetch.errors import (
    BlockedError,
    GoneError,
    RateLimitedError,
    ShapeError,
    TemporaryError,
)
from permits.worker.outcomes import from_fetch_error

BASE = "http://portal.test"
DATASET = "abcd-1234"
CONFIG = {
    "base_url": BASE,
    "dataset_id": DATASET,
    "date_field": "issued_date",
    "page_size": 2,
    "max_results": 10,
}
RECORDS = [
    {
        ":id": str(number),
        "permit_id": f"FAKE-{number}",
        "issued_date": "2020-01-01T12:00:00",
    }
    for number in range(1, 4)
]


def counted_portal(records, *, truncate=False):
    """Serve SoQL in native row-ID order, which differs from the displayed ID order."""
    positions = {r[":id"]: i for i, r in enumerate(records)}

    def handle(request):
        query = request.url.params
        rows = records
        where = query.get("$where", "")
        for predicate in where.split(" AND "):
            if not predicate:
                continue
            if predicate == "issued_date IS NULL":
                rows = [r for r in rows if r.get("issued_date") is None]
                continue
            field, op, literal = re.fullmatch(
                r"(issued_date|:id) (>=|<) '([^']+)'", predicate
            ).groups()
            boundary = positions[literal] if field == ":id" else literal
            compare = {">=": ge, "<": lt}[op]
            if field == ":id":
                rows = [r for r in rows if compare(positions[r[field]], boundary)]
            else:
                rows = [
                    r
                    for r in rows
                    if r.get(field) is not None and compare(r[field], boundary)
                ]
        if query["$select"] == "count(*) AS total":
            return httpx.Response(200, json=[{"total": str(len(rows))}])
        assert query["$order"] == ":id ASC"
        if truncate:
            rows = [r for r in rows if r != records[-1]]
        offset, limit = int(query.get("$offset", 0)), int(query["$limit"])
        page = rows[offset : offset + limit]
        if query["$select"] == ":id":
            page = [{":id": r[":id"]} for r in page]
        elif "AS __permits_in_range" in query["$select"]:
            bounds = " AND ".join(
                term for term in where.split(" AND ") if term.startswith(":id ")
            )
            assert query["$select"] == f"*, :id, ({bounds}) AS __permits_in_range"
            page = [{**r, "__permits_in_range": True} for r in page]
        return httpx.Response(200, json=page)

    return handle


def portal(*, records=None, total=None, fault=None, truncate=False):
    records = RECORDS if records is None else records

    def handle(request):
        if fault == "rate_limit":
            return httpx.Response(429, headers={"Retry-After": "3"})
        if fault == "unavailable":
            return httpx.Response(503, headers={"Retry-After": "3"})
        if fault == "gone":
            return httpx.Response(404)
        pages = {
            "login": '<form><input type="password"></form>',
            "captcha": '<script src="https://www.google.com/recaptcha/api.js"></script>',
            "fake_success": "<h1>Internal server error</h1>",
        }
        if fault in pages:
            return httpx.Response(
                200, text=pages[fault], headers={"Content-Type": "text/html"}
            )
        if "/api/views/" in request.url.path:
            return httpx.Response(
                200,
                json={
                    "id": DATASET,
                    "name": "Building permits",
                    "attribution": "Fixture City",
                    "columns": [
                        {"fieldName": "permit_id", "dataTypeName": "text"},
                        {
                            "fieldName": "issued_date",
                            "dataTypeName": "floating_timestamp",
                        },
                    ],
                },
            )
        assert request.url.path == f"/resource/{DATASET}.json"
        query = request.url.params
        if query.get("$select", "").startswith("count(*)"):
            if fault == "missing_fields":
                return httpx.Response(200, json=[{"changed": "schema"}])
            row = {"total": str(len(records) if total is None else total)}
            if "earliest" in query["$select"]:
                row["earliest"] = "2020-01-01T12:00:00"
            return httpx.Response(200, json=[row])
        offset, limit = int(query.get("$offset", 0)), int(query["$limit"])
        available = records[:-1] if truncate else records
        return httpx.Response(200, json=available[offset : offset + limit])

    return handle


@pytest.fixture
def task(make_task):
    window = make_task(
        "socrata",
        CONFIG,
        kind="window",
        params={"from": "2020-01-01", "to": "2020-01-02"},
    )
    return replace(window, scope="item")


@pytest.mark.parametrize(
    "end,total", [("2020-01-01", 3), ("2020-01-02", 3), ("2020-01-02", 2)]
)
def test_counted_source_window_schedules_paginated_work_as_items(
    task, open_portal, end, total
):
    root = replace(task, scope="source", params={"from": "2020-01-01", "to": end})
    with open_portal(root, portal(records=RECORDS[:total])) as (fetch, _, _, calls):
        result = socrata.run(root, fetch)
    assert len(calls) == 1
    assert result.outcome is Outcome.SPLIT and result.expected_count == total
    assert all(spec.scope == "item" for spec in result.next_tasks)

    def evidence(work, outcome):
        return {
            "task_id": work.task_id,
            "parent_task_id": work.parent_task_id,
            "kind": work.kind,
            "params": work.params,
            "status": outcome.outcome.value,
            "expected_count": outcome.expected_count,
            "saved_count": outcome.saved_count,
            "month_counts": outcome.month_counts,
        }

    tasks = [evidence(root, result)]
    for task_id, spec in enumerate(result.next_tasks, 2):
        child = replace(
            root,
            task_id=task_id,
            parent_task_id=root.task_id,
            kind=spec.kind,
            params=spec.params,
            scope=spec.scope,
            expected_count=spec.expected_count,
        )
        records = RECORDS[:total] if spec.params["from"] == "2020-01-01" else []
        with open_portal(child, portal(records=records)) as (fetch, _, _, calls):
            item = socrata.run(child, fetch)
        if spec.kind == "export":
            assert all(
                "count(" not in call.request.url.params["$select"] for call in calls
            )
        assert item.outcome is Outcome.DONE
        tasks.append(evidence(child, item))
    checks = evaluate_checks(tasks, date(2020, 1, 1), date.fromisoformat(end))
    assert all(check.passed for check in checks), checks


def test_large_snapshot_splits_before_export(task, open_portal):
    records = [{":id": f"row-{i}", "issued_date": None} for i in range(5)]
    source = replace(task.source, date_from=None, config={**CONFIG, "max_results": 2})
    [spec] = socrata.plan(source)
    work = replace(task, source=source, kind=spec.kind, params=spec.params)
    with open_portal(work, counted_portal(records)) as (fetch, _, _, calls):
        result = socrata.run(work, fetch)
    assert result.outcome is Outcome.SPLIT
    assert result.expected_count == 5
    assert len(calls) == 2
    assert all(child.scope == "item" for child in result.next_tasks)


def test_probe_reuses_metadata_and_coverage(task, open_portal):
    with open_portal(task, portal()) as (fetch, raw, staging, calls):
        result = socrata.probe(f"{BASE}/api/views/{DATASET}.json", fetch)
    assert result.ok and result.access == "public"
    assert result.config["dataset_id"] == DATASET
    assert result.config["date_field"] == "issued_date"
    assert result.earliest_date == "2020-01-01"
    assert result.reported_total == 3
    assert result.issuer_hint == "Fixture City"
    assert raw.put.call_count == staging.insert.call_count == len(calls) == 3


@pytest.mark.parametrize("truncate", [False, True])
def test_snapshot_pages_keep_null_and_future_rows(task, open_portal, truncate):
    records = [
        {":id": "row-z", "event_time": None},
        {":id": "row-a", "event_time": "2010-01-01"},
        {":id": "row-q", "event_time": "2099-01-01"},
    ]
    source = replace(
        task.source,
        config={k: v for k, v in CONFIG.items() if k != "date_field"},
        date_from=None,
    )
    [spec] = socrata.plan(source)
    assert spec.kind == "snapshot"
    work = replace(task, source=source, kind=spec.kind, params=spec.params)
    with open_portal(work, counted_portal(records, truncate=truncate)) as (
        fetch,
        _,
        _,
        calls,
    ):
        result = socrata.run(work, fetch)
    assert result.outcome is (Outcome.RETRY if truncate else Outcome.DONE)
    assert result.expected_count == 3
    assert result.saved_count == (2 if truncate else 3)
    assert calls[0].request.url.params["$select"] == "count(*) AS total"
    assert "$where" not in calls[0].request.url.params
    pages = calls[1:]
    assert [p.request.url.params["$offset"] for p in pages] == ["0", "2"]
    assert all(p.request.url.params["$order"] == ":id ASC" for p in pages)
    assert all("$where" not in p.request.url.params for p in pages)
    assert all(p.request.url.params["$limit"] == "2" for p in pages)
    assert [r for page in pages for r in page.response.json()] == (
        records[:-1] if truncate else records
    )


def test_plans_and_collects_null_dates(task, open_portal):
    records = [{":id": "row-1", "issued_date": None}, {":id": "row-2"}]
    specs = socrata.plan(task.source)
    assert "undated" in {spec.kind for spec in specs}
    spec = next(spec for spec in specs if spec.kind == "undated")
    work = replace(task, kind=spec.kind, params=spec.params)
    with open_portal(work, portal(records=records)) as (fetch, _, _, calls):
        result = socrata.run(work, fetch)
    assert result.outcome is Outcome.DONE
    assert result.saved_count == result.expected_count == len(records)
    assert all(c.request.url.params["$where"] == "issued_date IS NULL" for c in calls)


@pytest.mark.parametrize("kind", ["undated", "snapshot"])
def test_id_partitions_collect_whole_snapshots_or_null_dates(task, open_portal, kind):
    undated = [{":id": key} for key in ["z", "a", "y", "b", "x"]]
    records = [*RECORDS, *undated, {":id": "future", "issued_date": "2099-01-01"}]
    source = replace(
        task.source,
        config={**CONFIG, "max_results": 2},
        date_from=None if kind == "snapshot" else task.source.date_from,
    )
    specs = socrata.plan(source)
    pending = [(None, next(spec for spec in specs if spec.kind == kind))]
    downloaded = []
    evidence = []
    while pending:
        parent_id, spec = pending.pop(0)
        work = replace(
            task,
            source=source,
            kind=spec.kind,
            params=spec.params,
            task_id=len(evidence) + 1,
            parent_task_id=parent_id,
        )
        with open_portal(work, counted_portal(records)) as (fetch, _, _, calls):
            result = socrata.run(work, fetch)
        evidence.append(
            {
                "task_id": work.task_id,
                "parent_task_id": parent_id,
                "kind": work.kind,
                "params": work.params,
                "status": result.outcome.value,
                "expected_count": result.expected_count,
                "saved_count": result.saved_count,
                "month_counts": result.month_counts,
            }
        )
        if result.outcome is Outcome.SPLIT:
            assert len(result.next_tasks) == 2
            pending.extend((work.task_id, child) for child in result.next_tasks)
            assert all("*," not in c.request.url.params["$select"] for c in calls)
        else:
            assert result.outcome is Outcome.DONE
            assert result.saved_count == result.expected_count <= 2
            downloaded.extend(
                r[":id"]
                for c in calls
                if c.request.url.params["$select"].startswith("*")
                for r in c.response.json()
            )
    expected = records if kind == "snapshot" else undated
    assert sorted(downloaded) == sorted(r[":id"] for r in expected)
    if kind == "snapshot":
        checks = evaluate_checks(evidence, None, None, reconciliation_plan=specs)
        assert all(check.passed for check in checks), checks


def test_reconciliation_counts_both_excluded_date_ranges(
    task, open_portal, monkeypatch
):
    monkeypatch.setenv("BACKFILL_AS_OF", "2020-01-02")
    records = [
        {":id": "before", "issued_date": "2019-12-31T23:59:59"},
        {":id": "start", "issued_date": "2020-01-01T00:00:00"},
        {":id": "end", "issued_date": "2020-01-02T23:59:59"},
        {":id": "after", "issued_date": "2020-01-03T00:00:00"},
        {":id": "later", "issued_date": "2099-01-01T00:00:00"},
        {":id": "pending"},
    ]
    collected = []
    outcomes = {}
    for spec in socrata.plan(task.source):
        work = replace(task, kind=spec.kind, params=spec.params)
        with open_portal(work, counted_portal(records)) as (fetch, _, _, calls):
            outcome = socrata.run(work, fetch)
        assert outcome.outcome is Outcome.DONE
        outcomes[spec.kind] = outcome
        collected.extend(
            r[":id"]
            for call in calls
            if call.request.url.params["$select"] == "*, :id"
            for r in call.response.json()
        )
    assert sorted(collected) == ["end", "pending", "start"]
    assert outcomes["reconcile"].reconciliation == {
        "unfiltered_total": 6,
        "before_date_from": 1,
        "after_cutoff": 2,
    }


def test_plan_clamps_to_cutoff_and_snapshots_without_a_window(task, monkeypatch):
    monkeypatch.setenv("BACKFILL_AS_OF", "2020-01-10")
    specs = socrata.plan(task.source)
    assert [spec.kind for spec in specs] == ["window", "undated", "reconcile"]
    assert specs[0].scope == "source"
    assert specs[0].params == {"from": "2020-01-01", "to": "2020-01-10"}
    assert specs[0].host == task.source.host
    for start in [date(2020, 1, 11), None]:
        [spec] = socrata.plan(replace(task.source, date_from=start))
        assert spec.kind == "snapshot"


@pytest.mark.connector_check("done")
def test_count_then_ordered_pages_save_original_bytes_and_provenance(task, open_portal):
    with open_portal(task, portal()) as (fetch, raw, staging, calls):
        result = socrata.run(task, fetch)
    assert result.outcome is Outcome.DONE
    assert result.saved_count == result.expected_count == 3
    assert result.month_counts == {"2020-01": 3}
    assert len(calls) == raw.put.call_count == staging.insert.call_count == 3
    assert calls[0].request.url.params["$select"] == "count(*) AS total"
    for offset, call in zip((0, 2), calls[1:], strict=True):
        query = call.request.url.params
        assert query["$order"] == ":id ASC"
        assert query["$select"] == "*, :id"
        assert query["$offset"] == str(offset)
        assert query["$limit"] == "2"
        assert (
            query["$where"]
            == "issued_date >= '2020-01-01T00:00:00' AND issued_date < '2020-01-03T00:00:00'"
        )
    for staged, call in zip(staging.insert.call_args_list, calls, strict=True):
        record = staged.args[0]
        assert (
            record.connector == "socrata"
            and record.connector_version == socrata.version
        )
        assert record.task_id == task.task_id
        assert record.bytes == len(call.response.content)
        assert {
            key: str(value) for key, value in record.request_params.items()
        } == dict(call.request.url.params)
        assert record.sha256 == sha256(call.response.content).hexdigest()


@pytest.mark.parametrize(
    "fault,outcome",
    [
        pytest.param(
            "rate_limit", Outcome.RETRY, marks=pytest.mark.connector_check("rate_limit")
        ),
        pytest.param(
            "unavailable",
            Outcome.RETRY,
            marks=pytest.mark.connector_check("unavailable"),
        ),
        pytest.param(
            "login", Outcome.BLOCKED, marks=pytest.mark.connector_check("login")
        ),
        pytest.param(
            "captcha", Outcome.BLOCKED, marks=pytest.mark.connector_check("captcha")
        ),
        pytest.param("gone", Outcome.GONE, marks=pytest.mark.connector_check("gone")),
        pytest.param(
            "missing_fields",
            Outcome.BROKEN,
            marks=pytest.mark.connector_check("missing_fields"),
        ),
        pytest.param(
            "fake_success",
            Outcome.RETRY,
            marks=pytest.mark.connector_check("fake_success"),
        ),
    ],
)
def test_faults_map_through_worker_and_never_store_invalid_bodies(
    task, open_portal, fault, outcome
):
    with open_portal(task, portal(fault=fault)) as (fetch, raw, staging, _):
        with pytest.raises(
            (BlockedError, GoneError, RateLimitedError, ShapeError, TemporaryError)
        ) as error:
            socrata.run(task, fetch)
        result = from_fetch_error(error.value)
    assert result.outcome is outcome and result.note
    if fault in {"rate_limit", "unavailable"}:
        assert result.retry_after_s == 3
    raw.put.assert_not_called()
    staging.insert.assert_not_called()


@pytest.mark.connector_check("counts")
def test_truncated_pages_return_observed_and_reported_count(task, open_portal):
    with open_portal(task, portal(truncate=True)) as (fetch, raw, staging, _):
        result = socrata.run(task, fetch)
    assert result.outcome is Outcome.RETRY
    assert (result.saved_count, result.expected_count) == (2, 3)
    assert result.note
    assert raw.put.call_count == staging.insert.call_count == 3


@pytest.mark.connector_check("split")
def test_large_count_splits_without_downloading_records(task, open_portal):
    with open_portal(task, portal(total=11)) as (fetch, raw, staging, calls):
        result = socrata.run(task, fetch)
    assert result.outcome is Outcome.SPLIT
    assert [child.params for child in result.next_tasks] == [
        {"from": "2020-01-01", "to": "2020-01-01"},
        {"from": "2020-01-02", "to": "2020-01-02"},
    ]
    assert result.expected_count == 11 and result.note
    assert len(calls) == raw.put.call_count == staging.insert.call_count == 1


@pytest.mark.connector_check("split_coverage")
def test_split_children_exactly_cover_generated_windows(task, open_portal, monkeypatch):
    monkeypatch.setenv("BACKFILL_AS_OF", "2025-01-01")

    @settings(max_examples=40, deadline=None, derandomize=True)
    @given(offset=st.integers(0, 1000), span=st.integers(1, 1000))
    def check(offset, span):
        start = date(2010, 1, 1) + timedelta(days=offset)
        end = start + timedelta(days=span)
        parent = replace(
            task,
            params={
                "from": start.isoformat(),
                "to": end.isoformat(),
                "permit_type": "building",
            },
        )
        with open_portal(parent, portal(total=11)) as (fetch, *_):
            result = socrata.run(parent, fetch)
        assert result.outcome is Outcome.SPLIT
        cursor = start
        for child in result.next_tasks:
            first, last = (
                date.fromisoformat(child.params["from"]),
                date.fromisoformat(child.params["to"]),
            )
            assert first == cursor and first <= last <= end
            assert child.params["permit_type"] == "building"
            assert (child.host, child.lane, child.priority) == (
                parent.host,
                parent.lane,
                parent.priority,
            )
            cursor = last + timedelta(days=1)
        assert cursor == end + timedelta(days=1)

    check()


def test_single_day_above_cap_is_broken(task, open_portal):
    task = replace(task, params={"from": "2020-01-01", "to": "2020-01-01"})
    with open_portal(task, portal(total=11)) as (fetch, _, _, calls):
        result = socrata.run(task, fetch)
    assert result.outcome is Outcome.BROKEN and result.note
    assert result.expected_count == 11 and len(calls) == 1


@pytest.mark.parametrize(
    "records",
    [
        [{"issued_date": "2020-01-01"}],
        [{":id": "1"}],
        [{":id": "1", "issued_date": "invalid"}],
        [{":id": "1", "issued_date": "2020-02-01"}],
        [RECORDS[0], RECORDS[0]],
        [RECORDS[0], RECORDS[1], RECORDS[0]],
    ],
)
def test_invalid_records_never_reach_storage(task, open_portal, records):
    with (
        open_portal(task, portal(records=records)) as (fetch, raw, staging, _),
        pytest.raises(ShapeError),
    ):
        socrata.run(task, fetch)
    expected = 2 if len(records) == 3 else 1
    assert raw.put.call_count == staging.insert.call_count == expected


def test_zero_count_still_validates_an_empty_record_page(task, open_portal):
    with open_portal(task, portal(records=[])) as (fetch, _, _, calls):
        result = socrata.run(task, fetch)
    assert result.outcome is Outcome.DONE
    assert result.saved_count == result.expected_count == 0
    assert len(calls) == 2 and json.loads(calls[-1].response.content) == []


def test_full_final_page_is_followed_by_an_empty_page(task, open_portal):
    with open_portal(task, portal(records=RECORDS[:2])) as (fetch, _, _, calls):
        result = socrata.run(task, fetch)
    assert result.outcome is Outcome.DONE
    assert result.saved_count == result.expected_count == 2
    assert calls[-1].request.url.params["$offset"] == "2"
    assert json.loads(calls[-1].response.content) == []


@pytest.mark.connector_check("counts")
def test_more_records_than_reported_is_counted_retry(task, open_portal):
    with open_portal(task, portal(total=2)) as (fetch, _, _, _):
        result = socrata.run(task, fetch)
    assert result.outcome is Outcome.RETRY and result.note
    assert (result.saved_count, result.expected_count) == (3, 2)


def test_response_bodies_close_before_requesting_next_page(
    task, open_portal, monkeypatch
):
    bodies = []
    with open_portal(task, portal()) as (fetch, _, _, _):
        get = fetch.get

        def tracked_get(*args, **kwargs):
            assert all(body.closed for body in bodies)
            page = get(*args, **kwargs)
            bodies.append(page.body)
            return page

        monkeypatch.setattr(fetch, "get", tracked_get)
        assert socrata.run(task, fetch).outcome is Outcome.DONE
        assert len(bodies) == 3 and all(body.closed for body in bodies)


@pytest.mark.parametrize(
    "config",
    [
        {**CONFIG, "date_field": None},
        {**CONFIG, "date_field": "issued_date; DROP"},
        {**CONFIG, "dataset_id": "wrong"},
        {**CONFIG, "base_url": "http://user:pass@portal.test"},
        {**CONFIG, "page_size": 0},
        {**CONFIG, "max_results": True},
    ],
)
def test_invalid_config_rejected_without_io(task, config):
    fetch = Mock()
    with pytest.raises(ShapeError):
        socrata.run(replace(task, source=replace(task.source, config=config)), fetch)
    fetch.get.assert_not_called()


def test_stale_task_cannot_exceed_cutoff(task, monkeypatch):
    monkeypatch.setenv("BACKFILL_AS_OF", "2020-01-01")
    fetch = Mock()
    result = socrata.run(task, fetch)
    assert result.outcome is Outcome.BROKEN and "BACKFILL_AS_OF" in result.note
    fetch.get.assert_not_called()
