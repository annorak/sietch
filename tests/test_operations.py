"""Recovery and incident holds exercise real Postgres transaction contracts."""

import json

import pytest
from click import unstyle
from typer.testing import CliRunner

from permits.cli import app
from permits.cli.recovery import recover_tasks
from permits.db.hosts import HostBusyError, Hosts
from permits.db.queue import Queue

pytest_plugins = ("test_migrations",)


def test_review_list_shows_current_plan_and_candidate_errors(
    db, database_url, monkeypatch
):
    monkeypatch.setenv("DATABASE_URL", database_url)
    monkeypatch.setenv("PERMITS_ENV", "local")
    monkeypatch.setenv("BACKFILL_AS_OF", "2026-11-30")
    candidate_id = db.execute(
        "INSERT INTO candidates (issuer_id, url, finder, status, reject_reason) VALUES "
        "('city', 'https://example.test', 'registry', 'needs_review', 'Ambiguous publisher') "
        "RETURNING candidate_id"
    ).fetchone()[0]
    db.execute(
        """UPDATE sources SET platform='accela', host='example.test',
           config='{"modules":{"Building":"https://example.test/Cap/CapHome.aspx"}}'"""
    )
    db.commit()
    runner = CliRunner()
    planned = runner.invoke(app, ["sources", "plan", "portal"])
    listed = runner.invoke(app, ["review", "list"])
    assert listed.exit_code == 0, listed.output
    assert planned.exit_code == 0, planned.output
    queue = json.loads(listed.output)
    assert {(row["subject_id"], row["kind"], row["reason"]) for row in queue} == {
        (str(candidate_id), "candidate", "Ambiguous publisher"),
        (
            "portal",
            "source",
            "Planning failed: Accela requires an evidenced earliest date for Building",
        ),
    }

    db.execute(
        """UPDATE sources SET config='{"modules":{"Electrical":"https://example.test/search"}}'"""
    )
    db.commit()
    retry = runner.invoke(app, ["sources", "resume", "portal"])
    assert retry.exit_code == 0, retry.output
    assert db.execute("SELECT status FROM sources").fetchone() == ("paused",)
    listed = runner.invoke(app, ["review", "list"])
    assert listed.exit_code == 0, listed.output
    assert {row["subject_id"]: row["reason"] for row in json.loads(listed.output)} == {
        str(candidate_id): "Ambiguous publisher",
        "portal": "Planning failed: Accela requires an evidenced earliest date for Electrical",
    }

    paused = runner.invoke(app, ["sources", "pause", "portal"])
    assert paused.exit_code == 0, paused.output
    db.execute("UPDATE sources SET date_from='2026-11-01'")
    db.commit()
    runner.invoke(app, ["sources", "replan", "portal"], catch_exceptions=False)
    assert db.execute("SELECT status FROM sources").fetchone() == ("paused",)
    resumed = runner.invoke(app, ["sources", "resume", "portal"])
    assert resumed.exit_code == 0, resumed.output
    assert db.execute("SELECT status FROM sources").fetchone() == ("active",)
    assert db.execute("SELECT kind FROM tasks").fetchall() == [("window",)]
    paused = runner.invoke(app, ["sources", "pause", "portal"])
    assert paused.exit_code == 0, paused.output
    listed = runner.invoke(app, ["review", "list"])
    assert listed.exit_code == 0, listed.output
    assert [row["kind"] for row in json.loads(listed.output)] == ["candidate"]


@pytest.fixture
def operations(db):
    db.execute("INSERT INTO hosts(host) VALUES ('example.test')")
    db.execute("UPDATE sources SET host='example.test', status='done'")
    db.execute(
        "INSERT INTO cells(issuer_id,permit_type,status,covered_from,covered_to,evidence) "
        "VALUES ('city','test_type','covered','2020-01-01','2020-01-31', "
        '\'{"tier1":{"source_ids":["portal"]}}\')'
    )
    db.execute("INSERT INTO source_cells VALUES ('portal','city','test_type')")
    db.execute(
        "INSERT INTO tasks(source_id,kind,params,params_hash,host,status,outcome,attempts,saved_count,month_counts) "
        'VALUES (\'portal\',\'window\',\'{"from":"2020-01-01","to":"2020-01-31"}\', '
        "'window','example.test','done','done',8,10,'{\"2020-01\":10}')"
    )
    task_id = db.execute("SELECT task_id FROM tasks").fetchone()[0]
    db.commit()
    db.autocommit = True
    return task_id


def test_reopen_invalidates_coverage_and_repeated_call_is_noop(db, operations):
    assert recover_tasks(db, source_id="portal", reopen=True) == [operations]
    state = db.execute(
        "SELECT status, attempts, saved_count, month_counts FROM tasks"
    ).fetchone()
    assert state == ("ready", 0, None, None)
    assert db.execute("SELECT status FROM sources").fetchone() == ("active",)
    assert db.execute(
        "SELECT status, covered_from, covered_to FROM cells"
    ).fetchone() == ("partial", None, None)
    assert recover_tasks(db, source_id="portal", reopen=True) == []
    assert (
        db.execute(
            "SELECT status, attempts, saved_count, month_counts FROM tasks"
        ).fetchone()
        == state
    )


def test_retry_preserves_running_claim_and_source_pause(db, operations):
    db.execute("UPDATE sources SET status='paused'")
    db.execute("UPDATE tasks SET status='dead',outcome='broken'")
    assert recover_tasks(db, source_id="portal", outcome="broken") == [operations]
    assert db.execute("SELECT status FROM sources").fetchone() == ("paused",)
    db.execute("UPDATE sources SET status='active'")
    claimed = Queue(db, max_claim_seconds=3600).claim("http", "worker")
    assert claimed is not None
    assert recover_tasks(db, task_id=operations) == []
    assert db.execute("SELECT status,worker_id,attempts FROM tasks").fetchone() == (
        "running",
        "worker",
        1,
    )
    with pytest.raises(ValueError, match="wait for running tasks"):
        recover_tasks(db, source_id="portal", reopen=True)


def test_indefinite_hold_survives_success_and_timed_pause(db, operations):
    hosts = Hosts(db)
    hosts.pause("example.test", hours=None, reason="Agency complaint")
    hosts.pause("example.test", hours=24, reason=None)
    hosts.record_response("example.test", succeeded=True)
    db.execute("UPDATE sources SET status='active'")
    db.execute("UPDATE tasks SET status='ready',attempts=0")
    assert Queue(db, max_claim_seconds=3600).claim("http", "worker") is None
    with pytest.raises(HostBusyError):
        hosts.reserve("example.test")
    with pytest.raises(HostBusyError), hosts.send_slot("example.test"):
        pytest.fail("A held host reached the network")
    assert db.execute(
        "SELECT manual_hold, paused_since IS NOT NULL, notes FROM hosts"
    ).fetchone() == (True, True, "Agency complaint")
    hosts.resume("example.test", reason="Written agency agreement")
    assert Queue(db, max_claim_seconds=3600).claim("http", "worker") is not None


def test_pause_does_not_shorten_budget_and_rate_must_be_positive(db, operations):
    hosts = Hosts(db)
    hosts.pause("example.test", hours=48, reason=None)
    deadline = db.execute("SELECT paused_until,paused_since FROM hosts").fetchone()
    hosts.pause("example.test", hours=1, reason=None)
    assert (
        db.execute("SELECT paused_until,paused_since FROM hosts").fetchone() == deadline
    )
    db.execute("UPDATE hosts SET next_slot_at=now()+interval '5 minutes'")
    slot = db.execute("SELECT next_slot_at FROM hosts").fetchone()
    hosts.set_rate("example.test", min_interval_ms=5000)
    hosts.resume("example.test", reason=None)
    assert db.execute("SELECT next_slot_at FROM hosts").fetchone() == slot
    with pytest.raises(ValueError, match="positive"):
        hosts.set_rate("example.test", min_interval_ms=0)


def test_resume_after_an_inflight_send_preserves_only_the_send_cooldown(db, operations):
    hosts = Hosts(db)
    db.execute("UPDATE hosts SET min_interval_ms=1")
    with hosts.send_slot("example.test"):
        hosts.pause("example.test", hours=24, reason="incident")
    hosts.resume("example.test", reason="cleared")
    assert db.execute(
        "SELECT next_slot_at < now() + interval '5 seconds' FROM hosts"
    ).fetchone() == (True,)


def test_retry_selects_only_requested_dead_work(db, operations):
    db.execute("UPDATE tasks SET status='dead',outcome='broken'")
    other = db.execute(
        "INSERT INTO tasks(source_id,kind,params,params_hash,host,status,outcome,attempts) "
        "VALUES ('portal','other','{}','other','example.test','dead','retry',8) RETURNING task_id"
    ).fetchone()[0]
    assert recover_tasks(db, source_id="portal", outcome="broken") == [operations]
    assert db.execute(
        "SELECT status,attempts,outcome FROM tasks WHERE task_id=%s", (other,)
    ).fetchone() == ("dead", 8, "retry")
    assert recover_tasks(db, source_id="portal", outcome="broken") == []
    assert recover_tasks(db, task_id=other) == [other]


def test_runbook_commands_use_the_same_task_and_host_state(
    db, operations, database_url, monkeypatch
):
    monkeypatch.setenv("DATABASE_URL", database_url)
    monkeypatch.setenv("PERMITS_ENV", "local")
    runner = CliRunner()

    def permits(*args):
        result = runner.invoke(app, args)
        assert result.exit_code == 0, result.exception or result.output
        return result.output

    task = str(operations)
    db.execute("UPDATE tasks SET status='dead',outcome='broken'")
    assert json.loads(permits("tasks", "show", task))["outcome"] == "broken"
    failed = json.loads(
        permits(
            "tasks",
            "list",
            "--source",
            "portal",
            "--status",
            "dead",
            "--outcome",
            "broken",
        )
    )
    assert [row["task_id"] for row in failed] == [operations]
    assert json.loads(permits("fetches", "--task", task)) == []
    assert (
        json.loads(
            permits("tasks", "retry", "--source", "portal", "--outcome", "broken")
        )["recovered"]
        == 1
    )
    assert json.loads(permits("tasks", "retry", task))["recovered"] == 0
    db.execute("UPDATE tasks SET status='done'")
    assert (
        json.loads(
            permits(
                "tasks",
                "reopen",
                "--source",
                "portal",
                "--from",
                "2020-01-15",
                "--to",
                "2020-01-16",
            )
        )["recovered"]
        == 1
    )
    permits("hosts", "pause", "example.test", "--reason", "fixture")
    permits("hosts", "set-rate", "example.test", "--min-interval-ms", "5000")
    (host,) = json.loads(permits("hosts", "list"))
    assert host["manual_hold"] and host["min_interval_ms"] == 5000
    permits("hosts", "resume", "example.test", "--reason", "fixture resolved")
    assert not json.loads(permits("hosts", "list"))[0]["manual_hold"]


@pytest.mark.parametrize("status", ["blocked", "gone"])
def test_recovery_cannot_release_access_or_gone_sources(db, operations, status):
    db.execute("UPDATE sources SET status=%s", (status,))
    db.execute("UPDATE tasks SET status='dead',outcome='broken'")
    with pytest.raises(ValueError, match="access review or rediscovery"):
        recover_tasks(db, task_id=operations)
    assert db.execute("SELECT status FROM tasks").fetchone() == ("dead",)


@pytest.mark.parametrize("status", ["blocked", "gone"])
def test_resume_requires_and_records_reason(
    db, operations, database_url, monkeypatch, status
):
    monkeypatch.setenv("DATABASE_URL", database_url)
    db.execute("UPDATE sources SET status=%s", (status,))
    db.execute("UPDATE tasks SET status='dead',outcome=%s", (status,))
    runner = CliRunner()
    command = ["sources", "resume", "portal"]
    for args in (command, [*command, "--reason", "   "]):
        denied = runner.invoke(app, args)
        assert denied.exit_code != 0
        assert "--reason" in unstyle(denied.output)
        assert db.execute("SELECT status FROM sources").fetchone() == (status,)
    reason = "Issuer restored public access"
    resumed = runner.invoke(app, [*command, "--reason", reason])
    assert resumed.exit_code == 0, resumed.output
    assert db.execute(
        "SELECT status,reason FROM ops_source_events WHERE source_id='portal' "
        "ORDER BY event_id DESC LIMIT 1"
    ).fetchone() == ("active", reason)
    assert db.execute("SELECT status FROM tasks").fetchone() == ("dead",)
