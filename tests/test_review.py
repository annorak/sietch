"""Review files retain evidence and apply native effects atomically."""

import csv
import json
from datetime import date
from uuid import uuid4

import pytest
from typer.testing import CliRunner

from permits.cli import app
from permits.cli.review import FIELDS, read_decisions
from permits.cli.review_decisions import apply_review_rows
from permits.core.config import Settings
from permits.db.reviews import ACTIONS, pending_reviews, submit_lead

pytest_plugins = ("test_migrations",)


@pytest.fixture
def settings():
    return Settings(
        permits_env="local", backfill_as_of=date(2026, 11, 30), _env_file=None
    )


def write_csv(path, rows):
    with path.open("w", newline="") as stream:
        writer = csv.DictWriter(stream, FIELDS)
        writer.writeheader()
        writer.writerows(rows)


def csv_row(**changes):
    return (
        dict.fromkeys(FIELDS, "")
        | {
            "kind": "candidate",
            "subject_id": "1",
            "revision": "a" * 64,
            "cells": "[]",
            "evidence": "{}",
            "allowed_actions": json.dumps(ACTIONS["candidate"]),
            "action": "reject",
            "reviewer": "Test Reviewer",
            "rationale": "Wrong publisher",
            "evidence_urls": '["https://city.test/permits"]',
            "time_spent_seconds": "900",
            "correction": "{}",
        }
        | changes
    )


def test_csv_validation_reports_physical_start_line(tmp_path):
    path = tmp_path / "review.csv"
    write_csv(
        path,
        [
            csv_row(
                action="",
                reviewer="",
                rationale="",
                evidence_urls="[]",
                time_spent_seconds="0",
                reason="Two\nlines",
            ),
            csv_row(subject_id="2", evidence_urls="[]"),
        ],
    )
    with pytest.raises(ValueError, match="line 4: evidence_urls"):
        read_decisions(path)


@pytest.mark.parametrize(
    "changes",
    [
        {"kind": "other"},
        {"correction": "[]"},
        {"time_spent_seconds": "-1"},
        {"reviewer": " "},
        {"evidence_urls": '["https://user:secret@city.test"]'},
    ],
)
def test_csv_rejects_invalid_input_before_database(tmp_path, changes):
    path = tmp_path / "review.csv"
    write_csv(path, [csv_row(**changes)])
    with pytest.raises(ValueError, match="line 2:"):
        read_decisions(path)


@pytest.mark.parametrize(
    "changes",
    [
        {"kind": "other"},
        {"subject_id": "invalid"},
        {"revision": "bad"},
        {"reviewer": "Started"},
        {"rationale": "Started"},
        {"correction": '{"config":{}}'},
        {"evidence_urls": '["https://city.test"]'},
        {"time_spent_seconds": "1"},
    ],
)
def test_blank_action_does_not_hide_bad_or_partial_rows(tmp_path, changes):
    path = tmp_path / "reviews.csv"
    write_csv(
        path,
        [
            csv_row(
                action="",
                reviewer="",
                rationale="",
                evidence_urls="[]",
                time_spent_seconds="0",
            )
            | changes
        ],
    )
    with pytest.raises(ValueError, match="line 2:"):
        read_decisions(path)


def test_unedited_export_row_is_a_valid_noop(tmp_path):
    path = tmp_path / "reviews.csv"
    write_csv(
        path,
        [
            csv_row(
                action="",
                reviewer="",
                rationale="",
                evidence_urls="[]",
                time_spent_seconds="0",
            )
        ],
    )
    assert read_decisions(path) == []


def test_csv_rejects_unknown_headers(tmp_path):
    path = tmp_path / "reviews.csv"
    path.write_text(",".join((*FIELDS, "misspelled_action")) + "\n")
    with pytest.raises(ValueError, match="line 1"):
        read_decisions(path)


@pytest.fixture
def review_items(db):
    db.execute("INSERT INTO cells(issuer_id,permit_type) VALUES('city','test_type')")
    candidate_id = db.execute(
        "INSERT INTO candidates(issuer_id,url,finder,status,reject_reason,review_evidence) VALUES('city','https://city.test/records','fixture','needs_review','Unclear scope',%s) RETURNING candidate_id",
        (json.dumps({"cells": [["city", "test_type"]], "config": {}}),),
    ).fetchone()[0]
    db.execute("UPDATE sources SET status='paused',host='city.test'")
    db.execute(
        "UPDATE ops_source_events SET reason='Planning failed: missing date' WHERE source_id='portal'"
    )
    db.execute("INSERT INTO source_cells VALUES('portal','city','test_type')")
    task_id = db.execute(
        "INSERT INTO tasks(source_id,kind,params,params_hash,host,status,scope,last_error,outcome) VALUES('portal','file','{\"url\":\"https://city.test/missing.pdf\"}','missing','city.test','dead','item','HTTP 404','gone') RETURNING task_id"
    ).fetchone()[0]
    episode = uuid4()
    db.execute(
        "INSERT INTO discovery_episode_cells(episode_id,issuer_id,permit_type,stage,disposition,backfill_as_of) VALUES(%s,'city','test_type',6,'review','2026-11-30')",
        (episode,),
    )
    db.commit()
    return candidate_id, task_id, episode


def decision(item, action, **changes):
    return {
        "line": 2,
        "kind": item["kind"],
        "subject_id": item["subject_id"],
        "revision": item["revision"],
        "action": action,
        "reviewer": "Test Reviewer",
        "rationale": "Independent checks recorded",
        "evidence_urls": ["https://city.test/permits"],
        "time_spent_seconds": 900,
        "correction": {},
    } | changes


def by_kind(db):
    return {item["kind"]: item for item in pending_reviews(db)}


def test_projection_includes_all_kinds_and_actionable_context(db, review_items):
    items = by_kind(db)
    assert set(items) == {"candidate", "source", "dead_item", "exhausted_cell"}
    assert items["candidate"]["cells"] == [["city", "test_type"]]
    assert items["dead_item"]["evidence"]["task"]["params"]["url"].endswith(
        "missing.pdf"
    )
    assert "attempt_history" in items["exhausted_cell"]["evidence"]
    assert all(item["revision"] and item["allowed_actions"] for item in items.values())


def test_candidate_rejection_replay_conflict_and_defer(db, review_items, settings):
    submitted = decision(by_kind(db)["candidate"], "defer")
    first = apply_review_rows(db, [submitted], settings)
    assert apply_review_rows(db, [submitted], settings) == [
        {"decision_id": first[0]["decision_id"], "replayed": True}
    ]
    with pytest.raises(ValueError, match="line 2: Conflicting"):
        apply_review_rows(db, [submitted | {"action": "reject"}], settings)
    refreshed = by_kind(db)["candidate"]
    assert refreshed["revision"] != submitted["revision"]
    apply_review_rows(db, [decision(refreshed, "reject")], settings)
    assert db.execute("SELECT status,reject_reason FROM candidates").fetchone() == (
        "rejected",
        "Independent checks recorded",
    )


def test_stale_owner_rolls_back_every_decision(db, review_items, settings):
    items = by_kind(db)
    db.execute(
        "UPDATE tasks SET last_error='New failure' WHERE task_id=%s", (review_items[1],)
    )
    with pytest.raises(ValueError, match="line 9: Stale"):
        apply_review_rows(
            db,
            [
                decision(items["candidate"], "reject"),
                decision(items["dead_item"], "accept_failure", line=9),
            ],
            settings,
        )
    assert db.execute("SELECT status FROM candidates").fetchone() == ("needs_review",)
    assert db.execute("SELECT count(*) FROM review_decisions").fetchone() == (0,)


def test_accepted_gap_retains_failure_and_retry_clears_acceptance(
    db, review_items, settings
):
    apply_review_rows(
        db, [decision(by_kind(db)["dead_item"], "accept_failure")], settings
    )
    assert db.execute(
        "SELECT status,last_error,review_accepted FROM tasks"
    ).fetchone() == ("dead", "HTTP 404", True)
    assert "dead_item" not in by_kind(db)
    from permits.cli.recovery import recover_tasks

    recover_tasks(db, task_id=review_items[1])
    assert db.execute("SELECT status,review_accepted FROM tasks").fetchone() == (
        "ready",
        False,
    )


def test_candidate_confirmation_queues_probe_without_granting_source(
    db, review_items, settings
):
    apply_review_rows(
        db,
        [
            decision(
                by_kind(db)["candidate"],
                "verify",
                correction={
                    "platform": "socrata",
                    "config": {"dataset_id": "abcd-1234"},
                },
            )
        ],
        settings,
    )
    params = db.execute(
        "SELECT params FROM tasks WHERE source_id='discovery-verify'"
    ).fetchone()[0]
    assert params["candidate_id"] == review_items[0]
    assert params["config"] == {"dataset_id": "abcd-1234"}
    assert params["cells"] == [["city", "test_type"]]
    assert db.execute(
        "SELECT count(*) FROM sources WHERE source_id LIKE 'discovery-%%' AND source_id<>'discovery-verify'"
    ).fetchone() == (0,)


def test_source_gap_acceptance_keeps_public_alternative_paused(
    db, review_items, settings
):
    apply_review_rows(db, [decision(by_kind(db)["source"], "accept_failure")], settings)
    assert db.execute(
        "SELECT status FROM sources WHERE source_id='portal'"
    ).fetchone() == ("paused",)
    assert "source" not in by_kind(db)


def test_exhaustion_requires_independent_time_and_rechecks_alternatives(
    db, review_items, settings
):
    item = by_kind(db)["exhausted_cell"]
    with pytest.raises(ValueError, match="900 seconds"):
        apply_review_rows(
            db, [decision(item, "no_online_source", time_spent_seconds=899)], settings
        )
    with pytest.raises(ValueError):
        apply_review_rows(db, [decision(item, "no_online_source")], settings)
    assert db.execute("SELECT count(*) FROM records_requests").fetchone() == (0,)


def test_exhaustion_commits_one_draft_and_replays(db, review_items, settings):
    db.execute("DELETE FROM source_cells")
    db.execute("UPDATE candidates SET status='rejected'")
    item = by_kind(db)["exhausted_cell"]
    submitted = decision(item, "no_online_source")
    receipt = apply_review_rows(db, [submitted], settings)
    assert db.execute("SELECT status FROM cells").fetchone() == ("no_online_source",)
    assert db.execute(
        "SELECT count(*),min(date_to) FROM records_requests"
    ).fetchone() == (1, settings.backfill_as_of)
    assert (
        apply_review_rows(db, [submitted], settings)[0]["decision_id"]
        == receipt[0]["decision_id"]
    )
    assert db.execute("SELECT count(*) FROM records_requests").fetchone() == (1,)


def test_absence_write_failure_rolls_back_draft_and_receipt(db, review_items, settings):
    db.execute("DELETE FROM source_cells")
    db.execute("UPDATE candidates SET status='rejected'")
    prior = db.execute("SELECT status FROM cells").fetchone()
    submitted = decision(by_kind(db)["exhausted_cell"], "no_online_source")
    db.execute(
        "ALTER TABLE cells ADD CONSTRAINT fixture_refuse_absence CHECK(status<>'no_online_source')"
    )
    with pytest.raises(ValueError, match="line 2"):
        apply_review_rows(db, [submitted], settings)
    assert db.execute("SELECT status FROM cells").fetchone() == prior
    assert db.execute("SELECT count(*) FROM records_requests").fetchone() == (0,)
    assert db.execute("SELECT count(*) FROM records_request_events").fetchone() == (0,)
    assert db.execute("SELECT count(*) FROM review_decisions").fetchone() == (0,)


def test_new_lead_is_associated_and_verified_for_the_reviewed_cell(
    db, review_items, settings
):
    submitted = decision(
        by_kind(db)["exhausted_cell"],
        "submit_lead",
        correction={
            "issuer_id": "city",
            "url": "https://city.test/new",
            "platform": None,
            "config": {},
            "cells": [{"issuer_id": "city", "permit_type": "test_type"}],
        },
    )
    receipt = apply_review_rows(db, [submitted], settings)
    assert apply_review_rows(db, [submitted], settings) == [
        {"decision_id": receipt[0]["decision_id"], "replayed": True}
    ]
    assert db.execute("SELECT disposition FROM discovery_episode_cells").fetchone() == (
        "running",
    )
    assert db.execute("SELECT count(*) FROM discovery_observations").fetchone() == (1,)
    params = db.execute(
        "SELECT params FROM tasks WHERE source_id='discovery-verify'"
    ).fetchone()[0]
    assert params["url"] == "https://city.test/new"
    assert params["cells"] == [["city", "test_type"]]


def test_existing_verified_candidate_gets_scoped_probe_for_new_cell(
    db, review_items, settings
):
    db.execute("UPDATE candidates SET status='verified'")
    candidate_id = submit_lead(
        db,
        settings,
        {
            "issuer_id": "city",
            "url": "https://city.test/records",
            "platform": None,
            "config": {},
            "cells": [{"issuer_id": "city", "permit_type": "test_type"}],
        },
        reviewer="Test Reviewer",
        rationale="New scope",
        evidence_urls=["https://city.test/official"],
    )
    assert candidate_id == review_items[0]
    assert db.execute(
        "SELECT count(*) FROM tasks WHERE source_id='discovery-verify'"
    ).fetchone() == (1,)


def test_source_replan_corrects_config_and_resumes(db, review_items, settings):
    submitted = decision(
        by_kind(db)["source"],
        "replan",
        correction={
            "config": {"dataset_id": "abcd-1234", "base_url": "https://city.test"}
        },
    )
    apply_review_rows(db, [submitted], settings)
    assert db.execute(
        "SELECT status FROM sources WHERE source_id='portal'"
    ).fetchone() == ("active",)
    assert db.execute(
        "SELECT kind FROM tasks WHERE source_id='portal' AND status='ready'"
    ).fetchone() == ("snapshot",)


def test_cli_exports_and_imports_four_kinds(
    db, review_items, database_url, monkeypatch, tmp_path
):
    monkeypatch.setenv("DATABASE_URL", database_url)
    monkeypatch.setenv("PERMITS_ENV", "local")
    monkeypatch.setenv("BACKFILL_AS_OF", "2026-11-30")
    path = tmp_path / "reviews.csv"
    result = CliRunner().invoke(app, ["review", "export", str(path)])
    assert result.exit_code == 0, result.exception
    with path.open(newline="") as stream:
        rows = list(csv.DictReader(stream))
    assert len(rows) == 4
    candidate = next(row for row in rows if row["kind"] == "candidate")
    candidate.update(
        action="reject",
        reviewer="Test Reviewer",
        rationale="Confirmed unrelated",
        evidence_urls='["https://city.test/official"]',
    )
    write_csv(path, rows)
    result = CliRunner().invoke(app, ["review", "import", str(path)])
    assert result.exit_code == 0, result.exception
    assert json.loads(result.output)["decisions"] == 1
    assert db.execute("SELECT status FROM candidates").fetchone() == ("rejected",)


@pytest.mark.parametrize("pending_kind", ["review", "deferred"])
@pytest.mark.parametrize("same_cell", [True, False])
def test_absence_checks_ordinary_candidates_by_cell(
    db, review_items, settings, pending_kind, same_cell
):
    db.execute("DELETE FROM source_cells")
    cells = [["city", "test_type" if same_cell else "unrelated"]]
    if pending_kind == "review":
        db.execute(
            "UPDATE candidates SET review_evidence=%s", (json.dumps({"cells": cells}),)
        )
    else:
        db.execute(
            "UPDATE candidates SET status='rejected',pending_verification=%s,pending_parent_task_id=%s",
            (json.dumps({"params": {"cells": cells}}), review_items[1]),
        )
    submitted = decision(by_kind(db)["exhausted_cell"], "no_online_source")
    if same_cell:
        with pytest.raises(ValueError, match="pending discovery decision"):
            apply_review_rows(db, [submitted], settings)
        assert db.execute("SELECT count(*) FROM records_requests").fetchone() == (0,)
    else:
        apply_review_rows(db, [submitted], settings)
        assert db.execute("SELECT status FROM cells").fetchone() == (
            "no_online_source",
        )


@pytest.mark.parametrize("status", ["needs_review", "rejected"])
def test_absence_checks_other_episode_observations_independently(
    db, review_items, settings, status
):
    db.execute("DELETE FROM source_cells")
    episode = uuid4()
    db.execute(
        "INSERT INTO discovery_episode_cells(episode_id,issuer_id,permit_type,stage,disposition,backfill_as_of) "
        "VALUES(%s,'city','test_type',6,'closed','2026-11-30')",
        (episode,),
    )
    db.execute(
        "INSERT INTO discovery_observations(episode_id,issuer_id,permit_type,candidate_id,task_id,evidence) "
        "VALUES(%s,'city','test_type',%s,%s,%s)",
        (episode, review_items[0], review_items[1], json.dumps({"status": status})),
    )
    db.execute(
        "UPDATE candidates SET review_evidence=%s",
        (json.dumps({"cells": [["city", "test_type"]], "observations": []}),),
    )
    # The shared candidate stays open; the observation owns this cell's decision.
    submitted = decision(by_kind(db)["exhausted_cell"], "no_online_source")
    if status == "needs_review":
        with pytest.raises(ValueError, match="pending discovery decision"):
            apply_review_rows(db, [submitted], settings)
        assert db.execute("SELECT count(*) FROM records_requests").fetchone() == (0,)
    else:
        apply_review_rows(db, [submitted], settings)
        assert db.execute("SELECT status FROM cells").fetchone() == (
            "no_online_source",
        )


@pytest.mark.parametrize("status", ["dead", "blocked"])
@pytest.mark.parametrize("accepted", [False, True])
def test_absence_checks_failed_human_lead_verification(
    db, review_items, settings, status, accepted
):
    db.execute("DELETE FROM source_cells")
    submit_lead(
        db,
        settings,
        {
            "issuer_id": "city",
            "url": "https://city.test/new-permits",
            "platform": None,
            "config": {},
            "cells": [{"issuer_id": "city", "permit_type": "test_type"}],
        },
        reviewer="Test Reviewer",
        rationale="New public lead",
        evidence_urls=["https://city.test/permits"],
    )
    db.execute("UPDATE candidates SET status='rejected'")
    db.execute(
        'UPDATE discovery_observations SET evidence=evidence || \'{"status":"rejected"}\''
    )
    db.execute(
        "UPDATE tasks SET status=%s,review_accepted=%s WHERE source_id='discovery-verify'",
        (status, accepted),
    )
    submitted = decision(by_kind(db)["exhausted_cell"], "no_online_source")
    if not accepted:
        with pytest.raises(ValueError, match="pending discovery decision"):
            apply_review_rows(db, [submitted], settings)
        assert db.execute("SELECT count(*) FROM records_requests").fetchone() == (0,)
    else:
        apply_review_rows(db, [submitted], settings)
        assert db.execute("SELECT status FROM cells").fetchone() == (
            "no_online_source",
        )


def test_reused_human_lead_keeps_terminal_review_scoped(db, review_items, settings):
    from permits.core.models import Outcome, Result, Verification
    from permits.db.queue import Queue

    db.execute("DELETE FROM source_cells")
    db.execute(
        "UPDATE candidates SET status='rejected',review_evidence=%s",
        (
            json.dumps(
                {
                    "cells": [["city", "test_type"]],
                    "observations": [],
                    "status": "rejected",
                }
            ),
        ),
    )
    submit_lead(
        db,
        settings,
        {
            "issuer_id": "city",
            "url": "https://city.test/records",
            "platform": None,
            "config": {},
            "cells": [{"issuer_id": "city", "permit_type": "test_type"}],
        },
        reviewer="Test Reviewer",
        rationale="Recheck the public lead",
        evidence_urls=["https://city.test/permits"],
    )
    db.commit()
    db.autocommit = True
    queue = Queue(db, max_claim_seconds=600, backfill_as_of=settings.backfill_as_of)
    probe = queue.claim("discovery", "verifier")
    assert probe is not None
    assert queue.finish(
        probe,
        Result(
            Outcome.DONE,
            verification=Verification(
                status="needs_review",
                reason="Scope remains uncertain",
            ),
        ),
    )
    submitted = decision(by_kind(db)["exhausted_cell"], "no_online_source")
    with pytest.raises(ValueError, match="pending discovery decision"):
        apply_review_rows(db, [submitted], settings)
    assert db.execute("SELECT count(*) FROM records_requests").fetchone() == (0,)


@pytest.mark.parametrize("verdict", ["needs_review", "rejected"])
def test_human_probe_preserves_another_cells_review(
    db, review_items, settings, verdict
):
    from permits.core.models import Outcome, Result, Verification
    from permits.db.queue import Queue

    db.execute("DELETE FROM source_cells")
    db.execute(
        "INSERT INTO permit_types(code,family,name,description) VALUES('electrical','trade','Electrical','Fixture')"
    )
    db.execute("INSERT INTO cells(issuer_id,permit_type) VALUES('city','electrical')")
    db.execute(
        "INSERT INTO discovery_episode_cells(episode_id,issuer_id,permit_type,stage,disposition,backfill_as_of) "
        "VALUES(%s,'city','electrical',6,'review','2026-11-30')",
        (review_items[2],),
    )
    db.execute(
        "INSERT INTO discovery_observations(episode_id,issuer_id,permit_type,candidate_id,task_id,evidence) "
        "VALUES(%s,'city','test_type',%s,%s,%s)",
        (
            review_items[2],
            review_items[0],
            review_items[1],
            json.dumps(
                {
                    "status": "needs_review",
                    "cells": [["city", "test_type"]],
                    "observations": [{"cells": [["city", "test_type"]]}],
                }
            ),
        ),
    )
    submit_lead(
        db,
        settings,
        {
            "issuer_id": "city",
            "url": "https://city.test/records",
            "platform": None,
            "config": {},
            "cells": [{"issuer_id": "city", "permit_type": "electrical"}],
        },
        reviewer="Test Reviewer",
        rationale="Check electrical scope",
        evidence_urls=["https://city.test/permits"],
    )
    db.commit()
    db.autocommit = True
    queue = Queue(db, max_claim_seconds=600, backfill_as_of=settings.backfill_as_of)
    probe = queue.claim("discovery", "verifier")
    assert probe is not None
    assert queue.finish(
        probe,
        Result(
            Outcome.DONE,
            verification=Verification(status=verdict, reason="Scope checked"),
        ),
    )
    exhausted = {
        item["cells"][0]["permit_type"]: item
        for item in pending_reviews(db)
        if item["kind"] == "exhausted_cell"
    }
    with pytest.raises(ValueError, match="pending discovery decision"):
        apply_review_rows(
            db, [decision(exhausted["test_type"], "no_online_source")], settings
        )
    submitted = decision(exhausted["electrical"], "no_online_source")
    if verdict == "needs_review":
        with pytest.raises(ValueError, match="pending discovery decision"):
            apply_review_rows(db, [submitted], settings)
    else:
        apply_review_rows(db, [submitted], settings)
        assert db.execute(
            "SELECT status FROM cells WHERE permit_type='electrical'"
        ).fetchone() == ("no_online_source",)


def test_repeated_human_lead_gets_fresh_probe_in_new_episode(
    db, review_items, settings
):
    from permits.core.models import Outcome, Result, Verification
    from permits.db.queue import Queue

    declaration = {
        "issuer_id": "city",
        "url": "https://city.test/records",
        "platform": None,
        "config": {},
        "cells": [{"issuer_id": "city", "permit_type": "test_type"}],
    }
    arguments = {
        "reviewer": "Test Reviewer",
        "rationale": "Recheck lead",
        "evidence_urls": ["https://city.test/permits"],
    }
    submit_lead(db, settings, declaration, **arguments)
    db.commit()
    db.autocommit = True
    queue = Queue(db, max_claim_seconds=600, backfill_as_of=settings.backfill_as_of)
    probe = queue.claim("discovery", "verifier")
    assert probe is not None
    assert queue.finish(
        probe,
        Result(
            Outcome.DONE,
            verification=Verification(status="rejected", reason="Wrong scope"),
        ),
    )
    submit_lead(db, settings, declaration, **arguments)
    assert db.execute("SELECT status FROM candidates").fetchone() == ("rejected",)
    assert db.execute(
        "SELECT count(*) FROM tasks WHERE source_id='discovery-verify'"
    ).fetchone() == (1,)
    assert db.execute(
        "SELECT evidence->>'status' FROM discovery_observations"
    ).fetchone() == ("rejected",)
    db.execute("UPDATE discovery_episode_cells SET disposition='closed'")
    episode = uuid4()
    db.execute(
        "INSERT INTO discovery_episode_cells(episode_id,issuer_id,permit_type,stage,disposition,backfill_as_of) "
        "VALUES(%s,'city','test_type',6,'review','2026-11-30')",
        (episode,),
    )
    submit_lead(db, settings, declaration, **arguments)
    next_probe = queue.claim("discovery", "verifier")
    assert next_probe is not None and next_probe.task_id != probe.task_id
    assert queue.finish(
        next_probe,
        Result(
            Outcome.DONE,
            verification=Verification(status="rejected", reason="Still wrong scope"),
        ),
    )
    assert db.execute(
        "SELECT evidence->>'status' FROM discovery_observations WHERE episode_id=%s",
        (episode,),
    ).fetchone() == ("rejected",)
