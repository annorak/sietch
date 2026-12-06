import json
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from threading import Barrier
from types import SimpleNamespace
from uuid import uuid4

import psycopg
import pytest
import typer
from psycopg import errors, sql
from psycopg.conninfo import make_conninfo
from pydantic import SecretStr
from typer.testing import CliRunner

from permits.cli import reports
from permits.discovery.issuers import STATE_FIPS

pytest_plugins = ("test_migrations",)


def context(database_url):
    return SimpleNamespace(
        obj=SimpleNamespace(
            database_url=SecretStr(database_url), backfill_as_of=date(2020, 1, 10)
        )
    )


def invoke(command, database_url):
    app = typer.Typer()
    app.command()(command)
    result = CliRunner().invoke(
        app, [], obj=context(database_url).obj, catch_exceptions=False
    )
    assert result.exit_code == 0, result.output
    return json.loads(result.stdout)


def add_task(db, status="ready", lane="http"):
    return db.execute(
        "INSERT INTO tasks(source_id,kind,params,params_hash,host,status,lane) "
        "VALUES ('portal','page','{}',%s,'example.test',%s,%s) RETURNING task_id",
        (uuid4().hex, status, lane),
    ).fetchone()[0]


def test_events_survive_retries_and_roll_back_with_outcome(db):
    task_id = add_task(db)
    for status in ("running", "done", "done", "ready", "running", "dead"):
        db.execute("UPDATE tasks SET status=%s WHERE task_id=%s", (status, task_id))
    assert db.execute(
        "SELECT status FROM ops_task_events ORDER BY event_id"
    ).fetchall() == [("done",), ("dead",)]
    for status in ("broken", "broken", "active", "gone"):
        db.execute("UPDATE sources SET status=%s", (status,))
    assert db.execute(
        "SELECT status FROM ops_source_events ORDER BY event_id"
    ).fetchall() == [("active",), ("broken",), ("active",), ("gone",)]

    with pytest.raises(RuntimeError), db.transaction():
        db.execute("UPDATE tasks SET status='blocked' WHERE task_id=%s", (task_id,))
        db.execute("UPDATE sources SET status='blocked'")
        raise RuntimeError("Roll back the operation")
    assert db.execute("SELECT count(*) FROM ops_task_events").fetchone() == (2,)
    assert db.execute("SELECT count(*) FROM ops_source_events").fetchone() == (4,)


def test_migration_does_not_invent_status_or_pause_history(database_url):
    from test_migrations import migrate

    migrate(database_url, "upgrade", "0008_records_request_history")
    with psycopg.connect(database_url) as db:
        db.execute(
            "INSERT INTO sources(source_id,platform,config,status) "
            "VALUES ('old','mock','{}','broken')"
        )
        db.execute(
            "INSERT INTO tasks(source_id,kind,params,params_hash,host,status) "
            "VALUES ('old','page','{}','old','example.test','dead')"
        )
        db.execute(
            "INSERT INTO hosts(host,paused_until) "
            "VALUES ('example.test',now()+interval '1 hour')"
        )
    migrate(database_url, "upgrade", "head")
    with psycopg.connect(database_url) as db:
        assert db.execute("SELECT count(*) FROM ops_task_events").fetchone() == (0,)
        assert db.execute("SELECT count(*) FROM ops_source_events").fetchone() == (0,)
        assert db.execute(
            "SELECT h.paused_since=history.started_at FROM hosts h CROSS JOIN ops_history history"
        ).fetchone() == (True,)
        assert db.execute("SELECT started_at <= now() FROM ops_history").fetchone() == (
            True,
        )


def test_progress_is_private_consistent_and_idempotent(db, database_url):
    task_id = add_task(db)
    db.execute(
        "INSERT INTO ops_task_events(task_id,source_id,lane,status,occurred_at) "
        "VALUES (%s,'portal','http','done',date_trunc('hour',now())-interval '1 hour')",
        (task_id,),
    )
    db.execute("UPDATE issuers SET population=100 WHERE issuer_id='city'")
    db.execute(
        "INSERT INTO cells(issuer_id,permit_type,status) "
        "VALUES ('city','test_type','covered')"
    )
    db.execute(
        "UPDATE sources SET config='{\"secret\":\"config-private\"}',notes='source-private'"
    )
    db.execute(
        "INSERT INTO sources(source_id,issuer_id,platform,config) "
        "SELECT 'extra-'||n,'city','socrata','{}' FROM generate_series(1,25) n"
    )
    db.execute(
        "INSERT INTO records_requests(issuer_id,permit_types,requester,notes,next_followup_at) "
        "VALUES ('city',ARRAY['test_type'],'person-private','request-private',"
        "(now() AT TIME ZONE 'UTC')::date)"
    )
    db.execute(
        "INSERT INTO fetch_staging(fetch_id,origin,bytes,sha256,s3_key,fetched_at,batch_id) "
        "VALUES (%s,'crawler',42,%s,'raw/fixture',now()-interval '45 minutes',%s)",
        (uuid4(), "a" * 64, uuid4()),
    )
    db.execute(
        "INSERT INTO completeness_checks(source_id,check_name,passed,details) "
        "VALUES ('portal','slice_counts',false,'{}'),('portal','slice_counts',true,'{}')"
    )
    db.execute(
        "INSERT INTO ops_reconciliations(missing_objects,orphan_objects) VALUES (0,2)"
    )
    db.commit()
    first = invoke(
        reports.report_progress,
        make_conninfo(database_url, options="-c timezone=Pacific/Honolulu"),
    )
    assert first["backfill_as_of"] == "2020-01-10"
    assert first["report_hour"].endswith("+00:00")
    assert first["coverage"]["coverage"]["covered_percent"] == 100
    assert first["storage"]["pending_rows"] == 1
    assert float(first["storage"]["oldest_pending_seconds"]) >= 2700
    assert float(first["storage"]["oldest_unbatched_seconds"]) == 0
    assert first["checks"] == [
        {"check_name": "slice_counts", "checks": 1, "failed": 0, "waived": 0}
    ]
    assert first["reconciliation"]["orphan_objects"] == 2
    assert first["records_requests"][0]["due"] == 1
    assert first["sources"]["total_sources"] == 26
    assert first["sources"]["listed_sources"] == len(first["sources"]["sources"]) == 20
    assert first["sources"]["by_platform_status"] == [
        {"platform": "socrata", "status": "active", "count": 26}
    ]
    assert all(not window["history_complete"] for window in first["windows"])
    assert first["phase_etas"][1]["estimated_seconds"] is None
    assert "private" not in json.dumps(first)
    db.execute("UPDATE tasks SET status='done' WHERE task_id=%s", (task_id,))
    db.commit()
    assert invoke(reports.report_progress, database_url) == first
    assert db.execute("SELECT count(*) FROM ops_report_snapshots").fetchone() == (1,)


def test_progress_uses_one_snapshot_during_concurrent_updates(
    db, database_url, monkeypatch
):
    task_id = add_task(db)
    db.commit()
    original = reports._get_coverage

    def change_after_read(connection, permit_type):
        result = original(connection, permit_type)
        if permit_type is None:
            with psycopg.connect(database_url) as peer:
                peer.execute("UPDATE sources SET status='broken'")
                peer.execute(
                    "UPDATE tasks SET status='done' WHERE task_id=%s", (task_id,)
                )
        return result

    monkeypatch.setattr(reports, "_get_coverage", change_after_read)
    report = invoke(reports.report_progress, database_url)
    assert report["sources"]["sources"][0]["status"] == "active"
    assert report["tasks"] == [{"lane": "http", "status": "ready", "count": 1}]
    assert db.execute("SELECT status FROM sources").fetchone() == ("broken",)
    assert db.execute("SELECT status FROM tasks").fetchone() == ("done",)


def test_completed_hour_windows_and_known_queue_eta(db, database_url):
    hour = db.execute(
        "SELECT date_trunc('hour',now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC'"
    ).fetchone()[0]
    db.execute("UPDATE ops_history SET started_at=%s", (hour - timedelta(days=3),))
    task_id = add_task(db)
    add_task(db)
    add_task(db, lane="browser")
    add_task(db, lane="browser")
    add_task(db, status="done", lane="discovery")
    for status, occurred_at in (
        ("done", hour - timedelta(hours=1)),
        ("done", hour - timedelta(minutes=1)),
        ("dead", hour - timedelta(minutes=30)),
        ("done", hour),
        ("done", hour - timedelta(hours=25)),
        ("done", hour - timedelta(hours=25, seconds=1)),
    ):
        db.execute(
            "INSERT INTO ops_task_events(task_id,source_id,lane,status,occurred_at) "
            "VALUES (%s,'portal','http',%s,%s)",
            (task_id, status, occurred_at),
        )
    db.commit()
    report = invoke(reports.report_progress, database_url)
    windows = {row["name"]: row for row in report["windows"]}
    assert windows["last_hour"]["history_complete"]
    assert windows["last_hour"]["terminal_events"] == [
        {"lane": "http", "status": "dead", "count": 1},
        {"lane": "http", "status": "done", "count": 2},
    ]
    assert windows["yesterday_hour"]["terminal_events"] == [
        {"lane": "http", "status": "done", "count": 1}
    ]
    phases = {row["phase"]: row for row in report["phase_etas"]}
    assert phases["download"]["ready_running_tasks"] == 4
    assert phases["download"]["successful_terminal_events_24h"] == 2
    assert phases["download"]["estimated_seconds"] == 172800
    assert phases["discovery"]["estimated_seconds"] == 0


def test_concurrent_reporters_publish_one_snapshot(db, database_url, monkeypatch):
    db.commit()
    barrier = Barrier(2, timeout=10)
    payloads = []
    monkeypatch.setattr(
        reports.typer, "echo", lambda payload: payloads.append(json.loads(payload))
    )

    def publish():
        barrier.wait()
        reports.report_progress(context(database_url))

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda _: publish(), range(2)))
    assert len(payloads) == 2 and payloads[0] == payloads[1]
    assert db.execute("SELECT count(*) FROM ops_report_snapshots").fetchone() == (1,)


def test_failed_report_rolls_back_and_releases_lock(db, database_url, monkeypatch):
    db.commit()
    original = reports._get_sources

    def fail(_db, _limit):
        raise RuntimeError("Failed to read sources")

    monkeypatch.setattr(reports, "_get_sources", fail)
    with pytest.raises(RuntimeError, match="Failed to read sources"):
        invoke(reports.report_progress, database_url)
    assert db.execute("SELECT count(*) FROM ops_report_snapshots").fetchone() == (0,)
    monkeypatch.setattr(reports, "_get_sources", original)
    assert invoke(reports.report_progress, database_url)["schema_version"] == 1


def test_restricted_roles_can_capture_events_and_publish_reports(db, database_url):
    task_id = add_task(db)
    db.commit()
    role_name = "ops_test_" + uuid4().hex
    role = sql.Identifier(role_name)
    restricted_url = make_conninfo(database_url, options=f"-c role={role_name}")
    with psycopg.connect(database_url, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(role))
        try:
            admin.execute(sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(role))
            admin.execute(
                sql.SQL("GRANT SELECT,UPDATE ON tasks,sources TO {}").format(role)
            )
            with psycopg.connect(restricted_url, autocommit=True) as restricted:
                restricted.execute(
                    "UPDATE tasks SET status='dead' WHERE task_id=%s", (task_id,)
                )
                restricted.execute("UPDATE sources SET status='broken'")
                with pytest.raises(errors.InsufficientPrivilege):
                    restricted.execute("SELECT * FROM ops_task_events")
            assert admin.execute("SELECT status FROM ops_task_events").fetchone() == (
                "dead",
            )
            admin.execute(
                sql.SQL("REVOKE SELECT,UPDATE ON tasks,sources FROM {}").format(role)
            )
            views = admin.execute(
                "SELECT viewname FROM pg_views WHERE schemaname='public' AND viewname LIKE 'ops_monitor_%'"
            ).fetchall()
            for (view,) in views:
                admin.execute(
                    sql.SQL("GRANT SELECT ON {} TO {}").format(
                        sql.Identifier(view), role
                    )
                )
            admin.execute(
                sql.SQL("GRANT SELECT,INSERT ON ops_report_snapshots TO {}").format(
                    role
                )
            )
            assert (
                invoke(reports.report_progress, restricted_url)["schema_version"] == 1
            )
            assert (
                invoke(reports.report_sources, restricted_url)["sources"][0]["status"]
                == "broken"
            )
            assert (
                invoke(reports.report_coverage, restricted_url)["tasks"][0]["status"]
                == "dead"
            )
            with psycopg.connect(restricted_url, autocommit=True) as restricted:
                with pytest.raises(errors.InsufficientPrivilege):
                    restricted.execute("SELECT * FROM records_requests")
                with pytest.raises(errors.InsufficientPrivilege):
                    restricted.execute("UPDATE ops_report_snapshots SET payload='{}'")
        finally:
            admin.execute(sql.SQL("DROP OWNED BY {}").format(role))
            admin.execute(sql.SQL("DROP ROLE {}").format(role))


@pytest.mark.parametrize("cells", [False, True])
def test_coverage_lists_all_missing_rules_independent_of_cells(
    db, database_url, tmp_path, monkeypatch, cells
):
    monkeypatch.chdir(tmp_path)
    rules = tmp_path / "config" / "rules"
    rules.mkdir(parents=True)
    (rules / "CA.yaml").write_text("state: CA\nrules: []\n")
    (rules / "AK.yaml.example").write_text("state: AK\nrules: []\n")
    db.execute("UPDATE issuers SET state_code='OK'")
    db.execute(
        "INSERT INTO issuers(issuer_id,level,kind,name,state_code,seed_source) VALUES "
        "('no-cells','state','state_agency','Fixture Agency','AK','fixture'),"
        "('federal','federal','federal_agency','Federal Fixture','OK','fixture'),"
        "('ruled','local','municipality','Ruled Fixture','CA','fixture')"
    )
    if cells:
        db.execute(
            "INSERT INTO permit_types(code,family,name,description) "
            "VALUES ('building','building_trades','Building','Fixture')"
        )
        db.execute(
            "INSERT INTO cells(issuer_id,permit_type,status,evidence) VALUES "
            "('city','building','covered','{\"generation\":{\"explicit\":true}}'),"
            "('city','test_type','covered','{\"generation\":{\"baseline\":true}}')"
        )
    db.commit()
    report = invoke(reports.report_coverage, database_url)
    counts = {row["state"]: row["issuers"] for row in report["missing_rules"]}
    assert set(counts) == set(STATE_FIPS.values()) - {"CA"}
    assert counts["OK"] == counts["AK"] == 1
    assert counts["DC"] == counts["GU"] == 0
    assert report["unruled_issuers"] == 2
    custom_rules = tmp_path / "reviewed-rules"
    rules.rename(custom_rules)
    app = typer.Typer()
    app.command()(reports.report_coverage)
    filtered = CliRunner().invoke(
        app,
        ["--permit-type", "absent", "--rules-dir", str(custom_rules)],
        obj=context(database_url).obj,
        catch_exceptions=False,
    )
    assert filtered.exit_code == 0, filtered.output
    payload = json.loads(filtered.stdout)
    assert payload["missing_rules"] == report["missing_rules"]
    assert payload["unruled_issuers"] == 2
    assert payload["coverage"]["covered_percent"] is None
