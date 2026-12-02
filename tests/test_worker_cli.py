"""Exercise signal drain, metrics and maintenance commands through installed entry points."""

import asyncio
import json
import os
import signal
import socket
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from threading import Event, Thread

import httpx
import uvicorn
from mockportal.app import create_app
from psycopg.types.json import Jsonb

from permits.core.config import load_settings
from permits.storage.client import create_s3_client

pytest_plugins = ("test_migrations",)


def test_sigterm_drains_one_claim_and_reap_recovers_an_expired_claim(
    db, database_url, monkeypatch
):
    entered, release = Event(), Event()
    portal = create_app()

    @portal.middleware("http")
    async def wait_for_sigterm(request, call_next):
        if request.url.path == "/search":
            entered.set()
            if not await asyncio.to_thread(release.wait, 30):
                raise TimeoutError("worker drain check did not release mock request")
        return await call_next(request)

    command = str(Path(sys.executable).with_name("permits"))
    monkeypatch.setenv("DATABASE_URL", database_url)
    monkeypatch.setenv("PERMITS_ENV", "local")
    monkeypatch.setenv("S3_BUCKET", "permits-local-worker-cli-test")
    monkeypatch.setenv("S3_ENDPOINT", "http://127.0.0.1:9000")
    monkeypatch.setenv("ICEBERG_CATALOG", "sql")
    monkeypatch.setenv("METRICS_PORT", "0")
    monkeypatch.setenv("BACKFILL_AS_OF", "2020-01-10")
    settings = load_settings()
    with closing(create_s3_client(settings)) as s3:
        try:
            s3.create_bucket(Bucket=settings.s3_bucket)
        except s3.exceptions.BucketAlreadyOwnedByYou:
            pass
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        url = f"http://127.0.0.1:{listener.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(portal, log_level="error"))
        thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        db.execute(
            "UPDATE sources SET platform='mock',host='127.0.0.1',config=%s WHERE source_id='portal'",
            (Jsonb({"base_url": url, "max_results": 10}),),
        )
        db.execute("INSERT INTO hosts(host,min_interval_ms) VALUES ('127.0.0.1',0)")
        for lane, day in [("http", 1), ("http", 2), ("browser", 3)]:
            bound = f"2020-01-0{day}"
            db.execute(
                "INSERT INTO tasks(source_id,kind,host,lane,params,params_hash,priority) "
                "VALUES ('portal','window','127.0.0.1',%s,%s,%s,%s)",
                (lane, Jsonb({"from": bound, "to": bound}), bound, day),
            )
        db.commit()
        process = subprocess.Popen(
            [command, "worker", "--lane", "http"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            assert entered.wait(20), "worker did not reach mock portal"
            started = json.loads(process.stdout.readline())
            assert started["event"] == "worker_started"
            response = httpx.get(
                f"http://127.0.0.1:{started['metrics_port']}/metrics", trust_env=False
            )
            assert 'permits_worker_claims_total{lane="http"} 1.0' in response.text
            os.kill(process.pid, signal.SIGTERM)
            release.set()
            output, _ = process.communicate(timeout=30)
            assert process.returncode == 0, output
            assert [json.loads(line)["event"] for line in output.splitlines()] == [
                "task_outcome",
                "worker_drained",
            ]
        finally:
            release.set()
            if process.poll() is None:
                process.kill()
                process.wait()
            server.should_exit = True
            thread.join(timeout=10)
    assert db.execute("SELECT status FROM tasks ORDER BY priority").fetchall() == [
        ("done",),
        ("ready",),
        ("ready",),
    ]
    assert db.execute("SELECT count(*) FROM fetch_staging").fetchone() == (2,)
    db.execute(
        "UPDATE tasks SET status='running',worker_id='killed',attempts=1,"
        "lease_until=now()-interval '1 second',claim_deadline=now() WHERE priority=2"
    )
    db.commit()
    assert "Reaped 1 expired leases" in subprocess.check_output(
        [command, "reap"], text=True
    )
    report = json.loads(
        subprocess.check_output([command, "report", "coverage"], text=True)
    )
    assert report["tasks"] == [
        {"lane": "browser", "status": "ready", "count": 1},
        {"lane": "http", "status": "ready", "count": 1},
        {"lane": "http", "status": "done", "count": 1},
    ]
