"""Repeated discoveries retain their evidence and verify only the proposed scope."""

from datetime import date
from functools import partial
from uuid import uuid4

import pytest
from psycopg.rows import class_row

from permits.cli.planning import plan_source
from permits.core.models import (
    Candidate,
    Outcome,
    Result,
    Source,
    TaskSpec,
    Verification,
)
from permits.db.queue import Queue

pytest_plugins = ("test_migrations",)
CUTOFF = date(2024, 6, 30)


@pytest.fixture
def queue(db):
    db.execute(
        "INSERT INTO permit_types(code,family,name,description) "
        "VALUES ('electrical','trade','Electrical','Fixture')"
    )
    db.execute(
        "INSERT INTO cells(issuer_id,permit_type) "
        "VALUES ('city','test_type'),('city','electrical')"
    )
    db.commit()
    db.autocommit = True
    return Queue(
        db,
        max_claim_seconds=600,
        backfill_as_of=CUTOFF,
        on_source_verified=partial(plan_source, mode="initial"),
    )


def observe(db, queue, permit, *, confidence=1.0, evidence="first"):
    episode = uuid4()
    permits = [permit] if isinstance(permit, str) else permit
    db.execute(
        "INSERT INTO discovery_episode_cells(episode_id,issuer_id,permit_type,stage,disposition,backfill_as_of) "
        "SELECT %s,'city',p,1,'running',%s FROM unnest(%s::text[]) p",
        (episode, CUTOFF, permits),
    )
    with db.cursor(row_factory=class_row(Source)) as cursor:
        source = cursor.execute(
            "SELECT * FROM sources WHERE source_id='portal'"
        ).fetchone()
    queue.enqueue(
        source,
        [
            TaskSpec(
                "find",
                {"ladder": {"episode_id": str(episode)}, "nonce": str(episode)},
                lane="discovery",
                host="catalog.test",
                scope="item",
            )
        ],
    )
    task = queue.claim("discovery", "finder")
    assert task is not None and task.kind == "find"
    db.execute(
        "INSERT INTO discovery_work(episode_id,issuer_id,permit_type,stage,finder,task_id) "
        "SELECT %s,'city',p,1,'finder-registry',%s FROM unnest(%s::text[]) p",
        (episode, task.task_id, permits),
    )
    assert queue.finish(
        task,
        Result(
            Outcome.DONE,
            candidates=[
                Candidate(
                    issuer_id="city",
                    url="https://data.test/permits",
                    finder="finder-registry",
                    platform_guess="socrata",
                    confidence=confidence,
                    cells=[("city", code) for code in permits],
                    config={"dataset_id": "abcd-1234"},
                    evidence_urls=[f"https://city.test/{evidence}"],
                )
            ],
        ),
    )
    return task, episode


def verify(queue):
    task = queue.claim("discovery", "verifier")
    assert task is not None and task.kind == "verify"
    assert queue.finish(
        task,
        Result(
            Outcome.DONE,
            verification=Verification(
                status="verified",
                reason="Publisher and scope confirmed",
                platform="socrata",
                config={"base_url": "https://data.test", "dataset_id": "abcd-1234"},
                earliest_date="2001-01-01",
            ),
        ),
    )
    return task


def test_existing_verified_candidate_rechecks_new_cells_and_keeps_observations(
    queue, db
):
    original, _ = observe(db, queue, "test_type")
    verify(queue)
    second, episode = observe(db, queue, "electrical", evidence="second")
    probe = queue.claim("discovery", "verifier")
    assert probe is not None, (
        "An existing candidate must not discard a new cell observation"
    )
    assert probe.params["cells"] == [["city", "electrical"]]
    assert probe.params["evidence_urls"] == ["https://city.test/second"]
    assert probe.params["observation_task_id"] == second.task_id
    assert probe.params["observation_episode_id"] == str(episode)
    assert db.execute("SELECT source_id,permit_type FROM source_cells").fetchall() == [
        ("discovery-1", "test_type")
    ]
    assert db.execute(
        "SELECT task_id,evidence->'evidence_urls' FROM discovery_observations ORDER BY task_id"
    ).fetchall() == [
        (original.task_id, ["https://city.test/first"]),
        (second.task_id, ["https://city.test/second"]),
    ]


def test_recovered_gone_url_gets_fresh_collection_source(queue, db):
    observe(db, queue, "test_type")
    verify(queue)
    db.execute("UPDATE sources SET status='gone' WHERE source_id='discovery-1'")
    db.execute(
        "UPDATE tasks SET status='dead',last_error='HTTP 404' WHERE source_id='discovery-1'"
    )
    observe(db, queue, "electrical", evidence="recovered")
    probe = verify(queue)
    assert db.execute(
        "SELECT status FROM sources WHERE source_id='discovery-1'"
    ).fetchone() == ("gone",)
    links = db.execute(
        "SELECT source_id,permit_type FROM source_cells ORDER BY source_id"
    ).fetchall()
    assert links == [
        ("discovery-1", "test_type"),
        (f"discovery-1-verification-{probe.task_id}", "electrical"),
    ]
    assert db.execute(
        "SELECT status,last_error FROM tasks WHERE source_id='discovery-1'"
    ).fetchall() == [("dead", "HTTP 404")]
    assert db.execute(
        "SELECT status FROM tasks WHERE source_id=%s",
        (f"discovery-1-verification-{probe.task_id}",),
    ).fetchall() == [("ready",)]


def test_lost_final_probe_returns_its_observation_to_review(queue, db):
    task, _ = observe(db, queue, "test_type")
    probe = queue.claim("discovery", "verifier")
    db.execute(
        "UPDATE tasks SET attempts=max_attempts,lease_until=now()-interval '1 second' "
        "WHERE task_id=%s",
        (probe.task_id,),
    )
    assert queue.reap() == 1
    assert db.execute(
        "SELECT evidence->>'status' FROM discovery_observations WHERE task_id=%s",
        (task.task_id,),
    ).fetchone() == ("needs_review",)


def test_new_verified_scope_does_not_settle_another_cells_review(queue, db):
    original, _ = observe(db, queue, "test_type", confidence=0.4)
    later, _ = observe(db, queue, "electrical", evidence="confirmed")
    probe = verify(queue)
    assert db.execute("SELECT status FROM candidates").fetchone() == ("needs_review",)
    assert db.execute(
        "SELECT task_id,evidence->>'status',evidence->>'verification_task_id' "
        "FROM discovery_observations ORDER BY task_id"
    ).fetchall() == [
        (original.task_id, "needs_review", None),
        (later.task_id, "verified", str(probe.task_id)),
    ]
    assert db.execute("SELECT permit_type FROM source_cells").fetchall() == [
        ("electrical",)
    ]


def test_already_confirmed_cell_keeps_new_evidence_without_another_probe(queue, db):
    observe(db, queue, "test_type")
    verify(queue)
    queue.advance_discovery()
    later, _ = observe(db, queue, "test_type", evidence="same-scope")
    assert queue.claim("discovery", "verifier") is None
    assert db.execute(
        "SELECT evidence->>'status',evidence->'evidence_urls' "
        "FROM discovery_observations WHERE task_id=%s",
        (later.task_id,),
    ).fetchone() == ("verified", ["https://city.test/same-scope"])


def test_identical_observation_for_two_cells_shares_one_scoped_probe(queue, db):
    observe(db, queue, ["test_type", "electrical"])
    probe = verify(queue)
    assert sorted(probe.params["cells"]) == [
        ["city", "electrical"],
        ["city", "test_type"],
    ]
    assert db.execute("SELECT count(*) FROM tasks WHERE kind='verify'").fetchone() == (
        1,
    )
    assert db.execute(
        "SELECT DISTINCT evidence->>'verification_task_id',evidence->>'status' "
        "FROM discovery_observations"
    ).fetchall() == [(str(probe.task_id), "verified")]
