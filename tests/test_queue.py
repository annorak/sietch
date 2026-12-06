import asyncio
import random
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from itertools import pairwise
from math import ceil
from threading import Barrier, Event
from time import monotonic, perf_counter_ns
from unittest.mock import Mock

import psycopg
import pytest
import respx
from psycopg.types.json import Jsonb

from permits.connectors import bulk_file, pdf_listing
from permits.core.models import Candidate, Outcome, Result, TaskSpec
from permits.db.hosts import Hosts
from permits.db.queue import Queue
from permits.db.send_gates import SendGates
from permits.fetch.errors import BlockedError, HostBusyError, TemporaryError
from permits.fetch.fetcher import open_fetcher
from permits.storage.raw import RawStore
from permits.storage.staging import Staging
from permits.worker.outcomes import from_fetch_error
from permits.worker.runtime import run_worker

pytest_plugins = ("test_migrations",)


@pytest.fixture
def queue(db):
    db.execute("UPDATE sources SET host = 'example.test' WHERE source_id = 'portal'")
    db.execute(
        "INSERT INTO hosts (host, consecutive_failures) VALUES ('example.test', 3)"
    )
    params = '{"first":1,"last":4}'
    db.execute(
        "INSERT INTO tasks (source_id, kind, params, params_hash, host, expected_count) "
        "VALUES ('portal', 'pages', %s::jsonb, encode(sha256(%s), 'hex'), 'example.test', 4)",
        (params, params.encode()),
    )
    db.commit()
    db.autocommit = True

    return Queue(db, max_claim_seconds=3600)


def test_stale_worker_cannot_finish_after_reclaim(queue, database_url):
    stale = queue.claim("http", "worker-a")
    assert stale is not None

    with psycopg.connect(database_url, autocommit=True) as peer:
        second = Queue(peer, max_claim_seconds=3600)
        peer.execute(
            "UPDATE tasks SET lease_until = now() - interval '1 second' "
            "WHERE task_id = %s",
            (stale.task_id,),
        )
        assert second.reap() == 1
        assert peer.execute(
            "SELECT status, attempts, worker_id, lease_until, claim_deadline FROM tasks"
        ).fetchone() == ("ready", 1, None, None, None)
        current = second.claim("http", "worker-b")
        assert current is not None and current.task_id == stale.task_id

        assert queue.heartbeat(stale) is False
        queue.finish(
            stale,
            Result(
                Outcome.DONE, next_tasks=[TaskSpec("detail", {"id": 1})], saved_count=1
            ),
        )
        assert peer.execute(
            "SELECT task_id, status, attempts, worker_id, saved_count FROM tasks"
        ).fetchall() == [(current.task_id, "running", 2, "worker-b", None)]
        assert peer.execute("SELECT last_success_at FROM sources").fetchone() == (None,)
        assert peer.execute("SELECT consecutive_failures FROM hosts").fetchone() == (3,)


def test_finish_matches_claim_to_the_locked_source(queue, db):
    db.execute(
        "INSERT INTO sources(source_id,platform,config) VALUES ('other','pdf_listing','{}')"
    )
    task = queue.claim("http", "worker")
    wrong_source = replace(task, source=replace(task.source, source_id="other"))
    assert not queue.finish(
        wrong_source, Result(Outcome.BROKEN, note="missing listing")
    )
    assert db.execute("SELECT status FROM sources ORDER BY source_id").fetchall() == [
        ("active",),
        ("active",),
    ]
    assert queue.finish(task, Result(Outcome.DONE))


def test_claim_shares_ordinary_completion_lock_and_skips_uncommitted_stop(
    queue, db, database_url
):
    root = queue.claim("http", "listing")
    queue.enqueue(
        root.source, [TaskSpec("file", {"n": i}, scope="item") for i in range(3)]
    )
    db.execute(
        "INSERT INTO sources(source_id,platform,config) VALUES ('other','pdf_listing','{}')"
    )
    db.execute(
        "INSERT INTO tasks(source_id,kind,params,params_hash,host,priority) "
        "VALUES ('other','page','{}','root','example.test',200)"
    )
    with psycopg.connect(database_url, autocommit=True) as peer, peer.transaction():
        peer.execute(
            "SELECT source_id FROM sources WHERE source_id='portal' FOR NO KEY UPDATE"
        )
        sibling = queue.claim("http", "download")
        assert sibling.source_id == "portal"
        assert Queue(peer, max_claim_seconds=3600).finish(
            root, Result(Outcome.BROKEN, note="lost listing")
        )
        # A concurrent observer sees the old source until the entire stop commits.
        assert db.execute(
            "SELECT status FROM sources WHERE source_id='portal'"
        ).fetchone() == ("active",)
        assert (
            db.execute(
                "SELECT source_id FROM sources WHERE source_id='portal' FOR KEY SHARE SKIP LOCKED"
            ).fetchone()
            is None
        )
        assert queue.claim("http", "another").source_id == "other"
        assert queue.claim("http", "extra") is None
    assert db.execute(
        "SELECT status FROM sources WHERE source_id='portal'"
    ).fetchone() == ("broken",)
    assert (
        db.execute(
            "SELECT status,stopped_by_task_id FROM tasks WHERE kind='file'"
        ).fetchall()
        == [("dead", root.task_id)] * 3
    )
    assert not queue.finish(sibling, Result(Outcome.DONE))


@pytest.mark.parametrize("outcome", [Outcome.DONE, Outcome.SPLIT])
def test_owner_finishes_and_schedules_children(queue, db, outcome):
    db.execute("UPDATE sources SET host = 'catalog.test' WHERE source_id = 'portal'")
    db.execute("INSERT INTO hosts (host) VALUES ('catalog.test')")
    parent = queue.claim("http", "worker")
    assert parent is not None
    children = [
        TaskSpec("pages", {"first": 1, "last": 2}),
        TaskSpec("pages", {"first": 3, "last": 4}, host="bulk.test"),
    ]
    done = outcome is Outcome.DONE
    if done:
        children.append(TaskSpec("pages", {"last": 2, "first": 1}))
    saved_count = 4 if done else None
    queue.finish(
        parent,
        Result(
            outcome, next_tasks=children, saved_count=saved_count, note="four pages"
        ),
    )

    assert db.execute(
        "SELECT status, outcome, saved_count, expected_count, finished_at IS NOT NULL, "
        "worker_id, lease_until, claim_deadline FROM tasks WHERE task_id = %s",
        (parent.task_id,),
    ).fetchone() == (
        outcome.value,
        outcome.value,
        saved_count,
        4,
        True,
        None,
        None,
        None,
    )
    assert db.execute(
        "SELECT t.params, h.host, t.status FROM tasks t LEFT JOIN hosts h ON h.host = t.host "
        "WHERE t.parent_task_id = %s ORDER BY (t.params->>'first')::int",
        (parent.task_id,),
    ).fetchall() == [
        ({"first": 1, "last": 2}, "catalog.test", "ready"),
        ({"first": 3, "last": 4}, "bulk.test", "ready"),
    ]
    assert db.execute("SELECT last_success_at IS NOT NULL FROM sources").fetchone() == (
        done,
    )
    assert db.execute(
        "SELECT consecutive_failures FROM hosts WHERE host = 'example.test'"
    ).fetchone() == (0 if done else 3,)


def run_workers(count, database_url, work):
    start = Barrier(count, timeout=60)

    def run(index):
        with psycopg.connect(database_url, autocommit=True, connect_timeout=10) as conn:
            start.wait()
            return work(conn, index)

    with ThreadPoolExecutor(max_workers=count) as pool:
        return list(pool.map(run, range(count)))


def test_concurrent_claim_and_finish(queue, db, database_url):
    workers = 50
    task_count = 10_000
    setup = queue.claim("http", "setup")
    assert setup is not None
    queue.finish(setup, Result(Outcome.DONE))
    queue.enqueue(setup.source, [TaskSpec("page", {"n": n}) for n in range(task_count)])
    expected = {
        row[0] for row in db.execute("SELECT task_id FROM tasks WHERE status = 'ready'")
    }
    assert len(expected) == task_count

    def drain(conn, index):
        worker = Queue(conn, max_claim_seconds=3600)
        worker_id = f"worker-{index}"
        done = Result(Outcome.DONE)
        samples = []
        while True:
            started = perf_counter_ns()
            task = worker.claim("http", worker_id)
            if task is None:
                return samples
            worker.finish(task, done)
            samples.append((task.task_id, perf_counter_ns() - started))

    batches = run_workers(workers, database_url, drain)
    samples = [sample for batch in batches for sample in batch]
    assert len(samples) == task_count
    assert {task_id for task_id, _ in samples} == expected
    assert db.execute(
        "SELECT count(*) FROM tasks WHERE task_id <> %s AND status = 'done' AND attempts = 1",
        (setup.task_id,),
    ).fetchone() == (task_count,)
    durations = sorted(duration for _, duration in samples)
    p95_ms = durations[ceil(0.95 * task_count) - 1] / 1_000_000
    print(
        f"claim + finish p95 = {p95_ms:.2f} ms ({task_count:,} tasks, {workers} workers)"
    )


def test_concurrent_host_reservations(db, database_url):
    workers = 20
    interval_ms = 250
    db.execute(
        "INSERT INTO hosts (host, min_interval_ms, next_slot_at) "
        "VALUES ('shared.test', %s, now() + interval '30 seconds')",
        (interval_ms,),
    )
    db.commit()

    def reserve(conn, _):
        return Hosts(conn).reserve("shared.test")

    slots = sorted(run_workers(workers, database_url, reserve))
    interval = timedelta(milliseconds=interval_ms)
    assert [right - left for left, right in pairwise(slots)] == [interval] * (
        workers - 1
    )
    assert db.execute(
        "SELECT next_slot_at FROM hosts WHERE host = 'shared.test'"
    ).fetchone() == (slots[-1] + interval,)


def test_robots_cache_shares_one_refresh_and_raises_the_host_interval(db, database_url):
    host = "shared.test"
    origin = f"https://{host}:8443"
    rules = b"User-agent: *\nCrawl-delay: 3"
    db.commit()
    db.autocommit = True
    owner = Hosts(db)
    with psycopg.connect(database_url, autocommit=True) as peer:
        worker = Hosts(peer)
        with owner.robots_cache(origin) as cache:
            assert cache.read() is None
            with pytest.raises(HostBusyError), worker.robots_cache(origin) as contender:
                contender.read()
            with owner.send_slot(host):
                pass
            (before_store,) = db.execute("SELECT clock_timestamp()").fetchone()
            cache.store(rules, crawl_delay_ms=3000)
        with worker.robots_cache(origin) as cache:
            assert cache.read().body == rules
        deadline, interval = db.execute(
            "SELECT next_slot_at, min_interval_ms FROM hosts WHERE host=%s", (host,)
        ).fetchone()
        assert interval == 3000
        assert deadline >= before_store + timedelta(seconds=3)
        worker.raise_crawl_delay(host, 3000)
        with worker.robots_cache(f"http://{host}:8443") as cache:
            assert cache.read() is None
            cache.store(b"", crawl_delay_ms=2000)
        assert db.execute(
            "SELECT next_slot_at, min_interval_ms FROM hosts WHERE host=%s", (host,)
        ).fetchone() == (deadline, interval)
        lifetime = db.execute(
            "SELECT lifetime_s FROM robots_cache WHERE origin=%s",
            (origin,),
        ).fetchone()[0]
        assert lifetime == 86400
        db.execute(
            "UPDATE robots_cache SET fetched_at=now()-interval '24 hours' WHERE origin=%s",
            (origin,),
        )
        with worker.robots_cache(origin) as cache:
            assert cache.read() is None


@pytest.mark.parametrize(("retry_after", "lifetime"), [(60, 86400), (129600, 129600)])
def test_robots_cache_commits_unreachable_before_task_retries(
    db, retry_after, lifetime
):
    origin = "https://busy.test"
    db.commit()
    db.autocommit = True
    hosts = Hosts(db)
    with (
        pytest.raises(RuntimeError, match="retry"),
        hosts.robots_cache(origin) as cache,
    ):
        assert cache.read() is None
        failure = cache.store(None, retry_after_s=retry_after)
        assert failure.retry_after_s == lifetime
        raise RuntimeError("retry")
    with hosts.robots_cache(origin) as cache:
        failure = cache.read()
        assert failure.body is None
        assert lifetime - 60 < failure.retry_after_s <= lifetime
    db.execute("UPDATE robots_cache SET fetched_at=fetched_at-interval '25 hours'")
    with hosts.robots_cache(origin) as cache:
        entry = cache.read()
        if retry_after > 86400:
            assert entry.body is None
            assert 39540 < entry.retry_after_s <= 39600
        else:
            assert entry is None


def test_monthly_crawl_delay_applies_across_workers(db, database_url):
    host = "slow.test"
    delay = timedelta(days=30)
    delay_ms = 2_592_000_000
    db.execute("INSERT INTO hosts (host) VALUES (%s)", (host,))
    db.commit()
    db.autocommit = True
    (before,) = db.execute("SELECT clock_timestamp()").fetchone()
    with Hosts(db).robots_cache(f"https://{host}") as cache:
        assert cache.read() is None
        cache.store(b"User-agent: *\nCrawl-delay: 2592000", crawl_delay_ms=delay_ms)
    with psycopg.connect(database_url, autocommit=True) as peer:
        assert peer.execute(
            "SELECT min_interval_ms FROM ops_monitor_hosts WHERE host=%s", (host,)
        ).fetchone() == (delay_ms,)
        with pytest.raises(HostBusyError) as busy, Hosts(peer).send_slot(host):
            pytest.fail("Another worker was admitted before the thirty-day delay")
        assert busy.value.send_at >= before + delay


def test_interrupted_robots_refresh_releases_lock_and_preserves_host_rate(
    db, database_url
):
    origin = "https://shared.test"
    db.execute("INSERT INTO hosts (host) VALUES ('shared.test')")
    db.execute("ALTER TABLE hosts ADD CHECK (min_interval_ms <= 1000)")
    db.commit()
    db.autocommit = True
    with psycopg.connect(database_url, autocommit=True) as peer:
        with (
            pytest.raises(asyncio.CancelledError),
            Hosts(db).robots_cache(origin) as cache,
        ):
            assert cache.read() is None
            raise asyncio.CancelledError
        with (
            pytest.raises(psycopg.errors.CheckViolation),
            Hosts(peer).robots_cache(origin) as cache,
        ):
            assert cache.read() is None
            cache.store(b"User-agent: *\nCrawl-delay: 2", crawl_delay_ms=2000)
        with Hosts(db).robots_cache(origin) as cache:
            assert cache.read() is None
            cache.store(b"")
        assert peer.execute(
            "SELECT min_interval_ms FROM hosts WHERE host='shared.test'"
        ).fetchone() == (1000,)


def test_declined_send_slots_do_not_build_a_future_backlog(db):
    db.execute(
        "INSERT INTO hosts (host, next_slot_at) "
        "VALUES ('busy.test', now() + interval '2 minutes')"
    )
    (scheduled,) = db.execute(
        "SELECT next_slot_at FROM hosts WHERE host = 'busy.test'"
    ).fetchone()
    db.commit()
    db.autocommit = True

    with Hosts(db).sending() as hosts:
        for _ in range(20):
            with (
                pytest.raises(HostBusyError) as failure,
                hosts.send_slot("busy.test"),
            ):
                pytest.fail("A host budget beyond sixty seconds was accepted")
            assert failure.value.send_at == scheduled
    assert db.execute(
        "SELECT next_slot_at, request_in_flight FROM hosts WHERE host = 'busy.test'"
    ).fetchone() == (scheduled, False)


def test_send_gate_contention_is_bounded_and_does_not_clear_owner_marker(
    db, database_url, monkeypatch
):
    db.commit()
    db.autocommit = True
    with (
        psycopg.connect(database_url, autocommit=True) as peer,
        Hosts(db).sending() as hosts,
        Hosts(peer).sending() as contender,
    ):
        with hosts.send_slot("shared.test"):
            monkeypatch.setattr("permits.db.hosts._LOCK_WAIT_SECONDS", 0)
            with pytest.raises(HostBusyError), contender.send_slot("shared.test"):
                pytest.fail("A second sender acquired an occupied host gate")
            assert db.execute(
                "SELECT request_in_flight FROM hosts WHERE host = 'shared.test'"
            ).fetchone() == (True,)
        with db.transaction():
            db.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended('shared.test', 0))"
            )
            assert db.execute(
                "SELECT request_in_flight FROM hosts WHERE host = 'shared.test'"
            ).fetchone() == (False,)


def test_queued_senders_acquire_host_gate_before_timeout(db, database_url):
    workers = 8
    db.execute(
        "INSERT INTO hosts (host, min_interval_ms) VALUES ('contended.test', 10)"
    )
    db.commit()
    db.autocommit = True
    deadline = monotonic() + 90
    start = Barrier(workers + 1)
    finished = Barrier(workers)

    def send():
        with (
            psycopg.connect(database_url, autocommit=True, connect_timeout=10) as peer,
            Hosts(peer).sending() as hosts,
        ):
            start.wait(timeout=deadline - monotonic())
            try:
                with hosts.send_slot("contended.test") as delay:
                    Event().wait(delay)
                return "sent"
            except HostBusyError:
                return "host_busy"
            finally:
                finished.wait(timeout=deadline - monotonic())

    with Hosts(db).sending() as owner, ThreadPoolExecutor(max_workers=workers) as pool:
        with owner.send_slot("contended.test"):
            futures = [pool.submit(send) for _ in range(workers)]
            start.wait(timeout=deadline - monotonic())
            while True:
                waiting, gate_waiters = db.execute(
                    "SELECT count(*), count(*) FILTER (WHERE objsubid = 1) "
                    "FROM pg_locks "
                    "WHERE locktype = 'advisory' AND NOT granted AND database = "
                    "(SELECT oid FROM pg_database WHERE datname = current_database())"
                ).fetchone()
                if waiting == workers:
                    assert gate_waiters <= 1, f"{gate_waiters} send-gate waiters"
                    break
                assert monotonic() < deadline, f"Only {waiting} senders queued"
        outcomes = [future.result(timeout=deadline - monotonic()) for future in futures]

    assert outcomes == ["sent"] * workers, outcomes


def test_cooling_host_does_not_block_other_hosts(db):
    db.execute(
        "INSERT INTO hosts (host, min_interval_ms) "
        "VALUES ('slow.test', 120000), ('other.test', 0)"
    )
    db.commit()
    db.autocommit = True
    with Hosts(db).sending() as hosts:
        with hosts.send_slot("slow.test") as delay:
            assert delay == 0
        with db.transaction():
            assert db.execute(
                "SELECT pg_try_advisory_xact_lock(hashtextextended('slow.test', 0))"
            ).fetchone() == (False,)
        with hosts.send_slot("other.test") as delay:
            assert delay == 0
        assert db.execute(
            "SELECT request_in_flight FROM hosts WHERE host = 'slow.test'"
        ).fetchone() == (True,)
    with db.transaction():
        assert db.execute(
            "SELECT pg_try_advisory_xact_lock(hashtextextended('slow.test', 0))"
        ).fetchone() == (True,)
        assert db.execute(
            "SELECT request_in_flight FROM hosts WHERE host = 'slow.test'"
        ).fetchone() == (True,)


def test_cooldown_failure_stops_worker_and_preserves_cause(db, monkeypatch):
    db.execute("INSERT INTO hosts (host, min_interval_ms) VALUES ('missing.test', 0)")
    db.commit()
    db.autocommit = True
    stopping = Event()
    cool = SendGates.cool

    def remove_host_before_cool(gates, host, seconds):
        db.execute("DELETE FROM hosts WHERE host = %s", (host,))
        cool(gates, host, seconds)

    monkeypatch.setattr(SendGates, "cool", remove_host_before_cool)
    has_stopped = False
    with (
        pytest.raises(RuntimeError, match="Send gate connection failed") as failure,
        Hosts(db).sending(on_failure=stopping.set) as hosts,
    ):
        with hosts.send_slot("missing.test"):
            pass
        has_stopped = stopping.wait(5)
    assert has_stopped, "Cooldown failure did not stop the worker"
    assert isinstance(failure.value.__cause__, RuntimeError)
    assert str(failure.value.__cause__) == "Host budget is missing: missing.test"
    with db.transaction():
        assert db.execute(
            "SELECT pg_try_advisory_xact_lock(hashtextextended('missing.test', 0))"
        ).fetchone() == (True,)


def test_abandoned_long_interval_is_charged_once_before_postponing(db):
    db.execute(
        "INSERT INTO hosts (host, min_interval_ms, request_in_flight) "
        "VALUES ('slow.test', 120000, true)"
    )
    db.commit()
    db.autocommit = True
    with Hosts(db).sending() as hosts:
        with (
            pytest.raises(HostBusyError) as busy,
            hosts.send_slot("slow.test"),
        ):
            pytest.fail("An abandoned send requires a fresh host interval")
        for _ in range(3):
            with pytest.raises(HostBusyError) as repeated, hosts.send_slot("slow.test"):
                pytest.fail("A cooling host must remain postponed")
            assert repeated.value.send_at == busy.value.send_at
        assert db.execute(
            "SELECT next_slot_at, request_in_flight FROM hosts WHERE host = 'slow.test'"
        ).fetchone() == (busy.value.send_at, True)
    assert db.execute(
        "SELECT next_slot_at, request_in_flight FROM hosts WHERE host = 'slow.test'"
    ).fetchone() == (busy.value.send_at, True)


def test_send_gate_rejects_an_uncommitted_outer_transaction(db):
    with (
        Hosts(db).sending() as hosts,
        pytest.raises(RuntimeError, match="outside a transaction"),
        hosts.send_slot("shared.test"),
    ):
        pytest.fail("A send marker could roll back with the caller's transaction")


def test_postpone_refunds_one_claim(queue, db):
    db.execute("UPDATE tasks SET attempts = 2")
    task = queue.claim("http", "busy-worker")
    assert task is not None and task.attempts == 3
    (until,) = db.execute("SELECT now() + interval '2 minutes'").fetchone()
    queue.postpone(task, until=until)
    queue.postpone(task, until=until + timedelta(hours=1))
    assert db.execute(
        "SELECT status, attempts, next_attempt_at, worker_id, lease_until, claim_deadline "
        "FROM tasks WHERE task_id = %s",
        (task.task_id,),
    ).fetchone() == ("ready", 2, until, None, None, None)
    assert queue.claim("http", "next-worker") is None


def assert_retry_delay(queue, db, expected_seconds, retry_after_s=None):
    task = queue.claim("http", "retry-worker")
    assert task is not None
    (before,) = db.execute("SELECT clock_timestamp()").fetchone()
    queue.finish(
        task,
        Result(
            Outcome.RETRY, note="temporarily unavailable", retry_after_s=retry_after_s
        ),
    )
    status, due, after = db.execute(
        "SELECT status, next_attempt_at, clock_timestamp() FROM tasks WHERE task_id = %s",
        (task.task_id,),
    ).fetchone()
    assert status == "ready"
    assert before <= due - timedelta(seconds=expected_seconds) <= after


@pytest.mark.parametrize(
    ("draw", "factor"), [(min, 0.8), (max, 1.2)], ids=["low", "high"]
)
def test_retry_schedule_and_exhaustion(queue, db, monkeypatch, draw, factor):
    monkeypatch.setattr(random, "uniform", draw)
    for seconds in (60, 300, 1800, 7200, 21600, 43200, 86400):
        assert_retry_delay(queue, db, seconds * factor)
        db.execute("UPDATE tasks SET next_attempt_at = now() WHERE status = 'ready'")

    final = queue.claim("http", "retry-worker")
    assert final is not None and final.attempts == 8
    queue.finish(final, Result(Outcome.RETRY, note="still unavailable"))
    assert db.execute(
        "SELECT status, attempts, last_error, finished_at IS NOT NULL FROM tasks"
    ).fetchone() == ("dead", 8, "still unavailable", True)


@pytest.mark.parametrize(("hint", "seconds"), [(0, 0), (47, 47), (172800, 86400)])
def test_retry_after_overrides_backoff(queue, db, monkeypatch, hint, seconds):
    monkeypatch.setattr(random, "uniform", max)
    assert_retry_delay(queue, db, seconds, retry_after_s=hint)


def test_host_circuit_breaker(queue, db):
    hosts = Hosts(db)
    host = "example.test"
    state = "SELECT consecutive_failures, paused_until FROM hosts WHERE host = %s"
    hosts.record_response(host, succeeded=True)
    assert db.execute(state, (host,)).fetchone() == (0, None)

    for _ in range(9):
        hosts.record_response(host, succeeded=False)
    assert db.execute(state, (host,)).fetchone() == (9, None)
    (before,) = db.execute("SELECT clock_timestamp()").fetchone()
    hosts.record_response(host, succeeded=False)
    failures, paused_until = db.execute(state, (host,)).fetchone()
    (after,) = db.execute("SELECT clock_timestamp()").fetchone()

    assert failures == 10
    assert before <= paused_until - timedelta(hours=1) <= after
    assert queue.claim("http", "next-worker") is None
    assert hosts.reserve(host) >= paused_until


def test_claim_skips_inactive_sources(queue, db):
    for status in ("paused", "blocked", "gone", "broken", "done"):
        db.execute(
            "UPDATE sources SET status = %s WHERE source_id = 'portal'", (status,)
        )
        assert queue.claim("http", "worker") is None
    db.execute("UPDATE sources SET status = 'active' WHERE source_id = 'portal'")
    assert queue.claim("http", "worker") is not None


def test_blocked_creates_one_draft_per_linked_issuer(queue, db):
    db.execute(
        "INSERT INTO issuers (issuer_id, level, kind, name, seed_source) "
        "VALUES ('county', 'local', 'county', 'Test County', 'fixture')"
    )
    db.execute(
        "INSERT INTO permit_types VALUES ('plumbing', 'trades', 'Plumbing', 'Test')"
    )
    db.execute(
        "INSERT INTO cells (issuer_id, permit_type) "
        "SELECT issuer_id, code FROM issuers CROSS JOIN permit_types"
    )
    db.execute(
        "INSERT INTO source_cells SELECT 'portal', issuer_id, permit_type FROM cells "
        "WHERE issuer_id = 'city' OR permit_type = 'test_type'"
    )
    first = queue.claim("http", "worker-a")
    assert first is not None
    queue.enqueue(first.source, [TaskSpec("other", {})])
    second = queue.claim("http", "worker-b")
    assert second is not None
    for task in (first, second):
        queue.finish(task, Result(Outcome.BLOCKED, note="login required"))

    assert db.execute("SELECT status FROM sources").fetchone() == ("blocked",)
    assert db.execute("SELECT status FROM tasks ORDER BY task_id").fetchall() == [
        ("blocked",),
        ("dead",),
    ]
    assert db.execute(
        "SELECT issuer_id, permit_type, status, reason FROM cells ORDER BY issuer_id, permit_type"
    ).fetchall() == [
        ("city", "plumbing", "blocked", "login required"),
        ("city", "test_type", "blocked", "login required"),
        ("county", "plumbing", "expected", None),
        ("county", "test_type", "blocked", "login required"),
    ]
    assert db.execute(
        "SELECT issuer_id, permit_types, status, law, channel, requester "
        "FROM records_requests ORDER BY issuer_id"
    ).fetchall() == [
        ("city", ["plumbing", "test_type"], "draft", None, None, None),
        ("county", ["test_type"], "draft", None, None, None),
    ]
    with pytest.raises(psycopg.errors.CheckViolation):
        db.execute("UPDATE records_requests SET status = 'filed'")


def test_blocked_source_does_not_request_a_retired_cell(queue, db):
    db.execute(
        "INSERT INTO cells (issuer_id, permit_type, retired_at) "
        "VALUES ('city', 'test_type', now())"
    )
    db.execute("INSERT INTO source_cells VALUES ('portal', 'city', 'test_type')")
    task = queue.claim("http", "worker")
    assert task is not None
    queue.finish(task, Result(Outcome.BLOCKED, note="login required"))
    assert db.execute("SELECT status FROM cells").fetchone() == ("expected",)
    assert db.execute("SELECT count(*) FROM records_requests").fetchone() == (0,)


def test_gone_requeues_each_configured_finder_after_each_loss(queue, db):
    finders = {
        "finder-catalog": ("issuer_search", "catalog.test"),
        "finder-fingerprint": ("issuer_domains", "fingerprint.test"),
    }
    for source_id, (kind, host) in finders.items():
        db.execute(
            "INSERT INTO sources (source_id, platform, config) VALUES (%s, %s, %s)",
            (
                source_id,
                source_id,
                Jsonb({"issuer_task": {"kind": kind, "host": host}}),
            ),
        )
    db.execute(
        "INSERT INTO sources (source_id, platform, config) VALUES ('discovery-verify', 'verify', '{}')"
    )
    for episode in range(2):
        if episode:
            db.execute(
                "UPDATE sources SET status = 'active' WHERE source_id = 'portal'"
            )
            db.execute(
                "UPDATE tasks SET status = 'ready', attempts = 0, finished_at = NULL "
                "WHERE source_id = 'portal'"
            )
        gone = queue.claim("http", "worker")
        assert gone is not None
        queue.finish(gone, Result(Outcome.GONE, note="portal removed"))
        assert db.execute(
            "SELECT t.status, s.status FROM tasks t JOIN sources s USING (source_id) "
            "WHERE task_id = %s",
            (gone.task_id,),
        ).fetchone() == ("dead", "gone")

        claimed = {}
        for index in range(len(finders)):
            work = queue.claim("discovery", f"finder-{index}")
            assert work is not None and work.parent_task_id == gone.task_id
            assert work.params["issuer_id"] == "city"
            claimed[work.source.source_id] = (work.kind, work.host)
            queue.finish(work, Result(Outcome.DONE))
        assert claimed == finders
        assert queue.claim("discovery", "extra") is None


def test_broken_notifies_once_and_pauses_source(queue, db, database_url):
    first = queue.claim("http", "worker-a")
    assert first is not None
    queue.enqueue(first.source, [TaskSpec("other", {"page": n}) for n in (1, 2)])
    second = queue.claim("http", "worker-b")
    assert second is not None
    with psycopg.connect(database_url, autocommit=True) as listener:
        listener.execute("LISTEN permits_source_broken")
        for task in (first, second, first):
            queue.finish(task, Result(Outcome.BROKEN, note="missing permit field"))
        db.execute("SELECT pg_notify('permits_source_broken', 'test-end')")
        alerts = [n.payload for n in listener.notifies(timeout=5, stop_after=2)]

    assert alerts == [str(first.task_id), "test-end"]
    assert db.execute("SELECT status FROM sources").fetchone() == ("broken",)
    assert db.execute(
        "SELECT count(*) FROM tasks WHERE status = 'dead' AND last_error = 'missing permit field'"
    ).fetchone() == (1,)
    assert queue.claim("http", "next-worker") is None


def test_tenth_matching_item_failure_escalates_once_and_success_resets(queue, db):
    urls = [f"https://example.test/{i}.csv" for i in range(20)]
    db.execute(
        "UPDATE sources SET platform='bulk_file', config=%s", (Jsonb({"urls": urls}),)
    )
    db.execute("UPDATE tasks SET kind='files', params=%s", (Jsonb({"urls": urls}),))
    root = queue.claim("http", "worker")
    split = bulk_file.run(root, None)
    assert queue.finish(root, split)
    blocked = Result(Outcome.BLOCKED, note="login required")
    for outcome in [Outcome.BLOCKED] * 9 + [Outcome.DONE] + [Outcome.BLOCKED] * 9:
        task = queue.claim("http", "worker")
        assert task is not None
        assert queue.finish(
            task, blocked if outcome is Outcome.BLOCKED else Result(outcome)
        )
        assert db.execute("SELECT status FROM sources").fetchone() == ("active",)
        assert db.execute("SELECT count(*) FROM records_requests").fetchone() == (0,)
    tenth = queue.claim("http", "worker")
    assert queue.finish(tenth, blocked)
    assert not queue.finish(tenth, blocked)
    assert db.execute("SELECT status FROM sources").fetchone() == ("blocked",)
    assert db.execute("SELECT count(*) FROM records_requests").fetchone() == (1,)

    db.execute("UPDATE sources SET status='active'")
    eleventh = replace(
        split.next_tasks[0],
        params={"url": "https://example.test/another.csv", "format": "csv"},
    )
    queue.enqueue(root.source, [eleventh])
    assert queue.finish(queue.claim("http", "worker"), blocked)
    assert db.execute("SELECT status FROM sources").fetchone() == ("active",)
    assert db.execute("SELECT count(*) FROM records_requests").fetchone() == (1,)


@pytest.mark.parametrize(
    ("scope", "robots_status", "task_status", "outcome", "source_status"),
    [
        ("source", 200, "blocked", "blocked", "blocked"),
        ("item", 200, "dead", "blocked", "active"),
        ("source", 503, "ready", "retry", "active"),
    ],
)
def test_pdf_robots(
    queue, db, scope, robots_status, task_status, outcome, source_status
):
    listing = "https://example.test/permits"
    target = listing if scope == "source" else listing + "/report.pdf"
    db.execute(
        "UPDATE sources SET platform='pdf_listing', config=%s",
        (Jsonb({"url": listing}),),
    )
    params = {"url": target, "visited": []} if scope == "source" else {"url": target}
    db.execute(
        "UPDATE tasks SET scope=%s, kind=%s, params=%s",
        (scope, "page" if scope == "source" else "file", Jsonb(params)),
    )
    db.execute("INSERT INTO cells (issuer_id, permit_type) VALUES ('city','test_type')")
    db.execute("INSERT INTO source_cells VALUES ('portal','city','test_type')")
    task = queue.claim("http", "listing-worker")
    with (
        respx.mock(assert_all_called=False) as router,
        Hosts(db).sending() as hosts,
        open_fetcher(
            task,
            pdf_listing.version,
            hosts,
            RawStore(Mock(), "fixture"),
            Mock(spec=Staging),
        ) as fetch,
    ):
        router.get("https://example.test/robots.txt").respond(
            robots_status, text="User-agent: *\nDisallow: /permits\n"
        )
        page = router.get(target)
        if scope == "source":
            page.respond(html='<html><a href="/report.pdf">Permit</a></html>')
        else:
            page.respond(content=b"%PDF-1.4\n%%EOF", content_type="application/pdf")
        try:
            result = pdf_listing.run(task, fetch)
        except (BlockedError, TemporaryError) as error:
            result = from_fetch_error(error)
        assert queue.finish(task, result)
        assert page.call_count == 0
    assert db.execute(
        "SELECT status, outcome FROM tasks WHERE task_id=%s", (task.task_id,)
    ).fetchone() == (task_status, outcome)
    assert db.execute("SELECT status FROM sources").fetchone() == (source_status,)
    if outcome == "blocked":
        assert db.execute("SELECT last_error FROM tasks").fetchone() == ("robots",)
    cell_reason = "robots" if source_status == "blocked" else None
    assert db.execute("SELECT reason FROM cells").fetchone() == (cell_reason,)
    assert db.execute("SELECT status FROM records_requests").fetchall() == (
        [("draft",)] if source_status == "blocked" else []
    )


def test_cached_robots_wait_refunds_the_last_claim(queue, db):
    url = "https://example.test/permits"
    db.execute(
        "UPDATE sources SET platform='pdf_listing', config=%s", (Jsonb({"url": url}),)
    )
    db.execute(
        "UPDATE tasks SET kind='page', params=%s, max_attempts=2",
        (Jsonb({"url": url, "visited": []}),),
    )
    stop = Event()
    with respx.mock() as router, Hosts(db).sending() as hosts:
        robots = router.get("https://example.test/robots.txt").respond(
            429, headers={"Retry-After": "9" * 100}
        )

        def fetcher_for(task, version, lease_lost):
            stop.set()
            return open_fetcher(
                task,
                version,
                hosts,
                Mock(spec=RawStore),
                Mock(spec=Staging),
                lease_lost=lease_lost,
            )

        for _ in range(2):
            db.execute("UPDATE tasks SET next_attempt_at=now()")
            stop.clear()
            run_worker(
                "http",
                "crawler",
                queue,
                {"pdf_listing": pdf_listing},
                fetcher_for,
                stop,
            )
            assert db.execute(
                "SELECT status, attempts, outcome, next_attempt_at>now() FROM tasks"
            ).fetchone() == ("ready", 1, "retry", True)
        assert robots.call_count == len(router.calls) == 1


def test_failed_root_listing_closes_ready_and_running_siblings(queue, db):
    db.execute("UPDATE sources SET platform='pdf_listing'")
    db.execute(
        "UPDATE tasks SET kind='page', params=%s",
        (Jsonb({"url": "https://example.test/", "visited": []}),),
    )
    root = queue.claim("http", "listing")
    queue.enqueue(
        root.source,
        [TaskSpec("file", {"url": f"https://example.test/{i}.pdf"}) for i in (1, 2)],
    )
    inflight = queue.claim("http", "download")
    assert queue.finish(root, Result(Outcome.BROKEN, note="missing links"))
    assert db.execute("SELECT status FROM sources").fetchone() == ("broken",)
    assert db.execute(
        "SELECT status, last_error FROM tasks WHERE task_id=%s", (root.task_id,)
    ).fetchone() == ("dead", "missing links")
    assert (
        db.execute(
            "SELECT status, last_error FROM tasks WHERE kind='file' ORDER BY task_id"
        ).fetchall()
        == [("dead", "source_stopped")] * 2
    )
    assert not queue.finish(inflight, Result(Outcome.DONE))
    assert queue.claim("http", "download") is None


def test_concurrent_matching_finishes_cross_threshold_once(queue, db, database_url):
    root = queue.claim("http", "root")
    assert queue.finish(root, Result(Outcome.DONE))
    queue.enqueue(
        root.source, [TaskSpec("file", {"n": n}, scope="item") for n in range(3)]
    )
    claims = [queue.claim("http", f"worker-{n}") for n in range(3)]
    db.execute("UPDATE sources SET item_failure_kind='blocked', item_failure_count=8")

    def finish(conn, index):
        return Queue(conn, max_claim_seconds=3600).finish(
            claims[index], Result(Outcome.BLOCKED, note="login required")
        )

    assert run_workers(2, database_url, finish) == [True, True]
    assert not queue.finish(claims[2], Result(Outcome.DONE))
    assert db.execute("SELECT status,item_failure_count FROM sources").fetchone() == (
        "blocked",
        10,
    )
    assert db.execute("SELECT count(*) FROM records_requests").fetchone() == (1,)
    (trigger,) = db.execute(
        "SELECT stopped_by_task_id FROM tasks WHERE task_id=%s", (claims[2].task_id,)
    ).fetchone()
    assert trigger in {claims[0].task_id, claims[1].task_id}


def test_reaped_items_switch_streak_kind_and_stop_on_tenth_exhaustion(queue, db):
    root = queue.claim("http", "root")
    assert queue.finish(root, Result(Outcome.DONE))
    queue.enqueue(
        root.source, [TaskSpec("file", {"n": n}, scope="item") for n in range(11)]
    )
    db.execute("UPDATE sources SET item_failure_kind='gone', item_failure_count=9")
    db.execute("UPDATE tasks SET max_attempts=1 WHERE kind='file'")
    for index in range(10):
        task = queue.claim("http", "worker")
        assert task is not None
        db.execute(
            "UPDATE tasks SET lease_until=now() - interval '1 second' WHERE task_id=%s",
            (task.task_id,),
        )
        assert queue.reap() == 1
        assert db.execute(
            "SELECT status,item_failure_kind,item_failure_count FROM sources"
        ).fetchone() == (
            "active" if index < 9 else "broken",
            "exhausted",
            index + 1,
        )
    assert db.execute(
        "SELECT count(*) FROM tasks WHERE last_error='source_stopped'"
    ).fetchone() == (1,)


def test_reaped_website_items_do_not_stop_other_issuers(queue, db):
    root = queue.claim("http", "root")
    assert queue.finish(root, Result(Outcome.DONE))
    db.execute(
        "UPDATE sources SET platform='finder-website-crawl', issuer_id=NULL "
        "WHERE source_id='portal'"
    )
    source = replace(root.source, platform="finder-website-crawl", issuer_id=None)
    queue.enqueue(
        source,
        [
            TaskSpec(
                "issuer_search",
                {"issuer_id": f"issuer-{index}"},
                lane="discovery",
                scope="item",
                host=f"issuer-{index}.example.test",
            )
            for index in range(11)
        ],
    )
    db.execute("UPDATE tasks SET max_attempts=1 WHERE kind='issuer_search'")
    failed_hosts = set()
    for _ in range(10):
        task = queue.claim("discovery", "worker")
        assert task is not None
        failed_hosts.add(task.host)
        db.execute(
            "UPDATE tasks SET lease_until=now() - interval '1 second' WHERE task_id=%s",
            (task.task_id,),
        )
        assert queue.reap() == 1
    assert db.execute(
        "SELECT status FROM sources WHERE source_id='portal'"
    ).fetchone() == ("active",)
    assert db.execute(
        "SELECT count(*) FROM tasks WHERE kind='issuer_search' AND status='dead' "
        "AND outcome='retry' AND last_error='lease expired' AND stopped_by_task_id IS NULL"
    ).fetchone() == (10,)
    remaining = queue.claim("discovery", "remaining")
    assert remaining is not None and remaining.host not in failed_hosts


def test_non_403_retry_clears_access_streak_and_exhaustion_takes_remaining_budget(
    queue, db
):
    root = queue.claim("http", "root")
    assert queue.finish(
        root, Result(Outcome.DONE, next_tasks=[TaskSpec("file", {}, scope="item")])
    )
    db.execute("UPDATE tasks SET max_attempts=4 WHERE kind='file'")
    for observation in [True, True, False, True]:
        task = queue.claim("http", "worker")
        result = Result(
            Outcome.RETRY,
            note="HTTP 403" if observation else "timeout",
            plain_403=observation,
            retry_after_s=0,
        )
        assert queue.finish(task, result)
        assert result.outcome is Outcome.RETRY
    assert db.execute(
        "SELECT status,plain_403_count,attempts FROM tasks WHERE kind='file'"
    ).fetchone() == ("dead", 1, 4)
    assert db.execute(
        "SELECT status,item_failure_kind,item_failure_count FROM sources"
    ).fetchone() == (
        "active",
        "exhausted",
        1,
    )


def test_repeated_enqueue_and_stale_finish_preserve_source_scope_and_access_count(
    queue, db
):
    root = queue.claim("http", "worker")
    assert (
        queue.enqueue(root.source, [TaskSpec(root.kind, root.params, scope="item")])
        == 0
    )
    plain = Result(Outcome.RETRY, note="HTTP 403", plain_403=True, retry_after_s=0)
    assert queue.finish(root, plain)
    for attempt in (2, 3):
        current = queue.claim("http", "worker")
        assert current.scope == "source"
        assert not queue.finish(root, plain)
        assert current.plain_403_count == attempt - 1
        assert queue.finish(current, plain)
        assert plain.outcome is (Outcome.BLOCKED if attempt == 3 else Outcome.RETRY)
    assert db.execute(
        "SELECT status, attempts, plain_403_count FROM tasks"
    ).fetchone() == (
        "blocked",
        3,
        3,
    )
    assert db.execute("SELECT status FROM sources").fetchone() == ("blocked",)
    assert db.execute("SELECT count(*) FROM records_requests").fetchone() == (1,)


def test_gone_without_finder_is_dispatched_once_when_route_appears(
    queue, db, database_url
):
    root = queue.claim("http", "worker")
    assert queue.finish(root, Result(Outcome.GONE, note="HTTP 404"))
    assert db.execute(
        "SELECT status FROM sources WHERE source_id='portal'"
    ).fetchone() == ("gone",)
    episode, issuer, trigger = db.execute(
        "SELECT episode_id, issuer_id, trigger_task_id FROM pending_rediscovery"
    ).fetchone()
    assert (issuer, trigger) == ("city", root.task_id)
    db.execute(
        "INSERT INTO sources(source_id,platform,config) VALUES ('legacy','catalog',%s)",
        (Jsonb({"issuer_task": {"kind": "", "host": 1}}),),
    )
    assert queue.reconcile_rediscovery() == 0
    db.execute(
        "INSERT INTO sources(source_id, platform, config) VALUES ('finder', 'finder', %s)",
        (Jsonb({"issuer_task": {"kind": "issuer_search", "host": "catalog.test"}}),),
    )

    def reconcile(conn, _):
        return Queue(conn, max_claim_seconds=3600).reconcile_rediscovery()

    assert sorted(run_workers(2, database_url, reconcile)) == [0, 1]
    restarted = Queue(db, max_claim_seconds=3600)
    assert restarted.reconcile_rediscovery() == 0
    job = restarted.claim("discovery", "finder")
    assert job.parent_task_id == root.task_id
    assert job.params == {"issuer_id": "city", "rediscovery_id": str(episode)}
    assert restarted.claim("discovery", "extra") is None


@pytest.mark.usefixtures("queue")
def test_heartbeat_deadline_and_final_reap(db):
    queue = Queue(db, max_claim_seconds=600)
    db.execute("UPDATE tasks SET max_attempts = 1")
    task = queue.claim("http", "worker")
    assert task is not None and task.source_id == "portal"
    assert task.claim_deadline is not None and task.lease_until == task.claim_deadline
    db.execute("UPDATE tasks SET lease_until = now()")
    assert queue.heartbeat(task)
    assert db.execute("SELECT lease_until FROM tasks").fetchone() == (
        task.claim_deadline,
    )
    db.execute(
        "UPDATE tasks SET lease_until = now() - interval '1 second', "
        "claim_deadline = now() - interval '1 second'"
    )
    assert queue.heartbeat(task) is False
    assert queue.reap() == 1
    assert db.execute(
        "SELECT status, attempts, finished_at IS NOT NULL FROM tasks"
    ).fetchone() == ("dead", 1, True)


def test_connector_budget_is_fixed_at_claim_and_heartbeat_is_bounded(queue, db):
    extended = Queue(
        db, max_claim_seconds=3600, task_budgets={"socrata": {"pages": 21600}}
    )
    before = db.execute("SELECT now()").fetchone()[0]
    task = extended.claim("http", "worker")
    assert task is not None
    assert (
        timedelta(hours=6)
        <= task.claim_deadline - before
        < timedelta(hours=6, seconds=5)
    )
    assert task.lease_until < task.claim_deadline
    assert queue.heartbeat(task)
    deadline, lease = db.execute(
        "SELECT claim_deadline, lease_until FROM tasks"
    ).fetchone()
    assert deadline == task.claim_deadline
    assert lease <= deadline
    db.execute("UPDATE tasks SET claim_deadline=now() - interval '1 second'")
    assert not extended.heartbeat(task)


@pytest.mark.parametrize("seconds", [0, -1, 2**31, 1.5, True])
def test_invalid_connector_budgets_fail_at_startup(seconds):
    with pytest.raises(ValueError, match="Connector task budgets"):
        Queue(
            Mock(),
            max_claim_seconds=3600,
            task_budgets={"bulk_file": {"file": seconds}},
        )


@pytest.mark.parametrize("seconds", [86401, 2**31 - 1])
def test_connector_budgets_allow_longer_than_one_day(seconds):
    Queue(Mock(), max_claim_seconds=3600, task_budgets={"bulk_file": {"file": seconds}})


@pytest.mark.parametrize(
    ("platform", "kind"),
    [
        ("bulk_file", "file"),
        ("ckan", "resource"),
        ("pdf_listing", "file"),
        ("directory_index", "file"),
        ("discovery-verify", "verify"),
    ],
)
def test_registered_download_budgets_reach_claims(queue, db, platform, kind):
    from permits.connectors.registry import build_registry, task_budgets
    from permits.discovery.verify import VerifyConnector

    registry = build_registry()
    registry[VerifyConnector.platform] = VerifyConnector()
    db.execute("UPDATE sources SET platform=%s", (platform,))
    db.execute("UPDATE tasks SET kind=%s", (kind,))
    queue = Queue(db, max_claim_seconds=3600, task_budgets=task_budgets(registry))
    before = db.execute("SELECT now()").fetchone()[0]
    task = queue.claim("http", "worker")
    assert task is not None
    assert (
        timedelta(hours=6)
        <= task.claim_deadline - before
        < timedelta(hours=6, seconds=5)
    )


@pytest.mark.parametrize("operation", ["finish", "postpone", "heartbeat", "browser"])
@pytest.mark.parametrize("stale_transaction_clock", [False, True])
def test_expired_claim_cannot_publish_or_refund_before_reap(
    queue, db, operation, stale_transaction_clock
):
    task = queue.claim("http", "worker")
    with db.transaction():
        expired = db.execute("SELECT clock_timestamp()").fetchone()[0]
        if not stale_transaction_clock:
            expired -= timedelta(seconds=1)
        db.execute(
            "UPDATE tasks SET claim_deadline=%s, lease_until=%s", (expired, expired)
        )
        task = replace(task, claim_deadline=expired, lease_until=expired)
        if operation == "finish":
            accepted = queue.finish(
                task, Result(Outcome.DONE, next_tasks=[TaskSpec("child", {})])
            )
        elif operation == "postpone":
            accepted = queue.postpone(task, expired + timedelta(hours=1))
        elif operation == "browser":
            accepted = queue.move_to_browser(task)
        else:
            accepted = queue.heartbeat(task)
        assert not accepted
        assert db.execute("SELECT status,attempts,worker_id FROM tasks").fetchall() == [
            ("running", 1, "worker")
        ]
        assert db.execute("SELECT last_success_at FROM sources").fetchone() == (None,)
    assert queue.reap() == 1


def test_finish_rolls_back_on_candidate_failure(queue, db):
    task = queue.claim("http", "worker")
    assert task is not None
    candidate = Candidate(
        url="https://example.test/permits",
        finder="catalog",
        issuer_id="missing",
        platform_guess=None,
        confidence=None,
    )
    result = Result(
        Outcome.DONE,
        next_tasks=[TaskSpec("detail", {}, host="files.test")],
        candidates=[candidate],
    )
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        queue.finish(task, result)
    assert db.execute("SELECT task_id, status, worker_id FROM tasks").fetchall() == [
        (task.task_id, "running", "worker")
    ]
    assert db.execute("SELECT host, consecutive_failures FROM hosts").fetchall() == [
        ("example.test", 3)
    ]
    assert db.execute("SELECT last_success_at FROM sources").fetchone() == (None,)


def test_browser_handoff_preserves_task_and_refunds_first_claim(queue, db):
    http = queue.claim("http", "plain")
    assert queue.move_to_browser(http)
    assert not queue.move_to_browser(http)
    browser = queue.claim("browser", "renderer")
    assert browser.task_id == http.task_id
    assert browser.params == http.params
    assert browser.attempts == 1
    assert not queue.move_to_browser(browser)


@pytest.mark.parametrize("lane", ["http", "browser", "discovery"])
@pytest.mark.parametrize("targeted", [False, True])
@pytest.mark.parametrize("platform", ["accela", "discovery-verify"])
def test_disabled_platform_claim_preserves_pending_task(
    queue, db, lane, targeted, platform
):
    db.execute("UPDATE sources SET platform=%s WHERE source_id='portal'", (platform,))
    task_id = db.execute(
        "UPDATE tasks SET lane=%s, params=%s RETURNING task_id",
        (lane, Jsonb({"platform_guess": "accela"})),
    ).fetchone()[0]
    guarded = Queue(
        db, max_claim_seconds=3600, disabled_platforms=frozenset({"accela"})
    )
    selection = {"task_id": task_id} if targeted else {}
    assert guarded.claim(lane, "disabled-worker", **selection) is None
    assert db.execute(
        "SELECT status, attempts, worker_id, lease_until, claim_deadline FROM tasks WHERE task_id=%s",
        (task_id,),
    ).fetchone() == ("ready", 0, None, None, None)
    # A queue with the platform enabled can claim the identical preserved task.
    claimed = queue.claim(lane, "enabled-worker", task_id=task_id)
    assert claimed is not None and claimed.task_id == task_id


@pytest.mark.parametrize(
    "platform,params",
    [
        ("socrata", {"platform_guess": "accela"}),
        ("discovery-verify", {"platform_guess": "socrata"}),
        ("discovery-verify", {}),
        ("discovery-verify", {"platform_guess": None}),
        ("discovery-catalog", {"platform_guess": "accela"}),
    ],
)
def test_disabled_platform_guard_keeps_unrelated_work_claimable(
    queue, db, platform, params
):
    db.execute("UPDATE sources SET platform=%s WHERE source_id='portal'", (platform,))
    db.execute("UPDATE tasks SET params=%s", (Jsonb(params),))
    guarded = Queue(
        db, max_claim_seconds=3600, disabled_platforms=frozenset({"accela"})
    )
    assert guarded.claim("http", "worker") is not None


def test_disabled_task_does_not_hide_other_ready_work(queue, db):
    db.execute("UPDATE sources SET platform='accela' WHERE source_id='portal'")
    db.execute(
        "INSERT INTO sources(source_id,platform,config) VALUES ('allowed','socrata','{}')"
    )
    allowed_id = db.execute(
        "INSERT INTO tasks(source_id,kind,host,params,params_hash,priority) "
        "VALUES ('allowed','pages','example.test','{}','allowed',200) RETURNING task_id"
    ).fetchone()[0]
    guarded = Queue(
        db, max_claim_seconds=3600, disabled_platforms=frozenset({"accela"})
    )
    claimed = guarded.claim("http", "worker")
    assert claimed is not None and claimed.task_id == allowed_id
    assert db.execute(
        "SELECT status, attempts FROM tasks WHERE source_id='portal'"
    ).fetchone() == ("ready", 0)
