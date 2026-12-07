from datetime import date
from itertools import product

import psycopg
import pytest
from psycopg.rows import class_row
from psycopg.types.json import Jsonb
from test_migrations import migrate

from permits.cli.recovery import recover_tasks
from permits.core.coverage import plan_counted_source
from permits.core.models import Outcome, Result, Source
from permits.db.queue import Queue
from permits.fetch.errors import ShapeError
from permits.worker.outcomes import from_fetch_error

pytest_plugins = ("test_migrations",)


@pytest.mark.parametrize("platform", ["socrata", "arcgis"])
def test_undated_loss_and_legacy_recovery_preserve_dated_work(db, platform):
    db.execute(
        "UPDATE sources SET platform=%s,host='example.test',"
        "date_from='2020-01-01',date_to='2020-01-31',config=%s "
        "WHERE source_id='portal'",
        (platform, Jsonb({"date_field": "issued_date"})),
    )
    db.commit()
    db.autocommit = True
    with db.cursor(row_factory=class_row(Source)) as cursor:
        source = cursor.execute(
            "SELECT * FROM sources WHERE source_id='portal'"
        ).fetchone()
    queue = Queue(db, max_claim_seconds=3600)
    specs = plan_counted_source(source, source.host, cutoff=date(2020, 1, 31))
    queue.enqueue(source, specs)
    undated_id = db.execute(
        "SELECT task_id FROM tasks WHERE kind='undated'"
    ).fetchone()[0]

    def fail_undated():
        task = queue.claim("http", "worker", task_id=undated_id)
        assert task is not None
        assert queue.finish(
            task, from_fetch_error(ShapeError("Malformed null-date slice response"))
        )
        assert db.execute("SELECT status FROM sources").fetchone() == ("active",)
        assert db.execute(
            "SELECT status FROM tasks WHERE kind='window'"
        ).fetchone() == ("ready",)

    fail_undated()
    assert {spec.kind: spec.scope for spec in specs} == {
        "window": "source",
        "undated": "item",
        "reconcile": "source",
    }
    for status, reopen in [
        ("dead", False),
        ("dead", True),
        ("blocked", True),
        ("done", True),
    ]:
        db.execute(
            "UPDATE tasks SET status=%s,scope='source' WHERE task_id=%s",
            (status, undated_id),
        )
        assert db.execute(
            "SELECT scope FROM tasks WHERE task_id=%s", (undated_id,)
        ).fetchone() == ("source",)
        assert recover_tasks(db, task_id=undated_id, reopen=reopen) == [undated_id]
        assert db.execute(
            "SELECT scope FROM tasks WHERE task_id=%s", (undated_id,)
        ).fetchone() == ("item",)
        fail_undated()
    reconcile_id = db.execute(
        "SELECT task_id FROM tasks WHERE kind='reconcile'"
    ).fetchone()[0]
    reconcile = queue.claim("http", "worker", task_id=reconcile_id)
    assert reconcile is not None and reconcile.scope == "source"
    assert queue.finish(reconcile, Result(Outcome.BROKEN, note="Invalid source count"))
    assert db.execute("SELECT status FROM sources").fetchone() == ("broken",)


def test_scope_migration_preserves_terminal_history_and_downgrades(database_url):
    migrate(database_url, "upgrade", "0022_issuer_inventory")
    with psycopg.connect(database_url) as db:
        db.execute(
            "INSERT INTO sources(source_id,platform,config) VALUES "
            "('socrata','socrata','{}'),('arcgis','arcgis','{}'),('other','ckan','{}')"
        )
        db.execute("INSERT INTO hosts(host) VALUES ('example.test')")
        for platform, kind, status in product(
            ("socrata", "arcgis", "other"),
            ("undated", "window", "reconcile"),
            ("ready", "running", "done", "dead", "blocked"),
        ):
            db.execute(
                "INSERT INTO tasks(source_id,kind,params,params_hash,host,status) "
                "VALUES (%s,%s,'{}',%s,'example.test',%s)",
                (platform, kind, f"{kind}-{status}", status),
            )
    migrate(database_url, "upgrade", "head")
    with psycopg.connect(database_url) as db:
        rows = db.execute(
            "SELECT source_id,kind,status,scope FROM tasks ORDER BY task_id"
        ).fetchall()
        for platform, kind, status, scope in rows:
            assert scope == (
                "item"
                if platform != "other"
                and kind == "undated"
                and status in {"ready", "running"}
                else "source"
            )
    migrate(database_url, "downgrade", "0022_issuer_inventory")
    with psycopg.connect(database_url, autocommit=True) as db:
        assert (
            db.execute(
                "SELECT source_id,kind,status,scope FROM tasks ORDER BY task_id"
            ).fetchall()
            == rows
        )
        queue = Queue(db, max_claim_seconds=3600)
        task_id = db.execute(
            "SELECT task_id FROM tasks WHERE source_id='socrata' "
            "AND kind='undated' AND status='ready'"
        ).fetchone()[0]
        task = queue.claim("http", "rollback", task_id=task_id)
        assert task is not None and task.scope == "item"
        assert queue.finish(
            task, Result(Outcome.BROKEN, note="Malformed null-date row")
        )
        assert db.execute(
            "SELECT status FROM sources WHERE source_id='socrata'"
        ).fetchone() == ("active",)
