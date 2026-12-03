"""Exercise the source lifecycle against the local mock portal, Postgres, and MinIO."""

import json
import signal
import socket
from contextlib import closing
from datetime import date
from threading import Thread

import uvicorn
from mockportal.app import create_app
from typer.testing import CliRunner

from permits.cli import app
from permits.core.config import load_settings
from permits.db.queue import Queue
from permits.storage.client import create_s3_client

pytest_plugins = ("test_migrations",)


def permits(*args):
    result = CliRunner().invoke(app, args, catch_exceptions=False)
    assert result.exit_code == 0, result.output
    return result.stdout.strip()


def test_mock_source_completes_through_worker(db, database_url, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", database_url)
    monkeypatch.setenv("BACKFILL_AS_OF", "2020-01-10")
    monkeypatch.setenv("METRICS_PORT", "0")
    monkeypatch.setenv("S3_BUCKET", "permits-local-source-workflow")
    settings = load_settings()
    with closing(create_s3_client(settings)) as s3:
        try:
            s3.create_bucket(Bucket=settings.s3_bucket)
        except s3.exceptions.BucketAlreadyOwnedByYou:
            pass

    db.execute(
        "UPDATE issuers SET name='Mock City', population=100 WHERE issuer_id='city'"
    )
    db.execute(
        "INSERT INTO permit_types VALUES ('building','trade','Building','Fixture')"
    )
    db.execute(
        "INSERT INTO issuers (issuer_id,level,kind,name,population,seed_source) "
        "VALUES ('town','local','municipality','Neighboring Town',40,'fixture')"
    )
    db.execute(
        "INSERT INTO cells (issuer_id, permit_type) VALUES ('city','building'),('town','building')"
    )
    db.execute("INSERT INTO hosts (host,min_interval_ms) VALUES ('127.0.0.1',0)")
    db.commit()
    claim = Queue.claim

    def drain_when_idle(self, lane, worker_id):
        task = claim(self, lane, worker_id)
        if task is None:
            signal.raise_signal(signal.SIGTERM)
        return task

    monkeypatch.setattr(Queue, "claim", drain_when_idle)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        url = f"http://127.0.0.1:{listener.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(create_app(), log_level="error"))
        thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            added = permits(
                "sources",
                "add",
                "--issuer",
                "city",
                "--platform",
                "mock",
                "--config",
                json.dumps({"base_url": url, "scenario": "source-workflow"}),
                "--cells",
                "building,town:building",
            )
            source_id = added.split(":", 1)[0]
            permits("sources", "verify", source_id)
            permits("worker", "--lane", "discovery")
            assert (
                json.loads(permits("sources", "show", source_id))["config"]["scenario"]
                == "source-workflow"
            )
            permits("sources", "plan", source_id)
            permits("sources", "replan", source_id)
            permits("sources", "pause", source_id)
            permits("worker", "--lane", "http")
            assert db.execute(
                "SELECT status FROM tasks WHERE source_id=%s", (source_id,)
            ).fetchall() == [("ready",)]
            permits("sources", "resume", source_id)
            permits("worker", "--lane", "http")
        finally:
            server.should_exit = True
            thread.join(timeout=10)
    assert db.execute(
        "SELECT status FROM sources WHERE source_id=%s", (source_id,)
    ).fetchone() == ("done",)
    assert db.execute(
        "SELECT issuer_id, status, covered_from, covered_to FROM cells ORDER BY issuer_id"
    ).fetchall() == [
        (issuer, "covered", date(2020, 1, 1), date(2020, 1, 10))
        for issuer in ("city", "town")
    ]
    assert dict(
        db.execute(
            "SELECT check_name,passed FROM completeness_checks WHERE source_id=%s",
            (source_id,),
        )
    ) == dict.fromkeys(
        ("slice_counts", "window_coverage", "empty_months", "task_states"), True
    )
    assert db.execute(
        "SELECT sum(saved_count) FROM tasks WHERE source_id=%s AND status='done'",
        (source_id,),
    ).fetchone() == (30,)
    task_id, saved = db.execute(
        "SELECT task_id, saved_count FROM tasks WHERE source_id=%s AND status='done' "
        "ORDER BY task_id LIMIT 1",
        (source_id,),
    ).fetchone()
    replay_args = ("sources", "replay", source_id, "--task", str(task_id))
    replay = json.loads(permits(*replay_args))
    assert replay["outcome"] == "done" and replay["saved_count"] == saved
    permits("commit", "--once")
    assert db.execute(
        "SELECT count(*) FROM fetch_staging WHERE task_id=%s", (task_id,)
    ).fetchone() == (0,)
    assert json.loads(permits(*replay_args)) == replay
    checks = json.loads(permits("checks", "run", "--source", source_id, "--tier", "1"))
    assert all(check["passed"] for check in checks["checks"])
    sources = json.loads(permits("report", "sources"))["sources"]
    assert any(
        row["source_id"] == source_id
        and row["status"] == "done"
        and row["backlog"] == 0
        for row in sources
    )
    coverage = json.loads(permits("report", "coverage"))["coverage"]
    assert coverage["covered_percent"] == coverage["population_weighted_percent"] == 100


def test_coverage_counts_each_applicable_cell_once(db, database_url, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", database_url)
    db.execute(
        "UPDATE issuers SET state_code='CA', population=100 WHERE issuer_id='city'"
    )
    db.execute(
        "INSERT INTO issuers(issuer_id,level,kind,name,state_code,population,seed_source) VALUES "
        "('town','local','municipality','Town','CA',900,'test'),"
        "('unknown','local','municipality','Unknown','CA',NULL,'test'),"
        "('excluded','local','municipality','Excluded','CA',500,'test')"
    )
    db.execute(
        "INSERT INTO cells(issuer_id, permit_type, status, reason) VALUES "
        "('city','test_type','covered',NULL), ('town','test_type','expected',NULL),"
        "('unknown','test_type','covered',NULL), ('excluded','test_type','not_applicable','reviewed')"
    )
    db.commit()
    report = json.loads(permits("report", "coverage", "--permit-type", "test_type"))
    assert report["cells"] == {"covered": 2, "expected": 1, "not_applicable": 1}
    stats = report["coverage"]
    assert stats["covered_cells"] == 2 and stats["applicable_cells"] == 3
    assert stats["missing_population_cells"] == 1
    assert stats["covered_percent"] == 200 / 3
    assert stats["population_weighted_percent"] == 10
    assert report["by_level_state"] == [{"level": "local", "state": "CA", **stats}]
    empty = json.loads(permits("report", "coverage", "--permit-type", "building"))[
        "coverage"
    ]
    assert (
        empty["covered_percent"] is None
        and empty["population_weighted_percent"] is None
    )
