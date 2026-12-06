"""Operator declarations, idempotent planning and source claim controls."""

import json
from datetime import date
from functools import partial

import pytest
from typer.testing import CliRunner

from permits.cli import app
from permits.cli.source_operations import (
    add_source,
    get_source,
    plan_source,
    set_source_paused,
    verify_source,
)
from permits.cli.sources import sources_app
from permits.core.source_registry import RegistryEntry
from permits.db.queue import Queue

pytest_plugins = ("test_migrations",)


@pytest.fixture
def source_queue(db):
    db.execute(
        "INSERT INTO cells (issuer_id, permit_type) VALUES ('city', 'test_type')"
    )
    db.commit()
    db.autocommit = True
    return Queue(
        db,
        max_claim_seconds=600,
        backfill_as_of=date(2026, 11, 30),
        on_source_verified=partial(plan_source, mode="initial"),
    )


def declaration(**changes):
    fields = {
        "issuer_id": "city",
        "platform": "bulk_file",
        "url": "https://data.test/permits.csv",
        "config": {"url": "https://data.test/permits.csv"},
        "cells": [{"issuer_id": "city", "permit_type": "test_type"}],
    }
    return RegistryEntry.model_validate(fields | changes)


@pytest.fixture
def production_settings(database_url, monkeypatch):
    for key, value in {
        "PERMITS_ENV": "prod",
        "DATABASE_URL": database_url,
        "ICEBERG_CATALOG": "glue",
        "S3_BUCKET": "unused-planner-test",
        "CRAWLER_CONTACT_URL": "https://permits.example/contact",
        "USER_AGENT": "PermitsTest/1.0 (+https://permits.example/contact)",
        "BACKFILL_AS_OF": "2026-11-30",
    }.items():
        monkeypatch.setenv(key, value)


def test_operator_can_plan_vendor_in_staging_while_production_is_held(
    db, production_settings, monkeypatch
):
    db.execute(
        """UPDATE sources SET platform='accela', host='portal.test',
               config='{"modules":{"Building":"https://portal.test/Cap/CapHome.aspx"}}',
               date_from='2026-11-01', date_to='2026-11-11' WHERE source_id='portal'"""
    )
    db.commit()
    runner = CliRunner()
    result = runner.invoke(app, ["sources", "plan", "portal"])
    assert result.exit_code != 0 and "Unsupported platform accela" in result.output
    assert db.execute("SELECT count(*) FROM tasks").fetchone() == (0,)

    monkeypatch.setenv("PERMITS_ENV", "staging")
    result = runner.invoke(app, ["sources", "plan", "portal"])
    assert result.exit_code == 0, result.output
    assert db.execute("SELECT kind, params->>'module' FROM tasks").fetchall() == [
        ("window", "Building")
    ]


def test_plan_all_recovers_only_active_taskless_sources_once(db, production_settings):
    db.execute(
        """INSERT INTO sources (source_id, issuer_id, platform, config, status) VALUES
           ('bad','city','bulk_file','{}','active'),
           ('files','city','bulk_file','{"url":"https://data.test/permits.csv"}','active'),
           ('catalog','city','ckan','{"base_url":"https://data.test","dataset_id":"permits"}','active'),
           ('held','city','accela','{}','active'),
           ('paused','city','bulk_file','{}','paused'),
           ('finder-registry',NULL,'finder-registry','{}','active')"""
    )
    db.execute(
        "INSERT INTO tasks (source_id, kind, params_hash, params, host, status) "
        "VALUES ('portal','old','old','{}','data.test','done')"
    )
    db.commit()
    runner = CliRunner()
    first = runner.invoke(app, ["sources", "plan", "--all"])
    assert first.exit_code == 0, first.output
    report = json.loads(first.output)
    assert report["tasks_added"] == 2
    assert report["by_platform"] == {
        "bulk_file": {"sources_checked": 2, "tasks_added": 1, "needs_review": 1},
        "ckan": {"sources_checked": 1, "tasks_added": 1, "needs_review": 0},
    }
    tasks = db.execute(
        "SELECT source_id, kind FROM tasks ORDER BY source_id"
    ).fetchall()
    assert tasks == [("catalog", "package"), ("files", "file"), ("portal", "old")]
    assert (
        db.execute(
            "SELECT status FROM sources WHERE source_id IN ('held','finder-registry','portal')"
        ).fetchall()
        == [("active",)] * 3
    )

    second = runner.invoke(app, ["sources", "plan", "--all"])
    assert second.exit_code == 0, second.output
    assert json.loads(second.output) == {"by_platform": {}, "tasks_added": 0}
    assert db.execute("SELECT count(*) FROM tasks").fetchone() == (3,)


def test_add_is_idempotent_and_retains_probe_evidence(db, source_queue):
    entry = declaration()
    source_id = add_source(db, entry, source_queue)
    assert add_source(db, entry, source_queue) == source_id
    assert db.execute("SELECT count(*) FROM candidates").fetchone() == (1,)
    assert db.execute("SELECT count(*) FROM tasks").fetchone() == (1,)
    task = source_queue.claim("discovery", "verifier")
    assert task is not None
    assert task.params["config"] == entry.config
    assert task.params["cells"] == [["city", "test_type"]]
    assert task.params["finder"] == "operator-declaration"
    assert verify_source(db, source_id) == "running"
    assert db.execute("SELECT attempts FROM tasks").fetchone() == (1,)


def test_repeated_add_rejects_changed_evidence(db, source_queue):
    entry = declaration()
    add_source(db, entry, source_queue)
    with pytest.raises(ValueError, match="different config"):
        add_source(
            db, declaration(config=entry.config | {"format": "csv"}), source_queue
        )
    assert db.execute("SELECT count(*) FROM tasks").fetchone() == (1,)


def test_unknown_cell_rolls_back_declaration(db, source_queue):
    with pytest.raises(ValueError, match="Unknown or retired cells"):
        add_source(
            db,
            declaration(cells=[{"issuer_id": "city", "permit_type": "unknown"}]),
            source_queue,
        )
    assert db.execute("SELECT count(*) FROM candidates").fetchone() == (0,)
    assert db.execute("SELECT count(*) FROM tasks").fetchone() == (0,)


def test_verify_retries_saved_probe_without_replacing_evidence(db, source_queue):
    source_id = add_source(db, declaration(), source_queue)
    original = db.execute("SELECT params FROM tasks").fetchone()[0]
    db.execute("UPDATE tasks SET status='dead', attempts=8, outcome='broken'")
    assert verify_source(db, source_id) == "queued"
    assert db.execute(
        "SELECT status, attempts, outcome, params FROM tasks"
    ).fetchone() == ("ready", 0, None, original)


def test_plan_is_idempotent_and_preserves_finished_tasks(db, source_queue):
    db.execute(
        "UPDATE sources SET platform='bulk_file', config='{\"url\":\"https://data.test/permits.csv\"}', host='data.test' WHERE source_id='portal'"
    )
    assert plan_source(db, "portal", source_queue, date(2026, 11, 30)).added == 1
    db.execute("UPDATE tasks SET status='done', saved_count=3")
    assert plan_source(db, "portal", source_queue, date(2026, 11, 30)).added == 0
    assert db.execute("SELECT status, saved_count FROM tasks").fetchone() == ("done", 3)


def test_pause_stops_new_claims_and_resume_restores_them(db, source_queue):
    db.execute(
        "UPDATE sources SET platform='bulk_file', config='{\"url\":\"https://data.test/permits.csv\"}', host='data.test' WHERE source_id='portal'"
    )
    plan_source(db, "portal", source_queue, date(2026, 11, 30))
    set_source_paused(db, "portal", paused=True)
    assert source_queue.claim("http", "worker") is None
    set_source_paused(db, "portal", paused=False)
    assert source_queue.claim("http", "worker") is not None


def test_resume_does_not_clear_blocked_state(db, source_queue):
    db.execute("UPDATE sources SET status='blocked' WHERE source_id='portal'")
    with pytest.raises(ValueError, match="Cannot resume blocked"):
        set_source_paused(db, "portal", paused=False)
    assert get_source(db, "portal").status == "blocked"


def test_sources_cli_exposes_all_eight_commands():
    from typer.testing import CliRunner

    from permits.cli.sources import sources_app

    result = CliRunner().invoke(sources_app, ["--help"])
    assert result.exit_code == 0
    for command in (
        "add",
        "verify",
        "plan",
        "replan",
        "pause",
        "resume",
        "show",
        "replay",
    ):
        assert command in result.output


def test_cli_add_and_show_pending_declaration(db, source_queue, database_url):
    import json

    import typer
    from typer.testing import CliRunner

    from permits.cli.sources import sources_app
    from permits.core.config import Settings

    app = typer.Typer()
    app.add_typer(sources_app, name="sources")

    @app.callback()
    def configure(ctx: typer.Context):
        ctx.obj = Settings(database_url=database_url)

    runner = CliRunner()
    result = runner.invoke(
        app,
        [
            "sources",
            "add",
            "--issuer",
            "city",
            "--platform",
            "bulk_file",
            "--config",
            json.dumps(
                {
                    "url": "https://data.test/permits.csv",
                    "bulk_review": {
                        "publisher": "Draft publisher",
                        "evidence_url": "https://data.test/about",
                        "date_from": "2000-01-01",
                        "date_to": "2020-01-31",
                    },
                }
            ),
            "--cells",
            "test_type",
            "--publisher",
            "Test City",
            "--record-scope",
            "Building permits, permit_id and issued_date",
        ],
    )
    assert result.exit_code == 0, result.output
    source_id = result.output.split(":", 1)[0]
    result = runner.invoke(app, ["sources", "show", source_id])
    assert result.exit_code == 0, result.output
    shown = json.loads(result.output)
    assert shown["verification"]["status"] == "new"
    assert shown["verification"]["finder"] == "operator-declaration"
    params = db.execute("SELECT params FROM tasks").fetchone()[0]
    assert params["config"]["bulk_review"] == {
        "publisher": "Test City",
        "evidence_url": "https://data.test/about",
        "scope": "Building permits, permit_id and issued_date",
        "date_from": "2000-01-01",
        "date_to": "2020-01-31",
    }
    first_probe = shown["verification_task"]["task_id"]
    db.execute("UPDATE tasks SET status='done'")
    db.execute("UPDATE candidates SET status='needs_review'")
    corrected = declaration(config=params["config"] | {"format": "csv"})
    assert add_source(db, corrected, source_queue) == source_id
    result = runner.invoke(app, ["sources", "show", source_id])
    assert result.exit_code == 0, result.output
    shown = json.loads(result.output)
    assert shown["verification_task"]["task_id"] > first_probe
    assert shown["verification_task"]["params"]["config"] == corrected.config
    assert len(shown["verification_tasks"]) == 2


def test_cli_rejects_nonobject_config_before_connecting():
    from typer.testing import CliRunner

    from permits.cli.sources import sources_app

    result = CliRunner().invoke(
        sources_app,
        [
            "add",
            "--issuer",
            "city",
            "--platform",
            "bulk_file",
            "--config",
            "[]",
            "--cells",
            "building",
        ],
    )
    assert result.exit_code != 0
    assert "JSON object" in result.output


@pytest.mark.parametrize(
    ("platform", "config", "reason"),
    [
        ("pdf_listing", {"link_selector": "a["}, "Invalid CSS selector"),
        ("pdf_listing", {"url": "https://other.test/"}, "match the declared"),
        ("html_table", {"next_selector": 3}, "next_selector"),
        ("html_table", {"table_seletor": "#permits"}, "table_seletor"),
        ("directory_index", {"filename_pattern": "["}, "filename_pattern"),
        ("directory_index", {"max_depth": -1}, "max_depth"),
    ],
)
def test_cli_rejects_invalid_listing_config_before_connecting(platform, config, reason):
    result = CliRunner().invoke(
        sources_app,
        [
            "add",
            "--platform",
            platform,
            "--issuer",
            "city",
            "--cells",
            "test_type",
            "--url",
            "https://archive.test/permits/",
            "--config",
            json.dumps(config),
        ],
    )
    assert result.exit_code == 2, result.output
    assert reason in result.output


@pytest.mark.parametrize(
    ("platform", "config", "body", "task_kinds"),
    [
        (
            "pdf_listing",
            {"link_selector": ".weekly", "next_selector": "a.next"},
            '<html><title>Test City</title><a class="weekly" href="issue.pdf">Week 1</a></html>',
            ["file", "page", "page"],
        ),
        (
            "html_table",
            {"table_selector": "#weekly", "required_headers": ["ID"]},
            (
                '<html><title>Test City</title><table id="weekly"><tr><th>ID</th></tr>'
                "<tr><td>P-1</td></tr></table></html>"
            ),
            ["page"],
        ),
        (
            "directory_index",
            {"filename_pattern": r"\.pdf$", "max_depth": 0},
            (
                "<html><title>Test City</title><h1>Index of /permits/</h1>"
                '<pre><a href="issue.pdf">issue.pdf</a></pre></html>'
            ),
            ["directory", "file"],
        ),
    ],
)
def test_cli_listing_declaration_verifies_plans_and_runs(
    db, source_queue, database_url, platform, config, body, task_kinds
):
    from test_discovery_verification import FixtureFetcher, fetched

    from permits.checks.tier1 import run_tier1
    from permits.connectors.registry import build_registry
    from permits.core.config import Settings
    from permits.discovery.verify import VerifyConnector

    url = "https://archive.test/permits/"
    result = CliRunner().invoke(
        sources_app,
        [
            "add",
            "--issuer",
            "city",
            "--platform",
            platform,
            "--cells",
            "test_type",
            "--url",
            url,
            "--config",
            json.dumps(config),
        ],
        obj=Settings(database_url=database_url),
    )
    assert result.exit_code == 0, result.output
    source_id = result.output.split(":", 1)[0]
    probe = source_queue.claim("discovery", "verifier")
    assert probe is not None and probe.params["config"] == {"url": url, **config}
    first_page = body
    if platform == "pdf_listing":
        first_page = body.replace(
            "</html>", '<a class="next" href="?page=2">Older</a></html>'
        )
    fetch = FixtureFetcher(
        {
            url: fetched(url, first_page.encode(), "text/html"),
            url + "?page=2": fetched(url + "?page=2", body.encode(), "text/html"),
            url + "issue.pdf": fetched(
                url + "issue.pdf", b"%PDF-1.4\n%%EOF", "application/pdf"
            ),
        }
    )
    decision = VerifyConnector().run(probe, fetch)
    assert decision.verification.status == "verified", decision.verification.reason
    assert source_queue.finish(probe, decision)
    connector = build_registry()[platform]
    finished = []
    for _ in task_kinds:
        claimed = source_queue.claim("http", "worker")
        assert claimed is not None and claimed.source_id == source_id
        assert {k: claimed.source.config[k] for k in config} == config
        assert source_queue.finish(claimed, connector.run(claimed, fetch))
        finished.append(claimed.kind)
    assert sorted(finished) == task_kinds
    assert source_queue.claim("http", "worker") is None
    checks = {item.name: item.passed for item in run_tier1(db, source_id)}
    assert checks["task_states"] and checks["slice_counts"]
    assert not checks[
        "window_coverage"
    ]  # These pages do not establish an earliest date.


def test_verify_preserves_ready_probe_attempts_and_backoff(db, source_queue):
    source_id = add_source(db, declaration(), source_queue)
    db.execute("UPDATE tasks SET attempts=3, next_attempt_at=now()+interval '1 hour'")
    before = db.execute("SELECT attempts, next_attempt_at FROM tasks").fetchone()
    assert verify_source(db, source_id) == "queued"
    assert (
        db.execute("SELECT attempts, next_attempt_at FROM tasks").fetchone() == before
    )


def test_show_includes_persisted_check_evidence(db, source_queue, database_url):
    import json

    import typer
    from typer.testing import CliRunner

    from permits.cli.sources import sources_app
    from permits.core.config import Settings

    db.execute(
        "INSERT INTO completeness_checks (source_id, check_name, passed, details) VALUES ('portal', 'task_states', false, '{\"dead\":1}')"
    )
    app = typer.Typer()
    app.add_typer(sources_app, name="sources")

    @app.callback()
    def configure(ctx: typer.Context):
        ctx.obj = Settings(database_url=database_url)

    result = CliRunner().invoke(app, ["sources", "show", "portal"])
    assert result.exit_code == 0, result.output
    shown = json.loads(result.output)
    assert shown["checks"][0]["check_name"] == "task_states"
    assert shown["checks"][0]["details"] == {"dead": 1}


@pytest.mark.parametrize("candidate_status", ["rejected", "needs_review"])
def test_terminal_declaration_can_be_amended_and_latest_probe_retried(
    db, source_queue, candidate_status
):
    entry = declaration()
    source_id = add_source(db, entry, source_queue)
    old_id, old_params = db.execute("SELECT task_id, params FROM tasks").fetchone()
    db.execute("UPDATE tasks SET status='done', outcome='done', finished_at=now()")
    db.execute(
        "UPDATE candidates SET status=%s, reject_reason='Missing reviewed evidence'",
        (candidate_status,),
    )
    corrected = declaration(
        config=entry.config
        | {
            "bulk_review": {
                "publisher": "Test City",
                "evidence_url": "https://data.test/about",
                "scope": "Building permits",
            }
        }
    )

    assert add_source(db, corrected, source_queue) == source_id
    assert add_source(db, corrected, source_queue) == source_id
    old, latest = db.execute(
        "SELECT task_id, status, params FROM tasks ORDER BY task_id"
    ).fetchall()
    assert old == (old_id, "done", old_params)
    assert latest[1] == "ready"
    assert latest[2]["config"] == corrected.config
    assert latest[2]["declaration_revision"] == old_id
    assert latest[2]["evidence_urls"] == [corrected.url, "https://data.test/about"]
    assert db.execute("SELECT status, reject_reason FROM candidates").fetchone() == (
        "new",
        None,
    )
    db.execute(
        "UPDATE tasks SET status='dead', attempts=8, outcome='broken' WHERE task_id=%s",
        (latest[0],),
    )
    db.execute("UPDATE candidates SET status='needs_review'")
    assert verify_source(db, source_id) == "queued"
    assert db.execute(
        "SELECT task_id, status, attempts FROM tasks ORDER BY task_id"
    ).fetchall() == [(old_id, "done", 0), (latest[0], "ready", 0)]
    assert add_source(db, corrected, source_queue) == source_id
    assert db.execute("SELECT count(*) FROM tasks").fetchone() == (2,)


def test_amendment_rejects_candidate_with_materialized_source(db, source_queue):
    entry = declaration()
    source_id = add_source(db, entry, source_queue)
    db.execute("UPDATE tasks SET status='done'")
    db.execute("UPDATE candidates SET status='needs_review'")
    db.execute(
        "INSERT INTO sources (source_id, platform, config) VALUES (%s, 'bulk_file', '{}')",
        (source_id,),
    )
    with pytest.raises(ValueError, match="only terminal unverified"):
        add_source(
            db, declaration(config=entry.config | {"format": "csv"}), source_queue
        )
    assert db.execute("SELECT count(*) FROM tasks").fetchone() == (1,)


@pytest.mark.parametrize("task_status", ["ready", "running"])
def test_amendment_rejects_active_probe_even_with_terminal_candidate(
    db, source_queue, task_status
):
    entry = declaration()
    add_source(db, entry, source_queue)
    db.execute("UPDATE tasks SET status=%s", (task_status,))
    db.execute("UPDATE candidates SET status='needs_review'")
    with pytest.raises(ValueError, match="only terminal unverified"):
        add_source(
            db, declaration(config=entry.config | {"format": "csv"}), source_queue
        )
    assert db.execute("SELECT count(*) FROM tasks").fetchone() == (1,)


def test_amendment_back_to_previous_config_gets_new_probe(db, source_queue):
    original = declaration()
    source_id = add_source(db, original, source_queue)
    db.execute("UPDATE tasks SET status='done'")
    db.execute("UPDATE candidates SET status='needs_review'")
    corrected = declaration(config=original.config | {"format": "csv"})
    add_source(db, corrected, source_queue)
    db.execute("UPDATE tasks SET status='done'")
    db.execute("UPDATE candidates SET status='rejected'")
    assert add_source(db, original, source_queue) == source_id
    assert db.execute("SELECT count(*) FROM tasks").fetchone() == (3,)
    assert (
        db.execute(
            "SELECT params->'config' FROM tasks ORDER BY task_id DESC LIMIT 1"
        ).fetchone()[0]
        == original.config
    )
