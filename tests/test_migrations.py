import subprocess
import sys
from uuid import uuid4

import psycopg
import pytest
from psycopg import errors, sql

COMPOSE_URL = "postgresql://permits:permits@127.0.0.1:5432"
TABLES = {
    "discovery_episode_cells",
    "discovery_claims",
    "discovery_work",
    "discovery_observations",
    "recall_audits",
    "recall_samples",
    "review_decisions",
    "finder_daily_spend",
    "finder_budgets",
    "finder_response_cache",
    "finder_cache_uses",
    "finder_send_reservations",
    "robots_cache",
    "pending_rediscovery",
    "ops_history",
    "ops_task_events",
    "ops_source_events",
    "ops_report_snapshots",
    "ops_reconciliations",
    "bulk_file_validators",
    "issuers",
    "issuer_bps",
    "issuer_permit_types",
    "permit_types",
    "cells",
    "candidates",
    "sources",
    "source_cells",
    "tasks",
    "hosts",
    "fetch_staging",
    "records_requests",
    "records_request_events",
    "records_request_receipts",
    "completeness_checks",
}


@pytest.fixture
def database_url():
    name = f"permits_test_{uuid4().hex}"
    identifier = sql.Identifier(name)
    with psycopg.connect(f"{COMPOSE_URL}/postgres", autocommit=True) as admin:
        admin.execute(
            sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(identifier)
        )
        try:
            yield f"{COMPOSE_URL}/{name}"
        finally:
            admin.execute(sql.SQL("DROP DATABASE {}").format(identifier))


def migrate(url, direction, revision):
    subprocess.run(
        [sys.executable, "-m", "alembic", direction, revision],
        env={"PERMITS_ENV": "local", "DATABASE_URL": url},
        check=True,
    )


@pytest.fixture
def db(database_url):
    migrate(database_url, "upgrade", "head")
    with psycopg.connect(database_url) as connection:
        connection.execute(
            "INSERT INTO issuers (issuer_id, level, kind, name, seed_source) "
            "VALUES ('city', 'local', 'municipality', 'Test City', 'fixture')"
        )
        connection.execute(
            "INSERT INTO permit_types (code, family, name, description) "
            "VALUES ('test_type', 'test_family', 'Test permit', 'Test description')"
        )
        connection.execute(
            "INSERT INTO sources (source_id, issuer_id, platform, config) "
            "VALUES ('portal', 'city', 'socrata', '{}')"
        )
        yield connection


def test_tasks_reject_duplicate_work(db):
    insert = (
        "INSERT INTO tasks (source_id, kind, params, params_hash, host) "
        "VALUES ('portal', 'page', '{}', 'same-hash', 'example.test')"
    )
    db.execute(insert)
    with pytest.raises(errors.UniqueViolation):
        db.execute(insert)


def test_upgrade_preserves_running_lease(database_url):
    migrate(database_url, "upgrade", "0001_schema")
    with psycopg.connect(database_url) as connection:
        connection.execute(
            "INSERT INTO sources (source_id, platform, config, host) "
            "VALUES ('portal', 'socrata', '{}', 'example.test')"
        )
        (deadline,) = connection.execute(
            "INSERT INTO tasks "
            "(source_id, kind, params, params_hash, host, status, attempts, "
            "worker_id, lease_until) VALUES ('portal', 'page', '{}', 'p1', "
            "'example.test', 'running', 1, 'worker-a', now() + interval '5 minutes') "
            "RETURNING lease_until"
        ).fetchone()

    migrate(database_url, "upgrade", "head")
    with psycopg.connect(database_url) as connection:
        row = connection.execute(
            "SELECT status, worker_id, attempts, lease_until, claim_deadline FROM tasks"
        ).fetchone()
    assert row == ("running", "worker-a", 1, deadline, deadline)


def test_scope_upgrade_preserves_terminal_history_and_closes_stopped_work(database_url):
    migrate(database_url, "upgrade", "0011_manifest_change")
    with psycopg.connect(database_url) as connection:
        connection.execute(
            "INSERT INTO sources(source_id,platform,config,status) "
            "VALUES ('pdf','pdf_listing','{}','broken'),('api','socrata','{}','active'),"
            "('ambiguous','pdf_listing','{}','gone')"
        )
        (root,) = connection.execute(
            "INSERT INTO tasks(source_id,kind,params,params_hash,host,status,outcome,last_error) "
            "VALUES ('pdf','page','{\"visited\":[]}','p','pdf.test','dead','broken','lost listing') RETURNING task_id"
        ).fetchone()
        connection.execute(
            "INSERT INTO tasks(source_id,kind,params,params_hash,host,parent_task_id) "
            "VALUES ('pdf','file','{}','f','pdf.test',%s),('api','window','{}','w','api.test',NULL)",
            (root,),
        )
        connection.execute(
            "INSERT INTO tasks(source_id,kind,params,params_hash,host,status,outcome) VALUES "
            "('ambiguous','file','{}','a','pdf.test','dead','gone'),"
            "('ambiguous','file','{}','b','pdf.test','dead','gone'),"
            "('ambiguous','file','{}','c','pdf.test','ready',NULL)"
        )
    migrate(database_url, "upgrade", "head")
    with psycopg.connect(database_url) as connection:
        assert connection.execute(
            "SELECT scope,status,last_error,stopped_by_task_id FROM tasks ORDER BY task_id"
        ).fetchall() == [
            ("source", "dead", "lost listing", None),
            ("item", "dead", "source_stopped", root),
            ("source", "ready", None, None),
            ("item", "dead", None, None),
            ("item", "dead", None, None),
            ("item", "dead", "source_stopped", None),
        ]


def test_blocked_cell_requires_reason(db):
    insert = (
        "INSERT INTO cells (issuer_id, permit_type, status, reason) "
        "VALUES ('city', 'test_type', 'blocked', %s)"
    )
    with pytest.raises(errors.CheckViolation), db.transaction():
        db.execute(insert, (None,))
    db.execute(insert, ("Login required",))


def test_candidates_reject_duplicate_url_for_unknown_issuer(db):
    insert = "INSERT INTO candidates (url, finder) VALUES (%s, %s)"
    db.execute(insert, ("https://example.test/permits", "catalog"))
    with pytest.raises(errors.UniqueViolation):
        db.execute(insert, ("https://example.test/permits", "crawl"))


def test_source_cells_require_existing_cell(db):
    link = (
        "INSERT INTO source_cells (source_id, issuer_id, permit_type) "
        "VALUES ('portal', 'city', 'test_type')"
    )
    with pytest.raises(errors.ForeignKeyViolation), db.transaction():
        db.execute(link)
    db.execute(
        "INSERT INTO cells (issuer_id, permit_type) VALUES ('city', 'test_type')"
    )
    db.execute(link)


def test_migrations_round_trip(database_url):
    def tables():
        with psycopg.connect(database_url) as connection:
            rows = connection.execute(
                "SELECT tablename FROM pg_tables WHERE schemaname = 'public' "
                "AND tablename <> 'alembic_version'"
            )
            return {name for (name,) in rows}

    assert tables() == set()
    migrate(database_url, "upgrade", "head")
    assert tables() == TABLES
    migrate(database_url, "downgrade", "base")
    assert tables() == set()
    migrate(database_url, "upgrade", "head")
    assert tables() == TABLES


def test_host_interval_migration_preserves_grants_and_refuses_lossy_rollback(
    database_url, capfd
):
    migrate(database_url, "upgrade", "0013_robots_cache")
    with psycopg.connect(database_url) as db:
        db.execute("GRANT SELECT ON ops_monitor_hosts TO PUBLIC")
        db.execute("GRANT UPDATE (host) ON ops_monitor_hosts TO PUBLIC")
        db.execute("ALTER DEFAULT PRIVILEGES GRANT DELETE ON TABLES TO PUBLIC")
        db.execute("INSERT INTO hosts (host,min_interval_ms) VALUES ('slow.test',1500)")
    migrate(database_url, "upgrade", "head")
    grants = """
        SELECT privilege_type, '' FROM pg_class, LATERAL aclexplode(relacl)
        WHERE oid='ops_monitor_hosts'::regclass AND grantee=0
        UNION ALL
        SELECT privilege_type, attname FROM pg_attribute, LATERAL aclexplode(attacl)
        WHERE attrelid='ops_monitor_hosts'::regclass AND grantee=0
        ORDER BY 1, 2
    """
    with psycopg.connect(database_url) as db:
        assert db.execute(grants).fetchall() == [("SELECT", ""), ("UPDATE", "host")]
        assert db.execute(
            "SELECT min_interval_ms FROM ops_monitor_hosts"
        ).fetchone() == (1500,)
        db.execute("UPDATE hosts SET min_interval_ms=2592000000")
    with pytest.raises(subprocess.CalledProcessError):
        migrate(database_url, "downgrade", "0013_robots_cache")
    assert "Review host intervals outside the integer range" in capfd.readouterr().err
    with psycopg.connect(database_url) as db:
        assert db.execute(
            "SELECT min_interval_ms FROM ops_monitor_hosts"
        ).fetchone() == (2592000000,)
        db.execute("UPDATE hosts SET min_interval_ms=1500")
    migrate(database_url, "downgrade", "0013_robots_cache")
    with psycopg.connect(database_url) as db:
        assert db.execute(grants).fetchall() == [("SELECT", ""), ("UPDATE", "host")]
        assert db.execute(
            "SELECT pg_typeof(min_interval_ms)::text, min_interval_ms FROM ops_monitor_hosts"
        ).fetchone() == ("integer", 1500)


def test_request_migration_preserves_discovery_drafts_and_cancelled_requests(
    database_url,
):
    migrate(database_url, "upgrade", "0007_task_month_counts")
    with psycopg.connect(database_url) as db:
        db.execute(
            "INSERT INTO issuers(issuer_id,level,kind,name,seed_source) VALUES ('city','local','municipality','City','fixture')"
        )
        db.execute(
            "INSERT INTO records_requests(issuer_id,permit_types,updated_at) VALUES ('city', ARRAY['building'], '2026-02-06 12:00+00')"
        )
    migrate(database_url, "upgrade", "head")
    with psycopg.connect(database_url) as db:
        assert db.execute(
            "SELECT next_followup_at::text FROM records_requests"
        ).fetchone() == ("2026-02-13",)
        db.execute("UPDATE records_requests SET status='closed',next_followup_at=NULL")
    migrate(database_url, "downgrade", "0007_task_month_counts")
    with psycopg.connect(database_url) as db:
        assert db.execute(
            "SELECT status, filed_at FROM records_requests"
        ).fetchone() == ("closed", None)


def test_doctor_requires_current_migrations(database_url):
    from pydantic import SecretStr

    from permits.cli.doctor import ProbeFailure, check_postgres
    from permits.core.config import Settings

    settings = Settings(database_url=SecretStr(database_url))
    with pytest.raises(ProbeFailure, match="uv run alembic upgrade head"):
        check_postgres(settings)
    migrate(database_url, "upgrade", "head")
    assert "migrations at head" in check_postgres(settings)
    with psycopg.connect(database_url) as connection:
        connection.execute(
            "UPDATE alembic_version SET version_num = 'unknown_revision'"
        )
    with pytest.raises(ProbeFailure, match="migrations"):
        check_postgres(settings)


def test_load_taxonomy_upserts_and_preserves_other_codes(database_url, monkeypatch):
    from typer.testing import CliRunner

    from permits.cli import app

    migrate(database_url, "upgrade", "head")
    monkeypatch.setenv("PERMITS_ENV", "local")
    monkeypatch.setenv("DATABASE_URL", database_url)
    with psycopg.connect(database_url) as connection:
        connection.execute(
            "INSERT INTO permit_types (code, family, name, description) VALUES "
            "('building', 'stale', 'Old name', 'Old description'), "
            "('local_code', 'local', 'Local permit', 'Local description')"
        )
    runner = CliRunner()
    for _ in range(2):
        result = runner.invoke(app, ["load-taxonomy"])
        assert result.exit_code == 0, result.output

    with psycopg.connect(database_url) as connection:
        assert connection.execute(
            "SELECT family, name, description FROM permit_types WHERE code = 'building'"
        ).fetchone() == (
            "building_trades",
            "Building permit",
            "Construction or alteration of a building.",
        )
        assert connection.execute("SELECT count(*) FROM permit_types").fetchone() == (
            49,
        )
        assert connection.execute(
            "SELECT name FROM permit_types WHERE code = 'local_code'"
        ).fetchone() == ("Local permit",)
