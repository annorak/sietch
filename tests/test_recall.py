"""Manual recall evidence is frozen, replayable and visible in signoff."""

import csv
import io
import json
from datetime import UTC, date, datetime, timedelta
from uuid import uuid4

import pytest
from test_signoff import gate, invoke, update_review
from typer.testing import CliRunner

from permits.cli import app
from permits.core.config import Settings
from permits.db.recall import (
    RecallFinding,
    draw_recall,
    export_recall,
    import_recall,
    recall_evidence,
)

pytest_plugins = ("test_signoff",)
AS_OF = date(2020, 1, 31)
SETTINGS = Settings(backfill_as_of=AS_OF, _env_file=None)


def gaps(db, count):
    db.execute(
        "INSERT INTO permit_types(code,family,name,description) "
        "SELECT 'gap_' || n,'test','Gap ' || n,'fixture' FROM generate_series(1,%s) n",
        (count,),
    )
    db.execute(
        "INSERT INTO cells(issuer_id,permit_type,status,reason,evidence) "
        "SELECT 'city',code,'no_online_source','Reviewed independent searches',"
        '\'{"search":"https://example.test/no-records"}\'::jsonb '
        "FROM permit_types WHERE starts_with(code,'gap_')"
    )


def csv_rows(body):
    return list(csv.DictReader(io.StringIO(body)))


def csv_body(rows):
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
    writer.writeheader()
    writer.writerows(rows)
    return stream.getvalue()


def complete(row, outcome="confirmed_absent"):
    row.update(
        reviewer="Fixture Reviewer",
        reviewed_at=(
            datetime.fromisoformat(row["drawn_at"]) + timedelta(seconds=900)
        ).isoformat()
        if "drawn_at" in row
        else datetime.now(UTC).isoformat(),
        time_spent_seconds="900",
        queries=json.dumps(["city building permits public records"]),
        evidence_urls=json.dumps(["https://example.test/searched"]),
        outcome=outcome,
        found_url="https://example.test/permits" if outcome == "found_source" else "",
        reason="Checked issuer and alternate county publication routes",
    )


def test_frozen_draw_without_replacement_and_replay(db):
    gaps(db, 60)
    audit = uuid4()
    draw_recall(db, audit, AS_OF, 17)
    original = export_recall(db, audit)
    rows = csv_rows(original)
    assert len(rows) == 50
    assert len({(row["issuer_id"], row["permit_type"]) for row in rows}) == 50
    assert {row["population_size"] for row in rows} == {"60"}
    db.execute("UPDATE cells SET status='searching',reason='Found later'")
    draw_recall(db, audit, AS_OF, 17)
    assert export_recall(db, audit) == original
    assert json.loads(rows[0]["snapshot"])["reason"] == "Reviewed independent searches"
    with pytest.raises(ValueError, match="different cutoff or seed"):
        draw_recall(db, audit, AS_OF, 18)


def test_same_seed_draws_same_cells(db):
    gaps(db, 55)
    first, second = uuid4(), uuid4()
    draw_recall(db, first, AS_OF, 7)
    draw_recall(db, second, AS_OF, 7)
    assert [r["permit_type"] for r in csv_rows(export_recall(db, first))] == [
        r["permit_type"] for r in csv_rows(export_recall(db, second))
    ]


def test_episode_attempt_evidence_is_frozen_with_the_cell(db):
    gaps(db, 1)
    episode, audit = uuid4(), uuid4()
    db.execute(
        "INSERT INTO discovery_episode_cells(episode_id,issuer_id,permit_type,stage,disposition,backfill_as_of) "
        "VALUES (%s,'city','gap_1',6,'closed',%s)",
        (episode, AS_OF),
    )
    db.execute(
        "INSERT INTO discovery_work(episode_id,issuer_id,permit_type,stage,finder,reason) "
        "VALUES (%s,'city','gap_1',4,'finder-website-crawl','No official homepage')",
        (episode,),
    )
    draw_recall(db, audit, AS_OF, 5)
    original = export_recall(db, audit)
    snapshot = json.loads(csv_rows(original)[0]["snapshot"])
    assert (
        snapshot["discovery_episodes"][0]["attempts"][0]["reason"]
        == "No official homepage"
    )
    db.execute("UPDATE discovery_work SET reason='New evidence later'")
    assert export_recall(db, audit) == original


def test_recording_is_idempotent_preserves_failures_and_denominator(db):
    gaps(db, 3)
    audit = uuid4()
    draw_recall(db, audit, AS_OF, 3)
    rows = csv_rows(export_recall(db, audit))
    complete(rows[0])
    complete(rows[1], "inconclusive")
    assert import_recall(db, csv_body(rows), SETTINGS) == 2
    assert import_recall(db, csv_body(rows), SETTINGS) == 0
    confirmed, sampled, evidence = recall_evidence(db, AS_OF)
    assert (confirmed, sampled) == (1, 3)
    assert "shortfall=47" in evidence
    assert "inconclusive" in evidence and "unfinished" in evidence
    assert "Fixture Reviewer" in evidence and "alternate county" in evidence
    complete(rows[1])
    with pytest.raises(ValueError, match="already recorded"):
        import_recall(db, csv_body(rows), SETTINGS)


@pytest.mark.parametrize(
    "field,value", [("seed", "999"), ("snapshot", "{}"), ("permit_type", "unknown")]
)
def test_changed_frozen_fields_cannot_be_imported(db, field, value):
    gaps(db, 1)
    audit = uuid4()
    draw_recall(db, audit, AS_OF, 1)
    rows = csv_rows(export_recall(db, audit))
    complete(rows[0])
    rows[0][field] = value
    with pytest.raises(ValueError):
        import_recall(db, csv_body(rows), SETTINGS)
    assert recall_evidence(db, AS_OF)[:2] == (0, 1)


def test_invalid_later_row_rolls_back_whole_import(db):
    gaps(db, 2)
    audit = uuid4()
    draw_recall(db, audit, AS_OF, 1)
    rows = csv_rows(export_recall(db, audit))
    for row in rows:
        complete(row)
    complete(rows[0], "found_source")
    rows[1]["time_spent_seconds"] = "899"
    with pytest.raises(ValueError, match="900 seconds"):
        import_recall(db, csv_body(rows), SETTINGS)
    assert recall_evidence(db, AS_OF)[:2] == (0, 2)
    assert db.execute("SELECT count(*) FROM candidates").fetchone() == (0,)
    assert db.execute("SELECT count(*) FROM tasks WHERE kind='verify'").fetchone() == (
        0,
    )


def test_found_source_queues_verification_and_preserves_absence_snapshot(db):
    gaps(db, 1)
    audit = uuid4()
    draw_recall(db, audit, AS_OF, 1)
    rows = csv_rows(export_recall(db, audit))
    complete(rows[0], "found_source")
    assert import_recall(db, csv_body(rows), SETTINGS) == 1
    assert import_recall(db, csv_body(rows), SETTINGS) == 0
    tasks = db.execute("SELECT kind,params FROM tasks WHERE kind='verify'").fetchall()
    assert len(tasks) == 1
    assert tasks[0][1]["cells"] == [["city", "gap_1"]]
    assert tasks[0][1]["evidence_urls"] == ["https://example.test/searched"]
    assert db.execute("SELECT count(*) FROM source_cells").fetchone() == (0,)
    confirmed, sampled, evidence = recall_evidence(db, AS_OF)
    assert (confirmed, sampled) == (0, 1)
    assert "found_source" in evidence and "https://example.test/permits" in evidence
    assert '"status": "no_online_source"' in evidence


def test_duplicate_rows_and_wrong_cutoff_are_rejected(db):
    gaps(db, 1)
    audit = uuid4()
    draw_recall(db, audit, AS_OF, 1)
    rows = csv_rows(export_recall(db, audit))
    complete(rows[0])
    with pytest.raises(ValueError, match="Duplicate"):
        import_recall(db, csv_body(rows + rows), SETTINGS)
    wrong_cutoff = SETTINGS.model_copy(update={"backfill_as_of": date(2020, 2, 1)})
    with pytest.raises(ValueError, match="BACKFILL_AS_OF mismatch"):
        import_recall(db, csv_body(rows), wrong_cutoff)
    assert recall_evidence(db, AS_OF)[:2] == (0, 1)


def test_csv_cli_draw_export_and_import(db, database_url, monkeypatch, tmp_path):
    gaps(db, 1)
    db.commit()
    monkeypatch.setenv("DATABASE_URL", database_url)
    monkeypatch.setenv("BACKFILL_AS_OF", str(AS_OF))
    monkeypatch.setenv("PERMITS_ENV", "local")
    runner = CliRunner()
    audit = str(uuid4())
    result = runner.invoke(app, ["recall", "draw", audit, "--seed", "42"])
    assert result.exit_code == 0, result.output or repr(result.exception)
    exported = runner.invoke(app, ["recall", "export", audit])
    assert exported.output == result.output
    rows = csv_rows(result.output)
    complete(rows[0])
    path = tmp_path / "recall.csv"
    path.write_text(csv_body(rows))
    recorded = runner.invoke(app, ["recall", "import", str(path)])
    assert recorded.exit_code == 0, recorded.output or repr(recorded.exception)
    assert "Recorded 1 recall findings" in recorded.output


def test_recall_signoff_retains_seven_gates_and_existing_evidence(db, signoff):
    review, _ = signoff
    gaps(db, 50)
    audit = uuid4()
    draw_recall(db, audit, AS_OF, 1)
    rows = csv_rows(export_recall(db, audit))
    for row in rows[:44]:
        complete(row)
    assert import_recall(db, csv_body(rows), SETTINGS) == 44
    gate(invoke(review), "Coverage targets and publication", green=False)
    complete(rows[44])
    assert import_recall(db, csv_body(rows), SETTINGS) == 1
    result = invoke(review)
    gate(result, "Coverage targets and publication", green=True)
    assert "90.00%" in result.output and "45/50" in result.output
    assert str(audit) in result.output and "unfinished" in result.output
    assert "100-source sample" in result.output
    assert result.output.count("- [") == 7


def test_missing_recall_is_red_and_shortfall_can_be_explained(db, signoff):
    review, _ = signoff
    gaps(db, 1)
    result = invoke(review)
    gate(result, "Coverage targets and publication", green=False)
    assert "No recall audit supplied for 1" in result.output
    audit = uuid4()
    draw_recall(db, audit, AS_OF, 4)
    rows = csv_rows(export_recall(db, audit))
    complete(rows[0])
    import_recall(db, csv_body(rows), SETTINGS)
    result = invoke(review)
    gate(result, "Coverage targets and publication", green=False)
    import yaml

    value = yaml.safe_load(review.read_text())
    value["coverage"]["target_misses"].append(
        {
            "metric": "recall",
            "reviewed_by": "Fixture Owner",
            "reason": "Only one eligible gap cell exists",
            "evidence": "https://example.test/frame",
        }
    )
    update_review(review, coverage=value["coverage"])
    result = invoke(review)
    gate(result, "Coverage targets and publication", green=True)
    assert "shortfall=49" in result.output


def test_confirming_absence_requires_independent_search_evidence():
    row = {}
    complete(row)
    row["queries"] = []
    row["evidence_urls"] = ["https://example.test/searched"]
    row["found_url"] = None
    with pytest.raises(ValueError, match="queries"):
        RecallFinding.model_validate(row)
