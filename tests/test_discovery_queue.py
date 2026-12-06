from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date
from functools import partial
from time import monotonic

import psycopg
import pytest
from psycopg.rows import class_row
from typer.testing import CliRunner

from permits.cli import app
from permits.cli.planning import get_source, plan_source
from permits.core.models import (
    Candidate,
    Outcome,
    Result,
    Source,
    TaskSpec,
    Verification,
)
from permits.db.discovery import verifier_source
from permits.db.queue import Queue

pytest_plugins = ("test_migrations",)
CUTOFF = date(2026, 11, 30)


@pytest.fixture
def discovery_queue(db):
    db.execute(
        "INSERT INTO cells (issuer_id, permit_type) VALUES ('city', 'test_type')"
    )
    db.execute("UPDATE sources SET host = 'catalog.test' WHERE source_id = 'portal'")
    db.commit()
    db.autocommit = True
    return Queue(
        db,
        max_claim_seconds=600,
        backfill_as_of=CUTOFF,
        on_source_verified=partial(plan_source, mode="initial"),
    )


@pytest.mark.parametrize("legacy_kind", [None, "obsolete_search"])
def test_discover_run_registers_routes_and_picks_up_original_loss_once(
    discovery_queue, db, database_url, monkeypatch, legacy_kind
):
    monkeypatch.setenv("DATABASE_URL", database_url)
    finder = "finder-socrata-catalog"
    db.execute(
        "INSERT INTO sources(source_id,platform,config) VALUES (%s,%s,"
        "jsonb_build_object('issuer_task',jsonb_build_object('kind',%s::text,'host','catalog.test')))",
        (finder, finder, legacy_kind),
    )
    discovery_queue.enqueue(get_source(db, "portal"), [TaskSpec("listing", {})])
    lost = discovery_queue.claim("http", "collector")
    assert discovery_queue.finish(lost, Result(Outcome.GONE, note="HTTP 404"))
    assert (
        db.execute(
            "SELECT kind FROM tasks WHERE parent_task_id=%s", (lost.task_id,)
        ).fetchall()
        == []
    )
    (episode,) = db.execute(
        "SELECT episode_id::text FROM pending_rediscovery"
    ).fetchone()
    db.execute(
        """INSERT INTO sources(source_id,platform,config) VALUES
        ('finder-arcgis-hub','finder-arcgis-hub',
         '{"issuer_task":{"kind":"issuer_search","host":"configured.test"}}')"""
    )

    for _ in range(2):
        result = CliRunner().invoke(app, ["discover", "run", "--finder", finder])
        assert result.exit_code == 0, result.output or result.exception
        jobs = db.execute(
            "SELECT source_id,parent_task_id,params->>'issuer_id',params->>'rediscovery_id',scope "
            "FROM tasks WHERE kind='issuer_search' ORDER BY source_id"
        ).fetchall()
        routes = db.execute(
            "SELECT source_id FROM sources WHERE config ? 'issuer_task' ORDER BY source_id"
        ).fetchall()
        assert finder in [source for (source,) in routes]
        assert jobs == [
            (source, lost.task_id, "city", episode, "item") for (source,) in routes
        ]
        assert db.execute("SELECT count(*) FROM pending_rediscovery").fetchone() == (0,)
        assert db.execute(
            "SELECT host FROM tasks WHERE source_id='finder-arcgis-hub' AND kind='issuer_search'"
        ).fetchone() == ("configured.test",)


def find(queue, db, candidate, *, index=1):
    with db.cursor(row_factory=class_row(Source)) as cursor:
        source = cursor.execute(
            "SELECT * FROM sources WHERE source_id = 'portal'"
        ).fetchone()
    queue.enqueue(source, [TaskSpec("find", {"index": index}, lane="discovery")])
    task = queue.claim("discovery", "finder")
    assert task is not None
    assert queue.finish(task, Result(Outcome.DONE, candidates=[candidate]))


def candidate(**kwargs):
    values = {
        "url": "https://data.test/permits",
        "finder": "finder-registry",
        "issuer_id": "city",
        "platform_guess": "socrata",
        "confidence": 1.0,
        "config": {"dataset_id": "abcd-1234"},
        "cells": [("city", "test_type")],
    }
    values.update(kwargs)
    return Candidate(**values)


def test_candidate_enqueues_one_verification_with_snapshot(discovery_queue, db):
    found = candidate(
        finder="finder-socrata-catalog",
        evidence_urls=["https://catalog.test/search"],
    )
    find(discovery_queue, db, found)
    task = discovery_queue.claim("discovery", "verifier")
    assert task is not None
    assert db.execute("SELECT status FROM cells").fetchone() == ("searching",)
    assert task.source_id == "discovery-verify"
    assert task.kind == "verify"
    assert task.scope == "item"
    assert task.host == "data.test"
    assert task.params == {
        "candidate_id": 1,
        "url": found.url,
        "finder": found.finder,
        "issuer_id": "city",
        "issuer_name": "Test City",
        "issuer_kind": "municipality",
        "platform_guess": "socrata",
        "config": found.config,
        "evidence_urls": found.evidence_urls,
        "cells": [["city", "test_type"]],
    }
    find(discovery_queue, db, found, index=2)
    assert db.execute("SELECT count(*) FROM candidates").fetchone() == (1,)
    assert db.execute(
        "SELECT count(*) FROM tasks WHERE kind = 'verify'"
    ).fetchone() == (1,)


def test_unknown_publisher_metadata_is_explicit(discovery_queue, db):
    find(discovery_queue, db, candidate(issuer_id=None, cells=[]))
    task = discovery_queue.claim("discovery", "verifier")
    assert task is not None
    assert task.params["issuer_id"] is None
    assert task.params["issuer_name"] is None
    assert task.params["issuer_kind"] is None


def test_verified_probe_registers_source_without_claiming_coverage(discovery_queue, db):
    find(discovery_queue, db, candidate())
    task = discovery_queue.claim("discovery", "verifier")
    verification = Verification(
        status="verified",
        reason="Public permit records and publisher confirmed",
        platform="socrata",
        config={"base_url": "https://redirect.test", "dataset_id": "abcd-1234"},
        final_url="https://redirect.test/resource/abcd-1234.json",
        earliest_date="2001-01-01",
        reported_total=17,
    )
    assert discovery_queue.finish(task, Result(Outcome.DONE, verification=verification))
    assert db.execute(
        "SELECT issuer_id, platform, host, date_from, date_to, reported_total, "
        "last_success_at FROM sources WHERE source_id = 'discovery-1'"
    ).fetchone() == (
        "city",
        "socrata",
        "redirect.test",
        date(2001, 1, 1),
        CUTOFF,
        17,
        None,
    )
    assert db.execute(
        "SELECT config->>'final_url' FROM sources WHERE source_id = 'discovery-1'"
    ).fetchone() == (verification.final_url,)
    assert db.execute(
        "SELECT status, covered_from, covered_to FROM cells"
    ).fetchone() == ("searching", None, None)
    assert db.execute("SELECT * FROM source_cells").fetchall() == [
        ("discovery-1", "city", "test_type")
    ]
    assert db.execute("SELECT status, reject_reason FROM candidates").fetchone() == (
        "verified",
        None,
    )
    assert db.execute(
        "SELECT min_interval_ms FROM hosts WHERE host = 'redirect.test'"
    ).fetchone() == (1000,)
    assert db.execute(
        "SELECT kind, status FROM tasks WHERE source_id = 'discovery-1'"
    ).fetchall() == [("snapshot", "ready")]


def test_verified_source_without_earliest_date_waits_for_review(discovery_queue, db):
    find(discovery_queue, db, candidate(platform_guess="accela"))
    task = discovery_queue.claim("discovery", "verifier")
    decision = Verification(
        status="verified",
        reason="Public module search verified",
        platform="accela",
        config={"modules": {"Building": "https://data.test/permits"}},
    )
    assert discovery_queue.finish(task, Result(Outcome.DONE, verification=decision))
    assert db.execute("SELECT status FROM candidates").fetchone() == ("verified",)
    assert db.execute(
        "SELECT status FROM sources WHERE source_id='discovery-1'"
    ).fetchone() == ("paused",)
    assert db.execute(
        "SELECT reason FROM ops_source_events WHERE source_id='discovery-1' "
        "ORDER BY event_id DESC LIMIT 1"
    ).fetchone() == (
        "Planning failed: Accela requires an evidenced earliest date for Building",
    )
    assert db.execute(
        "SELECT count(*) FROM tasks WHERE source_id='discovery-1'"
    ).fetchone() == (0,)
    find(discovery_queue, db, candidate(url="https://login.test/permits"), index=2)
    blocked = discovery_queue.claim("discovery", "verifier")
    assert discovery_queue.finish(
        blocked, Result(Outcome.BLOCKED, note="Login required")
    )
    assert db.execute(
        "SELECT status, (SELECT count(*) FROM records_requests) FROM cells"
    ).fetchone() == ("searching", 0)


def test_root_insert_failure_rolls_back_verification_and_can_retry(discovery_queue, db):
    find(discovery_queue, db, candidate())
    task = discovery_queue.claim("discovery", "verifier")
    result = Result(
        Outcome.DONE,
        verification=Verification(
            status="verified",
            reason="Public",
            platform="socrata",
            config={
                "base_url": "https://data.test",
                "dataset_id": "abcd-1234",
                "date_field": "issued",
            },
            earliest_date="2021-01-01",
        ),
    )
    db.execute(
        "ALTER TABLE tasks ADD CONSTRAINT reject_last_root CHECK (kind <> 'reconcile')"
    )
    with pytest.raises(psycopg.errors.CheckViolation, match="reject_last_root"):
        discovery_queue.finish(task, result)
    assert db.execute("SELECT status FROM candidates").fetchone() == ("new",)
    assert db.execute(
        "SELECT status, worker_id FROM tasks WHERE task_id=%s", (task.task_id,)
    ).fetchone() == ("running", "verifier")
    assert (
        db.execute(
            "SELECT source_id FROM sources WHERE source_id='discovery-1'"
        ).fetchone()
        is None
    )
    db.execute("ALTER TABLE tasks DROP CONSTRAINT reject_last_root")
    assert discovery_queue.finish(task, result)
    assert not discovery_queue.finish(task, result)
    assert db.execute(
        "SELECT kind FROM tasks WHERE source_id='discovery-1' ORDER BY kind"
    ).fetchall() == [("reconcile",), ("undated",), ("window",)]


def test_stale_verifier_has_no_effect(discovery_queue, db):
    find(discovery_queue, db, candidate())
    task = discovery_queue.claim("discovery", "verifier")
    assert not discovery_queue.finish(
        replace(task, worker_id="stale"),
        Result(
            Outcome.DONE,
            verification=Verification(status="rejected", reason="wrong issuer"),
        ),
    )
    assert db.execute("SELECT status FROM candidates").fetchone() == ("new",)


@pytest.mark.parametrize(
    "outcome", [Outcome.BLOCKED, Outcome.GONE, Outcome.BROKEN, Outcome.RETRY]
)
def test_candidate_failures_keep_shared_verifier_active(discovery_queue, db, outcome):
    find(discovery_queue, db, candidate())
    task = discovery_queue.claim("discovery", "verifier")
    if outcome is Outcome.RETRY:
        db.execute(
            "UPDATE tasks SET attempts = max_attempts WHERE task_id = %s",
            (task.task_id,),
        )
        task = replace(task, attempts=task.max_attempts)
    assert discovery_queue.finish(task, Result(outcome, note="Probe failed"))
    assert db.execute(
        "SELECT status FROM tasks WHERE task_id=%s", (task.task_id,)
    ).fetchone() == ("dead",)
    assert db.execute(
        "SELECT status FROM sources WHERE source_id = 'discovery-verify'"
    ).fetchone() == ("active",)
    assert db.execute("SELECT status FROM candidates").fetchone() == (
        "rejected" if outcome is Outcome.GONE else "needs_review",
    )
    assert db.execute("SELECT count(*) FROM records_requests").fetchone() == (
        1 if outcome is Outcome.BLOCKED else 0,
    )


@pytest.mark.parametrize(
    ("source_status", "cell_status", "drafts"),
    [("active", "searching", 0), ("paused", "blocked", 1)],
)
def test_blocked_candidate_checks_public_alternative_status(
    discovery_queue, db, source_status, cell_status, drafts
):
    db.execute("INSERT INTO source_cells VALUES ('portal', 'city', 'test_type')")
    find(discovery_queue, db, candidate())
    task = discovery_queue.claim("discovery", "verifier")
    db.execute(
        "UPDATE sources SET status=%s WHERE source_id='portal'", (source_status,)
    )
    discovery_queue.finish(task, Result(Outcome.BLOCKED, note="Login required"))
    assert db.execute("SELECT status FROM cells").fetchone() == (cell_status,)
    assert db.execute("SELECT count(*) FROM records_requests").fetchone() == (drafts,)


def test_blocked_affects_only_explicit_active_cells(discovery_queue, db):
    db.execute(
        "INSERT INTO permit_types VALUES ('other', 'test', 'Other', 'Other permit')"
    )
    db.execute("INSERT INTO cells (issuer_id, permit_type) VALUES ('city', 'other')")
    find(discovery_queue, db, candidate())
    task = discovery_queue.claim("discovery", "verifier")
    discovery_queue.finish(task, Result(Outcome.BLOCKED, note="CAPTCHA"))
    assert db.execute(
        "SELECT permit_type, status FROM cells ORDER BY permit_type"
    ).fetchall() == [("other", "expected"), ("test_type", "blocked")]
    assert db.execute(
        "SELECT issuer_id, permit_types, date_to FROM records_requests"
    ).fetchall() == [("city", ["test_type"], CUTOFF)]
    assert not discovery_queue.finish(task, Result(Outcome.BLOCKED, note="CAPTCHA"))
    assert db.execute("SELECT count(*) FROM records_requests").fetchone() == (1,)


def test_invalid_verified_evidence_rolls_back_owned_finish(discovery_queue, db):
    find(discovery_queue, db, candidate(issuer_id=None))
    task = discovery_queue.claim("discovery", "verifier")
    with pytest.raises(ValueError, match="publisher"):
        discovery_queue.finish(
            task,
            Result(
                Outcome.DONE,
                verification=Verification(
                    status="verified", reason="Public", platform="socrata"
                ),
            ),
        )
    assert db.execute("SELECT status FROM candidates").fetchone() == ("new",)
    assert db.execute(
        "SELECT status, worker_id FROM tasks WHERE kind = 'verify'"
    ).fetchone() == ("running", "verifier")


def test_reconcile_pre_upgrade_candidates_is_idempotent(discovery_queue, db):
    db.execute(
        "INSERT INTO candidates (url, finder) VALUES ('https://legacy.test/permits', 'catalog')"
    )
    assert discovery_queue.reconcile_candidates(deferred_only=True) == 0
    assert discovery_queue.reconcile_candidates() == 1
    assert discovery_queue.reconcile_candidates() == 0
    task = discovery_queue.claim("discovery", "verifier")
    assert task is not None
    assert task.params["config"] == {}
    assert task.params["cells"] == []
    assert task.host == "legacy.test"


@pytest.mark.parametrize("hold", ["paused", "broken"])
def test_held_verifier_preserves_finder_evidence_and_parent(discovery_queue, db, hold):
    verifier_source(db)
    db.execute(
        "UPDATE sources SET status=%s WHERE source_id='discovery-verify'", (hold,)
    )
    observed = candidate(evidence_urls=["https://catalog.test/original"])
    find(discovery_queue, db, observed)
    parent, status = db.execute(
        "SELECT task_id,status FROM tasks WHERE kind='find'"
    ).fetchone()
    assert status == "done"
    assert db.execute("SELECT status FROM candidates").fetchone() == ("new",)
    assert discovery_queue.reconcile_candidates() == 0
    assert db.execute("SELECT count(*) FROM tasks WHERE kind='verify'").fetchone() == (
        0,
    )
    db.execute(
        "UPDATE issuers SET name='Changed publisher name' WHERE issuer_id='city'"
    )
    find(
        discovery_queue,
        db,
        candidate(config={"other": True}, evidence_urls=["https://catalog.test/later"]),
        index=2,
    )
    db.execute("UPDATE sources SET status='active' WHERE source_id='discovery-verify'")
    restarted = Queue(db, max_claim_seconds=600, backfill_as_of=CUTOFF)
    assert restarted.reconcile_candidates(deferred_only=hold == "paused") == 1
    assert restarted.reconcile_candidates() == 0
    assert db.execute(
        "SELECT pending_verification,pending_parent_task_id FROM candidates"
    ).fetchone() == (None, None)
    job = restarted.claim("discovery", "verifier")
    assert job.parent_task_id == parent
    assert job.params == {
        "candidate_id": 1,
        "url": observed.url,
        "finder": observed.finder,
        "issuer_id": "city",
        "issuer_name": "Test City",
        "issuer_kind": "municipality",
        "platform_guess": "socrata",
        "config": observed.config,
        "evidence_urls": observed.evidence_urls,
        "cells": [["city", "test_type"]],
    }
    assert job.host == "data.test"
    assert restarted.finish(job, Result(Outcome.RETRY, note="Temporary probe failure"))
    db.execute(
        "UPDATE tasks SET next_attempt_at=now() WHERE task_id=%s", (job.task_id,)
    )
    retried = restarted.claim("discovery", "verifier")
    assert retried.task_id == job.task_id
    assert retried.params == job.params


def test_finder_observes_concurrent_verifier_pause_after_lock(
    discovery_queue, db, database_url
):
    verifier_source(db)
    discovery_queue.enqueue(
        get_source(db, "portal"), [TaskSpec("find", {}, lane="discovery")]
    )
    task = discovery_queue.claim("discovery", "finder")
    with (
        psycopg.connect(database_url, autocommit=True) as conn,
        ThreadPoolExecutor(1) as pool,
    ):
        with db.transaction():
            db.execute(
                "UPDATE sources SET status='paused' WHERE source_id='discovery-verify'"
            )
            queue = Queue(conn, max_claim_seconds=600)
            future = pool.submit(
                queue.finish, task, Result(Outcome.DONE, candidates=[candidate()])
            )
            deadline = monotonic() + 10
            while not db.execute(
                "SELECT pg_backend_pid()=ANY(pg_blocking_pids(%s))",
                (conn.info.backend_pid,),
            ).fetchone()[0]:
                assert monotonic() < deadline, (
                    "Finder never waited for the verifier lock"
                )
        assert future.result(timeout=10)
    assert db.execute("SELECT pending_parent_task_id FROM candidates").fetchone() == (
        task.task_id,
    )
    assert db.execute("SELECT count(*) FROM tasks WHERE kind='verify'").fetchone() == (
        0,
    )


def test_retired_cells_are_not_linked_or_updated(discovery_queue, db):
    db.execute("UPDATE cells SET retired_at = now()")
    find(discovery_queue, db, candidate())
    task = discovery_queue.claim("discovery", "verifier")
    discovery_queue.finish(
        task,
        Result(
            Outcome.DONE,
            verification=Verification(
                status="verified", reason="Public", platform="socrata"
            ),
        ),
    )
    assert db.execute("SELECT status FROM cells").fetchone() == ("expected",)
    assert db.execute("SELECT count(*) FROM source_cells").fetchone() == (0,)


def test_public_alternative_clears_discovery_block_without_claiming_download(
    discovery_queue, db
):
    find(discovery_queue, db, candidate())
    blocked = discovery_queue.claim("discovery", "verifier")
    discovery_queue.finish(blocked, Result(Outcome.BLOCKED, note="Login required"))
    find(discovery_queue, db, candidate(url="https://public.test/permits"), index=2)
    public = discovery_queue.claim("discovery", "verifier")
    discovery_queue.finish(
        public,
        Result(
            Outcome.DONE,
            verification=Verification(
                status="verified", reason="Public alternative", platform="socrata"
            ),
        ),
    )
    assert db.execute(
        "SELECT status, covered_from, covered_to FROM cells"
    ).fetchone() == ("searching", None, None)


@pytest.mark.parametrize(
    "status",
    ["covered", "partial", "received", "requested", "not_public", "not_applicable"],
)
def test_verification_preserves_existing_stronger_cell_state(
    discovery_queue, db, status
):
    db.execute("UPDATE cells SET status = %s, reason = 'Prior evidence'", (status,))
    find(discovery_queue, db, candidate())
    task = discovery_queue.claim("discovery", "verifier")
    discovery_queue.finish(
        task,
        Result(
            Outcome.DONE,
            verification=Verification(
                status="verified", reason="Public", platform="socrata"
            ),
        ),
    )
    assert db.execute("SELECT status, reason FROM cells").fetchone() == (
        status,
        "Prior evidence",
    )


def test_reap_exhausted_verifier_marks_candidate_for_review(discovery_queue, db):
    find(discovery_queue, db, candidate())
    task = discovery_queue.claim("discovery", "verifier")
    db.execute(
        "UPDATE tasks SET attempts = max_attempts, lease_until = now() - interval '1 second' "
        "WHERE task_id = %s",
        (task.task_id,),
    )
    assert discovery_queue.reap() == 1
    assert db.execute("SELECT status, reject_reason FROM candidates").fetchone() == (
        "needs_review",
        "Verification lease expired after maximum attempts",
    )
    assert db.execute("SELECT status FROM tasks WHERE kind = 'verify'").fetchone() == (
        "dead",
    )
    assert db.execute(
        "SELECT status FROM sources WHERE source_id = 'discovery-verify'"
    ).fetchone() == ("active",)


def test_reap_retryable_verifier_keeps_candidate_new(discovery_queue, db):
    find(discovery_queue, db, candidate())
    task = discovery_queue.claim("discovery", "verifier")
    db.execute(
        "UPDATE tasks SET lease_until = now() - interval '1 second' WHERE task_id = %s",
        (task.task_id,),
    )
    assert discovery_queue.reap() == 1
    assert db.execute("SELECT status FROM candidates").fetchone() == ("new",)
    assert db.execute("SELECT status FROM tasks WHERE kind = 'verify'").fetchone() == (
        "ready",
    )


def test_blocked_done_decision_preserves_host_failure_counter(discovery_queue, db):
    find(discovery_queue, db, candidate())
    task = discovery_queue.claim("discovery", "verifier")
    db.execute("UPDATE hosts SET consecutive_failures = 3 WHERE host = 'data.test'")
    discovery_queue.finish(
        task,
        Result(
            Outcome.DONE,
            verification=Verification(
                status="needs_review", reason="Login required", blocked=True
            ),
        ),
    )
    assert db.execute(
        "SELECT consecutive_failures FROM hosts WHERE host = 'data.test'"
    ).fetchone() == (3,)


def test_catalog_page_batches_distinct_candidates_and_deduplicates_within_page(
    discovery_queue, db
):
    with db.cursor(row_factory=class_row(Source)) as cursor:
        source = cursor.execute(
            "SELECT * FROM sources WHERE source_id = 'portal'"
        ).fetchone()
    discovery_queue.enqueue(source, [TaskSpec("find", {}, lane="discovery")])
    task = discovery_queue.claim("discovery", "finder")
    candidates = [
        candidate(url=f"https://data.test/permits/{index}") for index in range(100)
    ]
    discovery_queue.finish(
        task, Result(Outcome.DONE, candidates=candidates + candidates)
    )
    assert db.execute("SELECT count(*) FROM candidates").fetchone() == (100,)
    assert db.execute(
        "SELECT count(*) FROM tasks WHERE kind = 'verify'"
    ).fetchone() == (100,)
    assert db.execute("SELECT status FROM cells").fetchone() == ("searching",)


def test_capped_search_keeps_page_and_other_queries_runnable(discovery_queue, db):
    with db.cursor(row_factory=class_row(Source)) as cursor:
        source = next(
            cursor.execute("SELECT * FROM sources WHERE source_id = 'portal'")
        )
    discovery_queue.enqueue(
        source,
        [
            TaskSpec(
                "issuer_search",
                {"query": query},
                lane="discovery",
                priority=priority,
                scope="item",
            )
            for priority, query in enumerate(("capped", "other"))
        ],
    )
    task = discovery_queue.claim("discovery", "worker")
    discovery_queue.finish(
        task,
        Result(
            Outcome.BROKEN,
            note="Catalog limit reached",
            candidates=[candidate()],
        ),
    )
    assert db.execute(
        "SELECT status, last_error FROM tasks WHERE task_id=%s", (task.task_id,)
    ).fetchone() == ("dead", "Catalog limit reached")
    assert db.execute(
        "SELECT count(*) FROM tasks WHERE source_id='discovery-verify'"
    ).fetchone() == (1,)
    assert discovery_queue.claim("discovery", "worker").params == {"query": "other"}


def test_shared_host_flag_counts_publishers_and_preserves_budget(discovery_queue, db):
    db.execute(
        "INSERT INTO issuers (issuer_id, level, kind, name, seed_source) "
        "VALUES ('county', 'local', 'county', 'Test County', 'fixture')"
    )
    db.execute(
        "INSERT INTO cells (issuer_id, permit_type) VALUES ('county', 'test_type')"
    )
    db.execute(
        "INSERT INTO hosts (host, notes, min_interval_ms, consecutive_failures) "
        "VALUES ('shared.test', 'Operator note', 7777, 4)"
    )
    for index, issuer in enumerate(("city", "city", "county", "county")):
        find(
            discovery_queue,
            db,
            candidate(
                url=f"https://data.test/{index}",
                issuer_id=issuer,
                cells=[(issuer, "test_type")],
            ),
            index=index,
        )
        task = discovery_queue.claim("discovery", "verifier")
        discovery_queue.finish(
            task,
            Result(
                Outcome.DONE,
                verification=Verification(
                    status="verified",
                    reason="Public",
                    platform="socrata",
                    final_url=f"https://shared.test/dataset/{index}",
                ),
            ),
        )
        assert db.execute(
            "SELECT notes, min_interval_ms, consecutive_failures FROM hosts WHERE host = 'shared.test'"
        ).fetchone() == (
            "Operator note"
            if index < 2
            else "Operator note\nShared by multiple publishing issuers",
            7777,
            4,
        )
