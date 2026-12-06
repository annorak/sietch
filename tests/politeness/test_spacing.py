"""Opt-in request spacing checks against a real local portal and Postgres."""

import asyncio
import multiprocessing
import os
import socket
import subprocess
import sys
import time
import traceback
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from queue import Empty
from unittest.mock import Mock
from uuid import uuid4

import httpx
import psycopg
import pytest

import permits.db.hosts as hosts_module
import permits.fetch.fetcher as fetch_module
from permits.core.models import Source, Task
from permits.db.hosts import HostBusyError, Hosts
from permits.fetch.fetcher import open_fetcher
from permits.storage.raw import RawStore
from permits.storage.staging import Staging

pytest_plugins = ("test_migrations",)
pytestmark = pytest.mark.skipif(
    os.environ.get("PHASE2_EXIT") != "1",
    reason="set PHASE2_EXIT=1 for local exit tests",
)

_INTERVAL_MS = 200


@pytest.fixture
def portal(tmp_path):
    with socket.socket() as listener, (tmp_path / "portal.log").open("w+") as log:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        base_url = f"http://127.0.0.1:{listener.getsockname()[1]}"
        process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "mockportal.app:app",
                "--fd",
                str(listener.fileno()),
                "--log-level",
                "critical",
            ],
            pass_fds=(listener.fileno(),),
            stdout=log,
            stderr=log,
        )
        try:
            deadline = time.monotonic() + 10
            with httpx.Client(timeout=1, trust_env=False) as client:
                while time.monotonic() < deadline:
                    try:
                        client.get(base_url + "/requests").raise_for_status()
                        break
                    except httpx.HTTPError:
                        if process.poll() is not None:
                            log.seek(0)
                            pytest.fail(log.read())
                else:
                    pytest.fail("Local mock portal did not start within ten seconds")
            yield base_url
        finally:
            process.terminate()
            process.wait(timeout=10)


@contextmanager
def _fetcher(connection):
    task = Mock(
        spec=Task,
        task_id=1,
        source_id="portal",
        source=Mock(spec=Source, issuer_id="city", platform="mock"),
        kind="search",
        claim_deadline=None,
        params={},
    )
    with (
        Hosts(connection).sending() as hosts,
        open_fetcher(
            task,
            "politeness-test",
            hosts,
            RawStore(Mock(), "politeness-test"),
            Mock(spec=Staging),
        ) as fetcher,
    ):
        yield fetcher


def _fetch_search(fetcher, url, worker_id):
    # The worker normally requeues a task when another worker is refreshing robots.
    deadline = time.monotonic() + 30
    while True:
        try:
            return fetcher.get(url, params={"worker_id": worker_id})
        except HostBusyError as error:
            delay = max(0, (error.send_at - datetime.now(UTC)).total_seconds())
            if time.monotonic() + delay >= deadline:
                raise
            time.sleep(delay)


def _fetch_worker(database_url, url, worker_id, count, ready, start, delayed, release):
    try:
        with (
            psycopg.connect(database_url, autocommit=True) as connection,
            _fetcher(connection) as fetcher,
        ):
            original_send = httpx.AsyncClient.send

            async def send(client, request, **kwargs):
                nonlocal delayed
                if delayed is not None and request.url.path == "/search":
                    delayed.set()
                    delayed = None
                    assert await asyncio.to_thread(release.wait, 10)
                return await original_send(client, request, **kwargs)

            httpx.AsyncClient.send = send
            ready.put((worker_id, "ready"))
            assert start.wait(10)
            for _ in range(count):
                assert _fetch_search(fetcher, url, worker_id).status_code == 200
        ready.put((worker_id, "done"))
    except BaseException:
        ready.put((worker_id, traceback.format_exc()))
        raise


def _run_workers(database_url, portal, fault, *, stall=False):
    workers = int(os.environ.get("PHASE2_POLITE_WORKERS", "10"))
    requests = int(os.environ.get("PHASE2_POLITE_REQUESTS", "10"))
    assert workers >= 2 and requests >= 1
    context = multiprocessing.get_context("spawn")
    ready = context.Queue()
    starts = [context.Event() for _ in range(workers)]
    delayed, release = context.Event(), context.Event()
    scenario = uuid4().hex
    url = f"{portal}/search?scenario={scenario}"
    if fault:
        url += f"&fault={fault}"
    processes = [
        context.Process(
            target=_fetch_worker,
            args=(
                database_url,
                url,
                str(index),
                requests,
                ready,
                starts[index],
                delayed if stall and index == 0 else None,
                release,
            ),
        )
        for index in range(workers)
    ]
    timeout = max(30, workers * requests * _INTERVAL_MS / 1000 * 4)
    try:
        for process in processes:
            process.start()
        for _ in processes:
            worker, result = ready.get(timeout=20)
            assert result == "ready", (worker, result)
        starts[0].set()
        if stall:
            assert delayed.wait(10)
        for start in starts[1:]:
            start.set()
        if stall:
            time.sleep(_INTERVAL_MS / 1000 * 1.2)
            release.set()
        for _ in processes:
            worker, result = ready.get(timeout=timeout)
            assert result == "done", (worker, result)
        for process in processes:
            process.join(timeout=5)
            assert process.exitcode == 0
    except Empty:
        pytest.fail("Politeness worker timed out")
    finally:
        release.set()
        for process in processes:
            if process.is_alive():
                process.terminate()
            process.join(timeout=5)
        ready.close()
        ready.join_thread()
    with httpx.Client(trust_env=False) as client:
        records = client.get(portal + "/requests").json()["requests"]
    policy, *pages = records
    assert policy["path"] == "/robots.txt"
    assert all(row["path"] != "/robots.txt" for row in pages)
    assert {row["worker_id"] for row in pages} == {str(i) for i in range(workers)}
    expected = workers * requests
    assert len(pages) >= expected
    if fault == "redirect":
        assert len(pages) == expected * 2
        assert {row["path"] for row in pages} == {"/search", "/export"}
    if fault == "transport_reset":
        assert len(pages) == expected + 2
    hosts = {row["host"] for row in records}
    assert hosts == {"127.0.0.1"}
    timestamps = sorted(row["monotonic_ns"] for row in records)
    gaps_ms = [(right - left) / 1_000_000 for left, right in pairwise(timestamps)]
    assert min(gaps_ms) >= 0.95 * _INTERVAL_MS, (
        f"min arrival gap {min(gaps_ms):.3f}ms < {0.95 * _INTERVAL_MS}ms; "
        f"{workers} workers, {len(records)} requests, fault={fault}, stalled={stall}"
    )
    print(
        f"{workers} workers, {len(records)} requests, fault={fault}, stalled={stall}: "
        f"minimum arrival gap {min(gaps_ms):.3f}ms"
    )


@pytest.mark.parametrize("fault", [None, "redirect", "transport_reset"])
def test_all_worker_sends_share_the_host_budget(db, database_url, portal, fault):
    db.execute(
        "INSERT INTO hosts (host, min_interval_ms) VALUES ('127.0.0.1', %s)",
        (_INTERVAL_MS,),
    )
    db.commit()
    _run_workers(database_url, portal, fault)


def test_stalled_sender_cannot_catch_up_into_another_send(db, database_url, portal):
    db.execute(
        "INSERT INTO hosts (host, min_interval_ms) VALUES ('127.0.0.1', %s)",
        (_INTERVAL_MS,),
    )
    db.commit()
    _run_workers(database_url, portal, None, stall=True)


@pytest.mark.parametrize("offset_ms", [0, 2000])
def test_fast_worker_clock_cannot_shorten_host_interval(
    db, database_url, portal, monkeypatch, offset_ms
):
    interval_ms = 1000
    db.execute(
        "INSERT INTO hosts (host, min_interval_ms) VALUES ('127.0.0.1', %s)",
        (interval_ms,),
    )
    db.commit()
    with (
        psycopg.connect(database_url, autocommit=True) as first_db,
        psycopg.connect(database_url, autocommit=True) as second_db,
        _fetcher(first_db) as first,
        _fetcher(second_db) as second,
    ):
        before = datetime.now(UTC)
        (database_time,) = second_db.execute("SELECT clock_timestamp()").fetchone()
        after = datetime.now(UTC)
        correction = database_time - (before + (after - before) / 2)

        class WorkerClock(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime.now(tz) + correction + timedelta(milliseconds=offset_ms)

        first.get(portal + "/search", params={"worker_id": "first"})
        monkeypatch.setattr(fetch_module, "datetime", WorkerClock)
        monkeypatch.setattr(hosts_module, "datetime", WorkerClock)
        second.get(portal + "/search", params={"worker_id": "second"})

    with httpx.Client(trust_env=False) as client:
        records = client.get(portal + "/requests").json()["requests"]
    policy, first_page, second_page = records
    assert policy["path"] == "/robots.txt"
    assert [first_page["worker_id"], second_page["worker_id"]] == ["first", "second"]
    gap_ms = (second_page["monotonic_ns"] - first_page["monotonic_ns"]) / 1_000_000
    print(f"later worker clock offset={offset_ms}ms: arrival gap {gap_ms:.3f}ms")
    assert gap_ms >= 0.95 * interval_ms, (
        f"arrival gap {gap_ms:.3f}ms < {0.95 * interval_ms}ms; "
        f"later worker clock offset={offset_ms}ms"
    )


def test_forward_database_clock_step_cannot_shorten_host_interval(
    db, database_url, portal
):
    interval_ms = 1000
    clock_step_seconds = 2
    db.execute(
        "INSERT INTO hosts (host, min_interval_ms) VALUES ('127.0.0.1', %s)",
        (interval_ms,),
    )
    db.commit()
    with (
        psycopg.connect(database_url, autocommit=True) as first_db,
        psycopg.connect(database_url, autocommit=True) as second_db,
        _fetcher(first_db) as first,
        _fetcher(second_db) as second,
    ):
        first.get(portal + "/search", params={"worker_id": "first"})
        db.execute(
            "UPDATE hosts SET next_slot_at = next_slot_at - make_interval(secs => %s) "
            "WHERE host = '127.0.0.1'",
            (clock_step_seconds,),
        )
        db.commit()
        second.get(portal + "/search", params={"worker_id": "second"})

    with httpx.Client(trust_env=False) as client:
        records = client.get(portal + "/requests").json()["requests"]
    policy, first_page, second_page = records
    assert policy["path"] == "/robots.txt"
    assert [first_page["worker_id"], second_page["worker_id"]] == ["first", "second"]
    gap_ms = (second_page["monotonic_ns"] - first_page["monotonic_ns"]) / 1_000_000
    print(
        f"database deadline moved back {clock_step_seconds}s: "
        f"arrival gap {gap_ms:.3f}ms"
    )
    assert gap_ms >= 0.95 * interval_ms, (
        f"arrival gap {gap_ms:.3f}ms < {0.95 * interval_ms}ms; "
        f"database deadline moved back {clock_step_seconds}s"
    )


def test_worker_death_releases_gate_and_charges_a_fresh_interval(
    db, database_url, portal
):
    db.execute(
        "INSERT INTO hosts (host, min_interval_ms) VALUES ('127.0.0.1', %s)",
        (_INTERVAL_MS,),
    )
    db.commit()
    db.autocommit = True
    context = multiprocessing.get_context("spawn")
    ready = context.Queue()
    start, delayed, release = (context.Event() for _ in range(3))
    process = context.Process(
        target=_fetch_worker,
        args=(
            database_url,
            portal + "/search",
            "killed",
            1,
            ready,
            start,
            delayed,
            release,
        ),
    )
    try:
        process.start()
        assert ready.get(timeout=10) == ("killed", "ready")
        start.set()
        assert delayed.wait(10)
        assert db.execute(
            "SELECT request_in_flight FROM hosts WHERE host = '127.0.0.1'"
        ).fetchone() == (True,)
        process.kill()
        process.join(timeout=5)
        assert process.exitcode is not None and process.exitcode != 0
        with _fetcher(db) as fetcher:
            started_ns = time.monotonic_ns()
            fetcher.get(portal + "/search?worker_id=recovery")
            with db.transaction():
                db.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended('127.0.0.1', 0))"
                )
                assert db.execute(
                    "SELECT request_in_flight FROM hosts WHERE host = '127.0.0.1'"
                ).fetchone() == (False,)
        with httpx.Client(trust_env=False) as client:
            records = client.get(portal + "/requests").json()["requests"]
        policy, recovery = records
        assert policy["path"] == "/robots.txt" and recovery["worker_id"] == "recovery"
        elapsed_ms = (recovery["monotonic_ns"] - started_ns) / 1_000_000
        assert elapsed_ms >= 0.95 * _INTERVAL_MS
    finally:
        if process.is_alive():
            process.kill()
        process.join(timeout=5)
        ready.close()
        ready.join_thread()
