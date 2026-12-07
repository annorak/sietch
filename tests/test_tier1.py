from datetime import date

import pytest
from psycopg.rows import class_row

from permits.checks.tier1 import evaluate_checks, run_tier1
from permits.core.models import Outcome, Result, Source, TaskSpec
from permits.db.queue import Queue

pytest_plugins = ("test_migrations",)


def task(task_id=1, start="2020-01-01", end="2020-03-31", count=100, **kwargs):
    return {
        "task_id": task_id,
        "parent_task_id": None,
        "params": {"from": start, "to": end},
        "status": "done",
        "saved_count": count,
        "expected_count": count,
        "month_counts": {"2020-01": 50, "2020-03": 50},
        **kwargs,
    }


def checks(tasks, **kwargs):
    return {
        result.name: result
        for result in evaluate_checks(
            tasks, date(2020, 1, 1), date(2020, 3, 31), **kwargs
        )
    }


def test_empty_month_uses_adjacent_month_average_and_config():
    assert not checks([task()])["empty_months"].passed
    assert checks([task()], empty_month_neighbor_threshold=51)["empty_months"].passed


def test_missing_month_evidence_does_not_pass():
    assert not checks([task(month_counts=None)])["empty_months"].passed


@pytest.mark.parametrize("start", ["2020-01-15", "2019-12-31"])
def test_gaps_and_overlaps_fail(start):
    assert not checks([task(start=start)])["window_coverage"].passed


def test_split_parent_count_and_oid_children_are_reconciled():
    parent = task(status="split", saved_count=None, month_counts=None)
    children = [
        task(
            task_id=n,
            parent_task_id=1,
            count=50,
            month_counts={"2020-01": 25, "2020-03": 25},
        )
        for n in (2, 3)
    ]
    for child, bounds in zip(children, ((1, 50), (51, 100))):
        child["params"].update(oid_min=bounds[0], oid_max=bounds[1])
    results = checks([parent, *children])
    assert results["window_coverage"].passed
    assert results["slice_counts"].passed
    children[0]["saved_count"] = 49
    assert not checks([parent, *children])["slice_counts"].passed


def test_no_tasks_does_not_pass():
    assert not any(result.passed for result in checks([]).values())


def test_task_states_distinguishes_missing_items_from_cancelled_siblings():
    tasks = [
        task(
            1, status="dead", scope="item", outcome="retry", last_error="lease expired"
        ),
        task(2, status="dead", scope="item", outcome=None, stopped_by_task_id=1),
        task(3, status="dead", scope="item", outcome=None, last_error="source_stopped"),
    ]
    verdict = checks(tasks)["task_states"]
    assert not verdict.passed
    assert verdict.details["unresolved_task_ids"] == [1, 2, 3]
    assert verdict.details["excluded_by_reason"] == {
        "exhausted": 1,
        "source_stopped": 2,
    }
    assert [row["task_id"] for row in verdict.details["missing_items"]] == [1]


def test_long_pagination_chain_completes_without_recursive_partition_checks():
    pages = [
        task(
            task_id=n,
            parent_task_id=n - 1 if n > 1 else None,
            kind="page",
            params={"url": f"https://archive.test/?page={n}"},
            count=1,
            month_counts=None,
        )
        for n in range(1, 1501)
    ]
    assert all(result.passed for result in checks(pages).values())


def test_task_states_reports_link_exclusions_separately_from_records():
    tasks = [
        task(1, reconciliation={"excluded_links_depth": 2, "unfiltered_total": 20}),
        task(
            2, reconciliation={"excluded_links_depth": 1, "excluded_links_keyword": 3}
        ),
        task(
            3,
            status="dead",
            scope="item",
            outcome="gone",
            last_error="HTTP 404",
            reconciliation={"excluded_links_keyword": 20},
        ),
    ]
    verdict = checks(tasks)["task_states"]
    evidence = verdict.details
    assert not verdict.passed
    assert evidence["unresolved_task_ids"] == [3]
    assert evidence["excluded_links_by_reason"] == {"depth": 3, "keyword": 3}
    assert evidence["excluded_by_reason"] == {"gone": 1}
    assert [item["task_id"] for item in evidence["missing_items"]] == [3]


def test_listing_completion_persists_link_exclusions(db):
    db.execute("UPDATE sources SET platform='pdf_listing', host='example.test'")
    queue = Queue(db, max_claim_seconds=3600, on_source_finished=run_tier1)
    with db.cursor(row_factory=class_row(Source)) as cursor:
        source = cursor.execute("SELECT * FROM sources").fetchone()
    queue.enqueue(source, [TaskSpec("page", {"url": "https://example.test/reports"})])
    work = queue.claim("http", "worker")
    assert queue.finish(
        work,
        Result(Outcome.DONE, reconciliation={"excluded_links_keyword": 2}),
    )
    assert db.execute(
        "SELECT reconciliation FROM tasks WHERE task_id=%s", (work.task_id,)
    ).fetchone()[0] == {"excluded_links_keyword": 2}
    assert db.execute(
        "SELECT details->'excluded_links_by_reason' FROM completeness_checks "
        "WHERE check_name='task_states' ORDER BY check_id DESC LIMIT 1"
    ).fetchone()[0] == {"keyword": 2}


def test_malformed_pdf_item_keeps_cell_partial(db):
    from unittest.mock import Mock

    from permits.connectors import pdf_listing
    from permits.fetch.fetcher import Fetcher

    db.execute(
        "UPDATE sources SET platform='pdf_listing', host='example.test', "
        'config=\'{"url":"https://example.test/reports"}\', '
        "date_from='2020-01-01', date_to='2020-01-31'"
    )
    db.execute(
        "INSERT INTO cells (issuer_id, permit_type) VALUES ('city', 'test_type')"
    )
    db.execute("INSERT INTO source_cells VALUES ('portal', 'city', 'test_type')")
    queue = Queue(db, max_claim_seconds=3600, on_source_finished=run_tier1)
    with db.cursor(row_factory=class_row(Source)) as cursor:
        source = cursor.execute("SELECT * FROM sources").fetchone()
    queue.enqueue(
        source,
        [TaskSpec("page", {"url": "https://example.test/reports", "visited": []})],
    )
    page = queue.claim("http", "worker")
    assert queue.finish(
        page,
        Result(
            Outcome.DONE,
            next_tasks=[
                TaskSpec(
                    "file", {"url": "https://example.test/good.pdf"}, scope="item"
                ),
                TaskSpec(
                    "invalid_link",
                    {
                        "listing_task_id": page.task_id,
                        "reason": "report",
                        "link_index": 1,
                    },
                    scope="item",
                ),
            ],
        ),
    )
    good = queue.claim("http", "worker")
    assert good.kind == "file"
    assert queue.finish(good, Result(Outcome.DONE))
    failed = queue.claim("http", "worker")
    assert failed.kind == "invalid_link" and failed.scope == "item"
    fetch = Mock(spec=Fetcher)
    assert queue.finish(failed, pdf_listing.run(failed, fetch))
    fetch.get.assert_not_called()
    assert db.execute("SELECT status FROM sources").fetchone() == ("active",)
    status, evidence = db.execute("SELECT status,evidence FROM cells").fetchone()
    assert status == "partial"
    [missing] = evidence["tier1"]["missing_items"]["portal"]
    assert missing["task_id"] == failed.task_id
    assert missing["kind"] == "invalid_link" and missing["outcome"] == "broken"


@pytest.mark.parametrize("reviewed", [False, True])
def test_file_archives_need_reviewed_history_even_after_every_download(reviewed):
    bundle = task(
        kind="files",
        params={},
        status="split",
        saved_count=None,
        expected_count=None,
        month_counts=None,
    )
    files = [
        task(
            task_id=n,
            parent_task_id=1,
            kind="file",
            params={},
            saved_count=None,
            expected_count=None,
            month_counts=None,
        )
        for n in (2, 3)
    ]
    results = evaluate_checks(
        [bundle, *files], date(2020, 1, 1) if reviewed else None, date(2020, 3, 31)
    )
    assert [r.name for r in results if not r.passed] == (
        [] if reviewed else ["window_coverage"]
    )
    assert (
        next(r for r in results if r.name == "empty_months").details["applicable"]
        is False
    )


@pytest.mark.parametrize("start", [None, date(2020, 1, 1)])
def test_limited_snapshot_finishes_only_after_all_files_and_remains_partial(db, start):
    from psycopg.types.json import Jsonb

    urls = ["https://example.test/one.csv", "https://example.test/two.csv"]
    gap = "Earlier permits are held in a separate register"
    config = {"urls": urls, "format": "csv", "bulk_review": {"history_gap": gap}}
    end = date(2020, 1, 31)
    db.execute(
        "UPDATE sources SET platform='bulk_file', host='example.test', "
        "config=%s, date_from=%s, date_to=%s",
        (Jsonb(config), start, end),
    )
    db.execute("INSERT INTO cells (issuer_id,permit_type) VALUES ('city','test_type')")
    db.execute("INSERT INTO source_cells VALUES ('portal','city','test_type')")
    q = Queue(db, max_claim_seconds=3600, on_source_finished=run_tier1)
    with db.cursor(row_factory=class_row(Source)) as cur:
        source = cur.execute("SELECT * FROM sources").fetchone()
    for url in urls:
        q.enqueue(source, [TaskSpec("file", {"url": url, "format": "csv"})])
        assert q.finish(q.claim("http", "worker"), Result(Outcome.DONE))
        result = {r.name: r for r in run_tier1(db, "portal")}
        if url == urls[0]:
            assert result["window_coverage"].details["missing_files"] == urls[1:]
            assert not result["window_coverage"].passed
    assert all(r.passed for r in result.values())
    assert db.execute("SELECT status FROM sources").fetchone() == ("done",)
    assert db.execute(
        "SELECT status,covered_from,covered_to,reason FROM cells"
    ).fetchone() == (
        "partial",
        start,
        end if start else None,
        gap,
    )


def test_worker_completion_persists_checks_and_cell_coverage(db, monkeypatch):
    monkeypatch.setenv("BACKFILL_AS_OF", "2020-01-31")
    db.execute(
        """UPDATE sources SET config='{"date_field":"issued"}', host='example.test',
        date_from='2020-01-01', date_to='2020-01-31'"""
    )
    db.execute(
        "INSERT INTO cells (issuer_id, permit_type) VALUES ('city', 'test_type')"
    )
    db.execute("INSERT INTO source_cells VALUES ('portal', 'city', 'test_type')")
    queue = Queue(db, max_claim_seconds=3600, on_source_finished=run_tier1)
    with db.cursor(row_factory=class_row(Source)) as cursor:
        snapshot = cursor.execute("SELECT * FROM sources").fetchone()
    bounds = {"date_field": "issued", "date_from": "2020-01-01", "as_of": "2020-01-31"}
    queue.enqueue(
        snapshot,
        [
            TaskSpec("window", {"from": "2020-01-01", "to": "2020-01-31"}),
            TaskSpec("undated", bounds),
            TaskSpec("reconcile", bounds),
        ],
    )
    outcomes = {
        "window": Result(Outcome.DONE, saved_count=3, expected_count=3),
        "undated": Result(Outcome.DONE, saved_count=1, expected_count=1),
        "reconcile": Result(
            Outcome.DONE,
            reconciliation={
                "unfiltered_total": 9,
                "before_date_from": 2,
                "after_cutoff": 3,
            },
        ),
    }
    for _ in range(3):
        work = queue.claim("http", "worker")
        assert work is not None
        assert queue.finish(work, outcomes[work.kind])
    assert db.execute("SELECT status FROM sources").fetchone() == ("done",)
    assert db.execute(
        "SELECT status,covered_from,covered_to FROM cells"
    ).fetchone() == ("covered", date(2020, 1, 1), date(2020, 1, 31))
    assert db.execute(
        "SELECT count(*) FROM completeness_checks WHERE passed"
    ).fetchone() == (5,)
    assert db.execute(
        "SELECT details->'after_cutoff', details->'undated_rows' FROM completeness_checks WHERE check_name='total_reconciles'"
    ).fetchone() == (3, 1)


def test_paused_source_is_not_completed(db):
    db.execute("UPDATE sources SET status='paused'")
    results = run_tier1(db, "portal")
    assert not all(result.passed for result in results)
    assert db.execute("SELECT status FROM sources").fetchone() == ("paused",)


def test_socrata_cannot_finish_with_only_matching_dated_counts(db, monkeypatch):
    monkeypatch.setenv("BACKFILL_AS_OF", "2020-01-31")
    db.execute(
        """UPDATE sources SET config='{"date_field":"issued"}',
        date_from='2020-01-01', date_to='2020-01-31', host='example.test'"""
    )
    with db.cursor(row_factory=class_row(Source)) as cursor:
        source = cursor.execute("SELECT * FROM sources").fetchone()
    queue = Queue(db, max_claim_seconds=3600, on_source_finished=run_tier1)
    queue.enqueue(
        source, [TaskSpec("window", {"from": "2020-01-01", "to": "2020-01-31"})]
    )
    work = queue.claim("http", "worker")
    assert queue.finish(work, Result(Outcome.DONE, saved_count=3, expected_count=3))
    assert db.execute("SELECT status FROM sources").fetchone() == ("active",)
    assert db.execute(
        "SELECT passed FROM completeness_checks WHERE check_name='total_reconciles'"
    ).fetchone() == (False,)


@pytest.fixture
def reconciled_windows():
    bounds = {"as_of": "2020-03-31", "date_from": "2020-01-01", "date_field": "issued"}
    window = task(kind="window", count=3, month_counts={"2020-01": 3})
    undated = task(2, kind="undated", params=bounds, count=2, month_counts=None)
    evidence = task(
        3,
        kind="reconcile",
        params=bounds,
        expected_count=None,
        saved_count=None,
        month_counts=None,
        reconciliation={
            "unfiltered_total": 12,
            "before_date_from": 3,
            "after_cutoff": 4,
        },
    )
    tasks = [window, undated, evidence]
    return [TaskSpec(t["kind"], t["params"].copy()) for t in tasks], tasks


def test_total_reconciles_records_downloads_and_both_exclusions(reconciled_windows):
    plan, tasks = reconciled_windows
    result = checks(tasks, reconciliation_plan=plan)["total_reconciles"]
    assert result.passed
    assert {
        k: result.details[k]
        for k in (
            "unfiltered_total",
            "dated_rows",
            "undated_rows",
            "before_date_from",
            "after_cutoff",
        )
    } == {
        "unfiltered_total": 12,
        "dated_rows": 3,
        "undated_rows": 2,
        "before_date_from": 3,
        "after_cutoff": 4,
    }


@pytest.mark.parametrize(
    "missing",
    [
        "window",
        "undated",
        "reconcile",
        "unfiltered_total",
        "before_date_from",
        "after_cutoff",
    ],
)
def test_total_reconciles_requires_evidence_even_for_empty_slices(
    reconciled_windows, missing
):
    plan, tasks = reconciled_windows
    for t in tasks[:2]:
        t.update(saved_count=0, expected_count=0, month_counts={})
    counts = tasks[-1]["reconciliation"]
    counts.update(dict.fromkeys(counts, 0))
    if missing in counts:
        del counts[missing]
    else:
        tasks = [t for t in tasks if t["kind"] != missing]
    assert not checks(tasks, reconciliation_plan=plan)["total_reconciles"].passed


@pytest.mark.parametrize(
    "mutation", ["mismatch", "stale", "leaf_missing", "mixed_snapshot"]
)
def test_total_reconciles_rejects_inconsistent_tasks(reconciled_windows, mutation):
    plan, tasks = reconciled_windows
    parent = tasks[1]
    parent.update(status="split", saved_count=None)
    tasks.extend(
        task(
            i,
            parent_task_id=2,
            kind="undated",
            params=parent["params"] | bounds,
            count=1,
        )
        for i, bounds in [(4, {"id_before": "b"}), (5, {"id_from": "b"})]
    )
    assert checks(tasks, reconciliation_plan=plan)["total_reconciles"].passed
    if mutation == "mismatch":
        tasks[2]["reconciliation"]["unfiltered_total"] += 1
    elif mutation == "stale":
        tasks[2]["params"] = tasks[2]["params"] | {"as_of": "2020-03-30"}
    elif mutation == "leaf_missing":
        tasks[-1]["status"] = "dead"
    else:
        tasks.append(task(6, kind="snapshot", params={"as_of": "2020-03-31"}, count=0))
    assert not checks(tasks, reconciliation_plan=plan)["total_reconciles"].passed


def test_counted_snapshot_needs_no_dates_and_requires_full_export():
    params = {"as_of": "2020-03-31"}
    plan = [TaskSpec("snapshot", params)]
    snapshot = task(kind="snapshot", params=params, count=4, month_counts=None)
    assert all(
        r.passed
        for r in evaluate_checks([snapshot], None, None, reconciliation_plan=plan)
    )
    snapshot["saved_count"] = 3
    assert not checks([snapshot], reconciliation_plan=plan)["total_reconciles"].passed


def test_replanned_arcgis_snapshot_supersedes_completed_upper_bound(db, monkeypatch):
    from permits.cli.source_operations import plan_source

    cutoff = date(2020, 3, 31)
    monkeypatch.setenv("BACKFILL_AS_OF", cutoff.isoformat())
    db.execute(
        """UPDATE sources SET platform='arcgis', host='example.test', date_to='2020-03-01',
        config='{"date_field":"issued","layer_url":"https://example.test/FeatureServer/0"}'"""
    )
    with db.cursor(row_factory=class_row(Source)) as cur:
        source = cur.execute("SELECT * FROM sources").fetchone()
    queue = Queue(db, max_claim_seconds=3600)
    queue.enqueue(
        source,
        [TaskSpec("snapshot", {"to": "2020-03-01", "as_of": cutoff.isoformat()})],
    )
    assert queue.finish(
        queue.claim("http", "v2"), Result(Outcome.DONE, expected_count=2, saved_count=2)
    )
    assert not next(
        r for r in run_tier1(db, "portal") if r.name == "total_reconciles"
    ).passed
    db.execute("UPDATE sources SET status='done'")
    assert plan_source(db, "portal", queue, cutoff).added == 1
    full = queue.claim("http", "v3")
    assert full.params == {"as_of": cutoff.isoformat()}
    assert queue.finish(full, Result(Outcome.DONE, expected_count=5, saved_count=5))
    results = {r.name: r for r in run_tier1(db, "portal")}
    assert results["total_reconciles"].passed, results["total_reconciles"].details
    assert results["total_reconciles"].details["snapshot_rows"] == 5
    assert db.execute("SELECT status FROM sources").fetchone() == ("done",)

    db.execute("UPDATE tasks SET saved_count=1 WHERE kind='snapshot' AND params ? 'to'")
    assert not next(
        r for r in run_tier1(db, "portal") if r.name == "total_reconciles"
    ).passed


@pytest.mark.parametrize("outcome", [Outcome.BROKEN, Outcome.GONE, Outcome.BLOCKED])
def test_item_escalation_preserves_cell_gaps_and_source_verdict(db, outcome):
    from permits.checks.tier1 import refresh_cells
    from permits.cli.recovery import recover_tasks
    from permits.cli.source_operations import set_source_paused

    db.execute(
        "UPDATE sources SET host='example.test', date_from='2020-01-01', date_to='2020-01-12'"
    )
    db.execute(
        "INSERT INTO cells(issuer_id,permit_type,status) VALUES ('city','test_type','searching')"
    )
    db.execute("INSERT INTO source_cells VALUES ('portal','city','test_type')")
    queue = Queue(db, max_claim_seconds=3600, on_source_finished=run_tier1)
    with db.cursor(row_factory=class_row(Source)) as cur:
        source = cur.execute(
            "SELECT * FROM sources WHERE source_id='portal'"
        ).fetchone()
    windows = [
        TaskSpec(
            "window",
            {"from": f"2020-01-{day:02}", "to": f"2020-01-{day:02}"},
            priority=day,
            scope="item",
        )
        for day in range(1, 13)
    ]
    queue.enqueue(source, windows)
    assert queue.finish(
        queue.claim("http", "worker"),
        Result(Outcome.DONE, saved_count=1, expected_count=1),
    )
    missing = []
    for _ in range(10):
        failed = queue.claim("http", "worker")
        missing.append(failed.task_id)
        assert queue.finish(failed, Result(outcome, note="item unavailable"))
    assert db.execute(
        "SELECT status FROM sources WHERE source_id='portal'"
    ).fetchone() == (outcome.value,)

    def check_cell():
        return db.execute(
            "SELECT status,covered_from,covered_to,evidence #> '{tier1,missing_items,portal}' FROM cells"
        ).fetchone()

    if outcome is Outcome.BLOCKED:
        assert check_cell()[0] == "blocked"
        assert db.execute("SELECT count(*) FROM records_requests").fetchone() == (1,)
        set_source_paused(
            db, "portal", paused=False, reason="Publisher restored access"
        )
        assert check_cell()[0] == "partial"
        return
    status, start, end, items = check_cell()
    assert (status, start, end) == ("partial", None, None)
    assert [item["task_id"] for item in items] == missing
    # A later check of another source sharing this cell keeps both contributions.
    db.execute(
        "INSERT INTO sources(source_id,issuer_id,platform,config,status,date_from,date_to) "
        "VALUES ('other','city','socrata','{}','done','2021-01-01','2021-01-31')"
    )
    db.execute("INSERT INTO source_cells VALUES ('other','city','test_type')")
    refresh_cells(db, "other")
    assert check_cell() == ("partial", date(2021, 1, 1), date(2021, 1, 31), items)
    set_source_paused(
        db, "portal", paused=False, reason="Publisher repaired the archive"
    )
    assert recover_tasks(db, task_id=missing[0]) == missing[:1]
    assert queue.finish(
        queue.claim("http", "worker"),
        Result(Outcome.DONE, saved_count=1, expected_count=1),
    )
    assert [item["task_id"] for item in check_cell()[3]] == missing[1:]


def test_shared_coverage_is_recomputed_after_contributor_fails(db):
    from permits.checks.tier1 import refresh_cells

    db.execute(
        "UPDATE sources SET status='done', date_from='2020-01-01', date_to='2020-03-31'"
    )
    db.execute(
        "INSERT INTO sources (source_id,issuer_id,platform,config,status,date_from,date_to) VALUES ('other','city','bulk_file','{}','done','2020-03-01','2020-12-31')"
    )
    db.execute("INSERT INTO cells (issuer_id,permit_type) VALUES ('city','test_type')")
    db.execute(
        "INSERT INTO source_cells SELECT source_id,'city','test_type' FROM sources"
    )
    refresh_cells(db, "portal")
    assert db.execute(
        "SELECT status,covered_from,covered_to FROM cells"
    ).fetchone() == ("covered", date(2020, 1, 1), date(2020, 12, 31))
    # A failed recheck must remove the Jan-Feb interval formerly supplied by portal.
    run_tier1(db, "portal")
    assert db.execute(
        "SELECT status,covered_from,covered_to FROM cells"
    ).fetchone() == ("covered", date(2020, 3, 1), date(2020, 12, 31))
    db.execute(
        "UPDATE sources SET date_from='2021-01-01',date_to='2021-03-31',status='done' WHERE source_id='portal'"
    )
    db.execute("UPDATE sources SET date_to='2020-11-30' WHERE source_id='other'")
    refresh_cells(db, "portal")
    assert db.execute(
        "SELECT status,covered_from,covered_to FROM cells"
    ).fetchone() == ("partial", None, None)


def test_concurrent_final_windows_complete_once(db, database_url):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    import psycopg

    db.execute(
        "UPDATE sources SET platform='mock', host='example.test', date_from='2020-01-01', date_to='2020-01-31'"
    )
    db.execute("INSERT INTO cells (issuer_id,permit_type) VALUES ('city','test_type')")
    db.execute("INSERT INTO source_cells VALUES ('portal','city','test_type')")
    with db.cursor(row_factory=class_row(Source)) as cursor:
        source = cursor.execute("SELECT * FROM sources").fetchone()
    queue = Queue(db, max_claim_seconds=3600, on_source_finished=run_tier1)
    queue.enqueue(
        source,
        [
            TaskSpec("window", {"from": "2020-01-01", "to": "2020-01-15"}),
            TaskSpec("window", {"from": "2020-01-16", "to": "2020-01-31"}),
        ],
    )
    tasks = [queue.claim("http", f"worker-{n}") for n in range(2)]
    db.commit()
    db.autocommit = True
    barrier = Barrier(2, timeout=10)

    def finish(work):
        with psycopg.connect(database_url, autocommit=True) as peer:
            barrier.wait()
            return Queue(
                peer, max_claim_seconds=3600, on_source_finished=run_tier1
            ).finish(work, Result(Outcome.DONE, saved_count=1, expected_count=1))

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(finish, tasks)) == [True, True]
    assert db.execute("SELECT status FROM sources").fetchone() == ("done",)
    assert db.execute("SELECT status FROM cells").fetchone() == ("covered",)
    assert db.execute("SELECT count(*) FROM completeness_checks").fetchone() == (4,)


@pytest.mark.parametrize(
    ("first_end", "second_start"),
    [("2020-02-14", "2020-02-16"), ("2020-02-15", "2020-02-15")],
)
def test_internal_window_gaps_and_overlaps_fail(first_end, second_start):
    tasks = [task(end=first_end), task(task_id=2, start=second_start)]
    assert not checks(tasks)["window_coverage"].passed


@pytest.mark.parametrize(
    "malformation",
    ["single_child", "filter", "date", "bounds", "nested_bounds", "unfinished", "kind"],
)
def test_malformed_oid_partition_does_not_supply_parent_window(malformation):
    parent = task(status="split", saved_count=None)
    children = [
        task(task_id=2, parent_task_id=1, count=50),
        task(task_id=3, parent_task_id=1, count=50),
    ]
    children[0]["params"].update(oid_min=1, oid_max=50)
    children[1]["params"].update(oid_min=51, oid_max=100)
    if malformation == "single_child":
        children = [children[0]]
        children[0].update(saved_count=100, expected_count=100)
    elif malformation == "filter":
        children[0]["params"]["where"] = "different"
    elif malformation == "date":
        children[0]["params"]["from"] = "2020-01-02"
    elif malformation == "bounds":
        children[0]["params"]["oid_max"] = "50"
    elif malformation == "nested_bounds":
        children[0].update(status="split", saved_count=None)
        grandchildren = [
            task(task_id=4, parent_task_id=2, count=25),
            task(task_id=5, parent_task_id=2, count=25),
        ]
        grandchildren[0]["params"].update(oid_min=1, oid_max=24)
        grandchildren[1]["params"].update(oid_min=25, oid_max=49)
        children.extend(grandchildren)
    elif malformation == "unfinished":
        children[0]["status"] = "running"
    else:
        children[0]["kind"] = "different"
    assert not checks([parent, *children])["window_coverage"].passed


def test_unrelated_identical_windows_still_overlap():
    assert not checks([task(), task(task_id=2)])["window_coverage"].passed


@pytest.mark.parametrize(
    "first_start,zero_start,zero_end,last_start,last_end,expected_pass",
    [
        ("2020-01-01", "2020-03-01", "2020-03-31", "2020-04-01", "2020-04-30", True),
        ("2020-01-15", "2020-02-01", "2020-02-29", "2020-03-01", "2020-03-31", False),
    ],
)
def test_only_calendar_neighbors_are_used_even_if_partial(
    first_start, zero_start, zero_end, last_start, last_end, expected_pass
):
    tasks = [
        task(start=first_start, end="2020-01-31", month_counts=None),
        task(task_id=2, start=zero_start, end=zero_end, count=0, month_counts=None),
        task(task_id=3, start=last_start, end=last_end, month_counts=None),
    ]
    assert checks(tasks)["empty_months"].passed is expected_pass


def test_date_max_window_is_safe():
    tasks = [task(start="9999-12-01", end="9999-12-31", month_counts=None)]
    results = evaluate_checks(tasks, date(9999, 12, 1), date.max)
    assert all(result.passed for result in results)


def test_each_module_must_cover_its_own_window():
    bounds = {"Building": date(2020, 1, 1), "Planning": date(2020, 1, 1)}
    one = task()
    one["params"]["module"] = "Building"
    two = task(task_id=2)
    two["params"]["module"] = "Planning"
    assert checks([one, two], module_bounds=bounds)["window_coverage"].passed
    assert not checks([one], module_bounds=bounds)["window_coverage"].passed
    two["params"]["from"] = "2020-01-03"
    assert not checks([one, two], module_bounds=bounds)["window_coverage"].passed


def test_one_module_cannot_hide_another_modules_empty_month():
    permits = task(
        kind="window",
        params={"module": "permit", "from": "2020-01-01", "to": "2020-03-31"},
        count=200,
        month_counts={"2020-01": 100, "2020-03": 100},
    )
    plans = task(
        task_id=2,
        kind="window",
        params={"module": "plan", "from": "2020-01-01", "to": "2020-03-31"},
        count=3,
        month_counts={"2020-01": 1, "2020-02": 1, "2020-03": 1},
    )
    result = checks([permits, plans])["empty_months"]
    assert not result.passed
    assert result.details["modules"]["permit"]["flagged_months"] == ["2020-02"]
    assert result.details["modules"]["plan"]["flagged_months"] == []


def test_quiet_modules_do_not_combine_into_a_false_empty_month_alarm():
    tasks = [
        task(
            task_id=identity,
            kind="window",
            params={"module": module, "from": "2020-01-01", "to": "2020-03-31"},
            count=80,
            month_counts={"2020-01": 40, "2020-03": 40},
        )
        for identity, module in enumerate(("permit", "plan"), 1)
    ]
    assert checks(tasks)["empty_months"].passed


@pytest.mark.parametrize(
    "evidence_cutoff,expected_pass",
    [("2020-01-31", True), ("2019-12-31", False), (None, False)],
)
def test_only_current_cutoff_zero_evidence_waives_empty_module_windows(
    db, monkeypatch, evidence_cutoff, expected_pass
):
    from psycopg.types.json import Jsonb

    monkeypatch.setenv("BACKFILL_AS_OF", "2020-01-31")
    config = {
        "modules": ["permit", "plan"],
        "module_earliest": {"permit": "2020-01-01"},
        "module_reported_total": {"permit": 1, "plan": 0},
        "module_counts_as_of": evidence_cutoff,
    }
    db.execute(
        "UPDATE sources SET platform='energov',host='example.test',date_from='2020-01-01',date_to='2020-01-31',config=%s",
        (Jsonb(config),),
    )
    with db.cursor(row_factory=class_row(Source)) as cursor:
        source = cursor.execute("SELECT * FROM sources").fetchone()
    queue = Queue(db, max_claim_seconds=3600)
    queue.enqueue(
        source,
        [
            TaskSpec(
                "window", {"from": "2020-01-01", "to": "2020-01-31", "module": "permit"}
            )
        ],
    )
    work = queue.claim("http", "worker")
    assert work is not None
    assert queue.finish(
        work,
        Result(
            Outcome.DONE, saved_count=1, expected_count=1, month_counts={"2020-01": 1}
        ),
    )
    results = {result.name: result for result in run_tier1(db, "portal")}
    assert results["window_coverage"].passed is expected_pass


def test_zero_total_evidence_cannot_override_saved_module_records():
    work = task(
        kind="window",
        params={"from": "2020-01-01", "to": "2020-03-31", "module": "permit"},
    )
    result = checks(
        [work], module_bounds={"permit": date(2020, 1, 1)}, empty_modules={"permit"}
    )
    assert not result["window_coverage"].passed
