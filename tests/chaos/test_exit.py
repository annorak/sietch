"""Opt-in Phase 2 exit gates against isolated Postgres and real MinIO objects."""

import json
import multiprocessing
import os
import random
import signal
import subprocess
import sys
import time
from contextlib import nullcontext
from hashlib import sha256
from multiprocessing.connection import wait
from uuid import uuid4

import pytest
from chaos_workers import (
    body_for,
    fetch_id_for,
    run_crashing_committer,
    run_download_worker,
    s3_client,
)

pytestmark = [
    pytest.mark.chaos,
    pytest.mark.skipif(os.getenv("PHASE2_EXIT") != "1", reason="set PHASE2_EXIT=1"),
]


@pytest.fixture
def stack():
    import psycopg
    from psycopg import sql

    from permits.core.config import Settings
    from permits.iceberg.catalog import Catalog

    base = os.getenv(
        "PHASE2_CHAOS_POSTGRES", "postgresql://permits:permits@127.0.0.1:55432"
    )
    endpoint = os.getenv("PHASE2_CHAOS_S3", "http://127.0.0.1:9000")
    run_id = uuid4().hex
    database = f"permits_chaos_{run_id}"
    database_url = f"{base}/{database}"
    bucket = f"permits-chaos-{run_id}"
    with psycopg.connect(f"{base}/postgres", autocommit=True) as admin:
        admin.execute(
            sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(
                sql.Identifier(database)
            )
        )
        try:
            subprocess.run(
                [sys.executable, "-m", "alembic", "upgrade", "head"],
                check=True,
                env={
                    **os.environ,
                    "PERMITS_ENV": "local",
                    "DATABASE_URL": database_url,
                },
            )
            client = s3_client(endpoint)
            client.create_bucket(Bucket=bucket)
            settings = Settings(
                _env_file=None,
                permits_env="local",
                database_url=database_url,
                s3_bucket=bucket,
                s3_endpoint=endpoint,
                iceberg_catalog="sql",
            )
            with Catalog.from_settings(settings):
                pass
            print(f"chaos run_id={run_id} bucket={bucket}", flush=True)
            yield settings, endpoint, run_id
        finally:
            admin.execute(
                sql.SQL("DROP DATABASE {} WITH (FORCE)").format(
                    sql.Identifier(database)
                )
            )


def seed(database_url, task_count, source_count):
    import psycopg

    with psycopg.connect(database_url, autocommit=True) as conn:
        conn.execute("INSERT INTO hosts (host) VALUES ('synthetic.invalid')")
        conn.execute(
            "INSERT INTO sources (source_id, platform, config, host) "
            "SELECT 'chaos-' || n, 'chaos', '{}', 'synthetic.invalid' "
            "FROM generate_series(0, %s) n",
            (source_count - 1,),
        )
        conn.execute(
            "INSERT INTO tasks (task_id, source_id, kind, params, params_hash, host) "
            "SELECT n+1, 'chaos-' || (n %% %s), 'synthetic', jsonb_build_object('n',n), "
            "encode(sha256(convert_to('{\"n\":' || n || '}', 'UTF8')), 'hex'), "
            "'synthetic.invalid' FROM generate_series(0, %s) n",
            (source_count, task_count - 1),
        )
        conn.execute("ANALYZE tasks")
        assert conn.execute("SELECT count(*) FROM tasks").fetchone() == (task_count,)


def process_context():
    # Fork only the clean server, before clients or connection pools are created.
    # Shared imports keep 100 macOS workers from each loading Arrow or boto anew.
    multiprocessing.set_forkserver_preload(
        [
            "permits.worker.runtime",
            "permits.storage.raw",
            "permits.storage.staging",
            "boto3",
        ]
    )
    return multiprocessing.get_context("forkserver")


def verify_manifest(settings, run_id, task_count, attempts, killed):
    from permits.iceberg.catalog import Catalog

    extras = {
        str(fetch_id_for(run_id, ordinal, attempt))
        for _, boundary, _, ordinal, attempt in killed
        if boundary == "staged"
    }
    expected_extras = set(extras)
    seen = bytearray(task_count)
    keys = set()
    rows = 0
    with Catalog.from_settings(settings) as catalog:
        reader = catalog.table.scan(
            selected_fields=(
                "fetch_id",
                "task_id",
                "task_params",
                "s3_key",
                "sha256",
                "bytes",
            )
        ).to_arrow_batch_reader()
        for batch in reader:
            for row in batch.to_pylist():
                ordinal = json.loads(row["task_params"])["n"]
                assert 0 <= ordinal < task_count
                assert row["task_id"] == ordinal + 1
                expected = str(fetch_id_for(run_id, ordinal, attempts.get(ordinal, 1)))
                if row["fetch_id"] in extras:
                    assert row["fetch_id"] == str(fetch_id_for(run_id, ordinal, 1))
                    extras.remove(row["fetch_id"])
                else:
                    assert row["fetch_id"] == expected
                    assert seen[ordinal] == 0, f"duplicate fetch for task {ordinal}"
                    seen[ordinal] = 1
                body = body_for(run_id, ordinal)
                digest = sha256(body).hexdigest()
                assert row["sha256"] == digest
                assert row["s3_key"] == f"raw/sha256/{digest[:2]}/{digest}"
                assert row["bytes"] == len(body)
                keys.add(row["s3_key"])
                rows += 1
    assert rows == task_count + len(expected_extras)
    assert sum(seen) == task_count
    assert extras == set()
    assert len(keys) == min(256, task_count)
    client = s3_client(str(settings.s3_endpoint))
    for key in keys:
        response = client.get_object(Bucket=settings.s3_bucket, Key=key)
        with response["Body"] as body:
            assert sha256(body.read()).hexdigest() == key.rsplit("/", 1)[1]
    return rows, len(keys)


def test_worker_sigkill_exit_gate(stack):
    import psycopg

    from permits.db.queue import Queue
    from permits.db.repositories import Repositories
    from permits.iceberg.catalog import Catalog
    from permits.iceberg.committer import commit_once
    from permits.storage.staging import Staging

    settings, endpoint, run_id = stack
    database_url = settings.database_url.get_secret_value()
    task_count = int(os.getenv("PHASE2_CHAOS_TASKS", "1000000"))
    worker_count = int(os.getenv("PHASE2_CHAOS_WORKERS", "100"))
    timeout = int(os.getenv("PHASE2_CHAOS_TIMEOUT", "7200"))
    assert worker_count >= 10
    assert task_count >= worker_count * 10
    seed(database_url, task_count, worker_count * 10)
    rng = random.Random(int(os.getenv("PHASE2_CHAOS_SEED", "20261201")))
    victims = rng.sample(range(worker_count), worker_count // 10)
    boundaries = ["claimed", "raw", "staged"]
    rng.shuffle(boundaries)
    plans = {
        index: (
            rng.randint(1, max(2, task_count // worker_count // 10)),
            boundaries[i % 3],
        )
        for i, index in enumerate(victims)
    }
    context = process_context()
    stopping = context.Event()
    starting = context.Event()
    workers, readers = {}, {}
    killed = []
    started = time.monotonic()
    last_report = started
    next_commit = started + 30
    try:
        for index in range(worker_count):
            reader, writer = context.Pipe(duplex=False)
            worker = context.Process(
                target=run_download_worker,
                args=(
                    database_url,
                    endpoint,
                    settings.s3_bucket,
                    run_id,
                    index,
                    stopping,
                    starting,
                    plans.get(index),
                    writer,
                ),
                name=f"chaos-{index}",
            )
            worker.start()
            writer.close()
            workers[index] = worker
            readers[reader] = index
            assert reader.poll(max(0, started + 600 - time.monotonic())), (
                f"worker {index} startup timed out; exitcode={worker.exitcode}"
            )
            ready = reader.recv()
            assert ready == (index, "started", worker.pid), ready
            if (index + 1) % 10 == 0:
                print(
                    f"chaos startup ready={index + 1}/{worker_count} "
                    f"elapsed={time.monotonic() - started:.1f}s",
                    flush=True,
                )
        with psycopg.connect(database_url, autocommit=True) as conn:
            starting.set()
            queue = Queue(conn, max_claim_seconds=60)
            reaped = 0
            while True:
                assert time.monotonic() - started < timeout, (
                    "chaos gate exceeded timeout"
                )
                for reader in wait(list(readers), timeout=0.2):
                    try:
                        message = reader.recv()
                    except EOFError:
                        readers.pop(reader)
                        reader.close()
                        continue
                    if message[1] == "started":
                        continue
                        assert message[1] != "failed", message
                    index, boundary, task_id, _ordinal, _attempt = message
                    assert index in plans
                    assert conn.execute(
                        "SELECT status, worker_id FROM tasks WHERE task_id=%s",
                        (task_id,),
                    ).fetchone() == ("running", f"chaos-{index}")
                    os.kill(workers[index].pid, signal.SIGKILL)
                    workers[index].join(timeout=10)
                    assert workers[index].exitcode == -signal.SIGKILL
                    killed.append(message)
                    print(
                        f"SIGKILL worker={index} boundary={boundary} task={task_id}",
                        flush=True,
                    )
                for index, worker in workers.items():
                    if index not in {event[0] for event in killed}:
                        assert worker.exitcode is None, (
                            f"worker {index} exited {worker.exitcode}"
                        )
                reaped += queue.reap()
                now = time.monotonic()
                if now >= next_commit:
                    with psycopg.connect(database_url) as commit_conn:
                        commit_once(
                            Staging(commit_conn),
                            lambda: Catalog.from_settings(settings),
                            Repositories(commit_conn),
                        )
                    next_commit = now + 30
                if now - last_report < 5:
                    continue
                counts = dict(
                    conn.execute("SELECT status, count(*) FROM tasks GROUP BY status")
                )
                done = counts.get("done", 0)
                print(
                    f"chaos elapsed={now - started:.1f}s done={done}/{task_count} "
                    f"killed={len(killed)} reaped={reaped}",
                    flush=True,
                )
                assert counts.get("dead", 0) == 0
                last_report = now
                if done == task_count:
                    break
            assert len(killed) == worker_count // 10
            assert reaped == len(killed)
            assert conn.execute(
                "SELECT count(*) FROM tasks WHERE status <> 'done' "
                "OR outcome IS DISTINCT FROM 'done' "
                "OR saved_count IS DISTINCT FROM 1 OR expected_count IS DISTINCT FROM 1 "
                "OR finished_at IS NULL "
                "OR worker_id IS NOT NULL OR lease_until IS NOT NULL OR claim_deadline IS NOT NULL "
                "OR attempts > max_attempts"
            ).fetchone() == (0,)
            attempts = {
                ordinal: attempt
                for ordinal, attempt in conn.execute(
                    "SELECT (params->>'n')::int, attempts FROM tasks WHERE attempts <> 1"
                )
            }
            assert attempts == {event[3]: 2 for event in killed}
    finally:
        stopping.set()
        starting.set()
        for worker in workers.values():
            worker.join(timeout=10)
            if worker.is_alive():
                worker.kill()
                worker.join(timeout=10)
        for reader in readers:
            reader.close()
    with psycopg.connect(database_url) as conn:
        staging = Staging(conn)
        while commit_once(
            staging, lambda: Catalog.from_settings(settings), Repositories(conn)
        ):
            pass
        assert conn.execute("SELECT count(*) FROM fetch_staging").fetchone() == (0,)
        conn.commit()
    rows, objects = verify_manifest(settings, run_id, task_count, attempts, killed)
    print(
        f"CHAOS PASS tasks={task_count} workers={worker_count} killed={len(killed)} "
        f"manifest_rows={rows} objects={objects} elapsed={time.monotonic() - started:.1f}s",
        flush=True,
    )


@pytest.mark.parametrize("boundary", ["claim_batch", "append_batch", "delete_batch"])
def test_committer_sigkill_durable_boundaries(stack, boundary):
    import psycopg

    from permits.db.repositories import Repositories
    from permits.iceberg.catalog import Catalog
    from permits.iceberg.committer import commit_once
    from permits.storage.staging import Staging

    settings, endpoint, run_id = stack
    database_url = settings.database_url.get_secret_value()
    seed(database_url, 10, 1)
    context = process_context()
    stopping = context.Event()
    starting = context.Event()
    starting.set()
    reader, writer = context.Pipe(duplex=False)
    worker = context.Process(
        target=run_download_worker,
        args=(
            database_url,
            endpoint,
            settings.s3_bucket,
            run_id,
            0,
            stopping,
            starting,
            None,
            writer,
        ),
    )
    worker.start()
    writer.close()
    try:
        with psycopg.connect(database_url, autocommit=True) as conn:
            deadline = time.monotonic() + 60
            while conn.execute(
                "SELECT count(*) FROM tasks WHERE status='done'"
            ).fetchone() != (10,):
                assert time.monotonic() < deadline
                assert worker.exitcode is None
                time.sleep(0.05)
    finally:
        stopping.set()
        worker.join(timeout=10)
        if worker.is_alive():
            worker.kill()
            worker.join(timeout=10)
        reader.close()
    assert worker.exitcode == 0
    reader, writer = context.Pipe(duplex=False)
    committer = context.Process(
        target=run_crashing_committer,
        args=(settings.model_dump(by_alias=True), boundary, writer),
    )
    committer.start()
    writer.close()
    try:
        assert reader.poll(60), "committer never reached the durable boundary"
        assert reader.recv() == boundary
        committer.join(timeout=10)
        assert committer.exitcode == -signal.SIGKILL
    finally:
        if committer.is_alive():
            committer.kill()
            committer.join(timeout=10)
        reader.close()
    with psycopg.connect(database_url) as conn:
        staging = Staging(conn)
        with Catalog.from_settings(settings) as catalog:
            before = catalog.table.scan().to_arrow().num_rows
            assert before == (0 if boundary == "claim_batch" else 10)
            assert commit_once(
                staging, lambda: nullcontext(catalog), Repositories(conn)
            ) == (0 if boundary == "delete_batch" else 10)
            assert (
                commit_once(staging, lambda: nullcontext(catalog), Repositories(conn))
                == 0
            )
        assert conn.execute("SELECT count(*) FROM fetch_staging").fetchone() == (0,)
        conn.commit()
    assert verify_manifest(settings, run_id, 10, {}, []) == (10, 10)
