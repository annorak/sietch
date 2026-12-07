"""Signoff is driven through the CLI against real durable Postgres evidence."""

from copy import deepcopy
from uuid import uuid4

import psycopg
import pytest
import yaml
from click import unstyle
from psycopg.types.json import Jsonb
from typer.testing import CliRunner

from permits.cli import app

pytest_plugins = ("test_migrations",)

AS_OF = "2020-01-31"
TIER1 = (
    "slice_counts",
    "window_coverage",
    "empty_months",
    "task_states",
    "total_reconciles",
)
REVIEW = {
    "backfill_as_of": AS_OF,
    "coverage": {
        "publication": {
            "published_by": "Fixture Owner",
            "location": "https://reports.example.test/coverage",
        },
        "federal_online_scope": {
            "reviewed_by": "Fixture Owner",
            "evidence": "https://reports.example.test/federal",
            "note": "Reviewed the online source for every federal cell.",
        },
        "target_misses": [
            {
                "metric": "precision",
                "reviewed_by": "Fixture Owner",
                "reason": "One source is fewer than the required 100-source sample.",
                "evidence": "https://reports.example.test/source-inventory",
            }
        ],
    },
}


@pytest.fixture
def signoff(db, database_url, monkeypatch, tmp_path, reviewed_rules_dir):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DATABASE_URL", database_url)
    monkeypatch.setenv("BACKFILL_AS_OF", AS_OF)
    monkeypatch.setenv("PERMITS_ENV", "local")
    db.commit()
    db.autocommit = True
    db.execute("UPDATE issuers SET population=100, state_code='OK'")
    db.execute(
        "INSERT INTO issuers(issuer_id,level,kind,name,seed_source,population) "
        "VALUES ('federal','federal','federal_agency','Fixture Agency','fixture',100)"
    )
    db.execute(
        "INSERT INTO permit_types(code,family,name,description) "
        "VALUES ('building','building_trades','Building','Fixture building permits')"
    )
    db.execute(
        "INSERT INTO cells(issuer_id,permit_type,status,covered_from,covered_to) "
        "VALUES ('city','building','covered','2020-01-01',%s), "
        "('federal','building','covered','2020-01-01',%s)",
        (AS_OF, AS_OF),
    )
    db.execute(
        "UPDATE sources SET status='done', date_from='2020-01-01', date_to=%s "
        "WHERE source_id='portal'",
        (AS_OF,),
    )
    db.execute(
        "INSERT INTO source_cells VALUES ('portal','city','building'), "
        "('portal','federal','building')"
    )
    task_id = db.execute(
        "INSERT INTO tasks(source_id,kind,params,params_hash,host,status,finished_at) "
        "VALUES ('portal','window',%s,'window','example.test','done',now()) RETURNING task_id",
        (Jsonb({"from": "2020-01-01", "to": AS_OF}),),
    ).fetchone()[0]
    for name in TIER1:
        db.execute(
            "INSERT INTO completeness_checks(source_id,check_name,passed,details) "
            "VALUES ('portal',%s,true,%s)",
            (
                name,
                Jsonb({"as_of": AS_OF}) if name == "total_reconciles" else Jsonb({}),
            ),
        )
    publish(db)
    review = tmp_path / "review.yaml"
    review.write_text(yaml.safe_dump(REVIEW))
    return review, task_id


def publish(db, missing=0, orphans=0):
    db.execute(
        "INSERT INTO ops_reconciliations(checked_at,inventory_at,missing_objects,orphan_objects) "
        "VALUES (statement_timestamp(),statement_timestamp(),%s,%s)",
        (missing, orphans),
    )


def invoke(review=None, *args):
    options = ["--review", str(review)] if review else []
    return CliRunner().invoke(app, ["report", "signoff", *options, *args])


def gate(result, name, *, green):
    expected = f"- [{'x' if green else ' '}] {'GREEN' if green else 'RED'} {name}"
    assert expected in result.output, result.output or repr(result.exception)


def update_review(path, **updates):
    value = yaml.safe_load(path.read_text())
    value.update(updates)
    path.write_text(yaml.safe_dump(value))


def test_green_report_has_seven_lines_and_full_evidence(db, signoff):
    review, task_id = signoff
    result = invoke(review)
    assert result.exit_code == 0, result.output or repr(result.exception)
    assert result.output.count("- [x] GREEN ") == 7
    assert "M1 status: READY FOR OWNER REVIEW" in result.output
    assert "city / building" in result.output
    assert "federal / building" in result.output
    assert "2020-01-01 to 2020-01-31" in result.output
    assert "portal / window_coverage" in result.output
    assert "missing_objects=0; orphan_objects=0" in result.output
    assert "100-source sample" in result.output
    assert db.execute(
        "SELECT status FROM tasks WHERE task_id=%s", (task_id,)
    ).fetchone() == ("done",)


@pytest.mark.parametrize(
    "status, reason", [("searching", None), ("partial", "  "), ("not_public", " ")]
)
def test_final_cell_gate_rejects_unfinished_or_blank_reason(
    db, signoff, status, reason
):
    review, _ = signoff
    db.execute(
        "UPDATE cells SET status=%s, reason=%s WHERE issuer_id='city'", (status, reason)
    )
    result = invoke(review)
    assert result.exit_code == 1
    gate(result, "Final cells and written reasons", green=False)
    assert "city / building" in result.output
    assert "Not final or missing written reason" in result.output


def test_retired_cell_does_not_block_signoff(db, signoff):
    review, _ = signoff
    db.execute(
        "INSERT INTO cells(issuer_id,permit_type,status,retired_at) "
        "VALUES ('city','test_type','expected',now())"
    )
    result = invoke(review)
    assert result.exit_code == 0, result.output
    assert "city / test_type" not in result.output


@pytest.mark.parametrize("lane", ["http", "browser", "discovery"])
@pytest.mark.parametrize("status", ["ready", "running"])
def test_every_task_lane_blocks_when_work_remains(db, signoff, lane, status):
    review, task_id = signoff
    db.execute(
        "UPDATE tasks SET status=%s,lane=%s WHERE task_id=%s", (status, lane, task_id)
    )
    result = invoke(review)
    assert result.exit_code == 1
    gate(result, "Finished sources and drained task lanes", green=False)
    assert f"Task {task_id} / portal" in result.output
    assert f"{lane} / {status}" in result.output


@pytest.mark.parametrize("status", ["active", "paused", "broken", "done"])
def test_permit_source_without_tasks_is_honestly_unfinished(db, signoff, status):
    review, _ = signoff
    db.execute(
        "INSERT INTO sources(source_id,issuer_id,platform,config,status) "
        "VALUES ('unplanned','city','socrata','{}',%s)",
        (status,),
    )
    result = invoke(review)
    assert result.exit_code == 1
    gate(result, "Finished sources and drained task lanes", green=False)
    assert "unplanned" in result.output
    assert "Unfinished permit source" in result.output


@pytest.mark.parametrize("status", ["blocked", "gone"])
def test_explicit_source_hold_with_written_evidence_is_accounted_for(
    db, signoff, status
):
    review, _ = signoff
    db.execute("UPDATE sources SET status=%s,notes='Agency access review'", (status,))
    result = invoke(review)
    gate(result, "Finished sources and drained task lanes", green=True)
    assert "Agency access review" in result.output


def test_failed_tier1_waiver_can_account_for_unfinished_source(db, signoff):
    review, _ = signoff
    db.execute("UPDATE sources SET status='broken'")
    db.execute(
        "INSERT INTO completeness_checks(source_id,check_name,passed,waived_by,waiver_reason,details) "
        "VALUES ('portal','window_coverage',false,'Reviewer','Agency only exposes January','{}')"
    )
    result = invoke(review)
    gate(result, "Finished sources and drained task lanes", green=True)
    gate(result, "Required Tier 1 and Tier 2 checks", green=True)
    assert "waiver by Reviewer: Agency only exposes January" in result.output


def test_dead_task_acceptance_is_separate_and_bound_to_failure_episode(db, signoff):
    review, task_id = signoff
    db.execute(
        "UPDATE tasks SET status='dead', last_error='Gateway schema changed' WHERE task_id=%s",
        (task_id,),
    )
    event_id = db.execute(
        "SELECT max(event_id) FROM ops_task_events WHERE task_id=%s", (task_id,)
    ).fetchone()[0]
    result = invoke(review)
    gate(result, "Dead tasks resolved or explicitly accepted", green=False)
    assert "Gateway schema changed" in result.output
    update_review(
        review,
        dead_task_acceptances=[
            {
                "task_id": task_id,
                "failure_event_id": event_id,
                "reviewer": "Incident Owner",
                "reason": "Agency supplied the complete replacement export.",
            }
        ],
    )
    result = invoke(review)
    gate(result, "Dead tasks resolved or explicitly accepted", green=True)
    assert "ACCEPTED by Incident Owner" in result.output
    db.execute("UPDATE tasks SET status='ready' WHERE task_id=%s", (task_id,))
    db.execute("UPDATE tasks SET status='dead' WHERE task_id=%s", (task_id,))
    result = invoke(review)
    gate(result, "Dead tasks resolved or explicitly accepted", green=False)
    assert f"failure_event_id={event_id}" not in result.output


def test_acceptance_before_event_tracking_expires_on_the_next_failure(db, signoff):
    review, task_id = signoff
    db.execute("UPDATE tasks SET status='dead' WHERE task_id=%s", (task_id,))
    db.execute("DELETE FROM ops_task_events WHERE task_id=%s", (task_id,))
    result = invoke(review)
    gate(result, "Dead tasks resolved or explicitly accepted", green=False)
    assert "failure predates event tracking" in result.output
    update_review(
        review,
        dead_task_acceptances=[
            {
                "task_id": task_id,
                "failure_event_id": None,
                "reviewer": "Reviewer",
                "reason": "The publisher confirmed that the historical records were lost.",
            }
        ],
    )
    gate(invoke(review), "Dead tasks resolved or explicitly accepted", green=True)
    db.execute("UPDATE tasks SET status='ready' WHERE task_id=%s", (task_id,))
    db.execute("UPDATE tasks SET status='dead' WHERE task_id=%s", (task_id,))
    gate(invoke(review), "Dead tasks resolved or explicitly accepted", green=False)


def test_dead_task_successful_rerun_resolves_failure(db, signoff):
    review, task_id = signoff
    db.execute("UPDATE tasks SET status='dead' WHERE task_id=%s", (task_id,))
    db.execute("UPDATE tasks SET status='ready' WHERE task_id=%s", (task_id,))
    db.execute(
        "UPDATE tasks SET status='done',finished_at=now() WHERE task_id=%s", (task_id,)
    )
    result = invoke(review)
    gate(result, "Dead tasks resolved or explicitly accepted", green=True)
    assert "Fixed and rerun" in result.output
    gate(result, "Required Tier 1 and Tier 2 checks", green=False)
    assert "STALE PASS" in result.output


@pytest.mark.parametrize("name", TIER1)
def test_every_required_tier1_result_must_exist(db, signoff, name):
    review, _ = signoff
    db.execute("DELETE FROM completeness_checks WHERE check_name=%s", (name,))
    result = invoke(review)
    assert result.exit_code == 1
    gate(result, "Required Tier 1 and Tier 2 checks", green=False)
    assert f"portal / {name} | MISSING" in result.output


@pytest.mark.parametrize(
    "reviewer, reason", [(None, None), ("", "Reviewed"), ("Reviewer", "  ")]
)
def test_new_failure_cannot_be_hidden_by_old_pass_or_incomplete_waiver(
    db, signoff, reviewer, reason
):
    review, _ = signoff
    db.execute(
        "INSERT INTO completeness_checks(source_id,check_name,passed,waived_by,waiver_reason,details) "
        "VALUES ('portal','slice_counts',false,%s,%s,%s)",
        (reviewer, reason, Jsonb({"task_id": 42, "reason": "saved_count mismatch"})),
    )
    result = invoke(review)
    gate(result, "Required Tier 1 and Tier 2 checks", green=False)
    assert "saved_count mismatch" in result.output
    assert "42" in result.output


def test_latest_check_tiebreaker_uses_highest_check_id(db, signoff):
    review, _ = signoff
    db.execute(
        "INSERT INTO completeness_checks(source_id,check_name,passed,details,checked_at) "
        "SELECT source_id,check_name,false,'{}',checked_at FROM completeness_checks "
        "WHERE check_name='slice_counts'"
    )
    result = invoke(review)
    gate(result, "Required Tier 1 and Tier 2 checks", green=False)


def test_older_analysis_finishing_later_cannot_hide_a_new_failure(db, signoff):
    review, _ = signoff
    db.execute(
        "INSERT INTO completeness_checks(source_id,check_name,passed,details) "
        "VALUES ('portal','slice_counts',false,'{\"reason\":\"new analysis failed\"}')"
    )
    db.execute(
        "INSERT INTO completeness_checks(source_id,check_name,passed,details,checked_at) "
        "VALUES ('portal','slice_counts',true,'{}',statement_timestamp()-interval '1 minute')"
    )
    result = invoke(review)
    gate(result, "Required Tier 1 and Tier 2 checks", green=False)
    assert "new analysis failed" in result.output


def test_configured_tier2_check_is_required(db, signoff):
    review, _ = signoff
    db.execute(
        "UPDATE sources SET config=%s",
        (Jsonb({"tier2": {"number_gaps": {"applicable": True}}}),),
    )
    result = invoke(review)
    gate(result, "Required Tier 1 and Tier 2 checks", green=False)
    assert "portal / number_gaps | MISSING" in result.output


def test_tier2_evidence_binds_cutoff_config_dates_and_archive_generation(db, signoff):
    from permits.checks.tier2 import source_config_sha256

    review, _ = signoff
    config = {
        "tier2": {
            "format": "csv",
            "task_kinds": ["file"],
            "request_params": {},
            "permit_id_field": "permit_number",
            "issued_date_field": "issued",
            "number_gaps": {
                "applicable": True,
                "field": "permit_number",
                "pattern": "(?P<number>[0-9]+)",
            },
        }
    }
    db.execute("UPDATE sources SET config=%s", (Jsonb(config),))
    details = {
        "as_of": AS_OF,
        "source_config_sha256": source_config_sha256(config),
        "manifest_snapshot_id": 123,
        "object_count": 1,
        "expected_numbers": 100,
        "observed_numbers": 99,
        "missing_numbers": 1,
        "source_date_from": "2020-01-01",
        "source_date_to": AS_OF,
    }

    def record(value):
        db.execute(
            "INSERT INTO completeness_checks(source_id,check_name,passed,details) "
            "VALUES ('portal','number_gaps',true,%s)",
            (Jsonb(value),),
        )

    record(details)
    result = invoke(review)
    gate(result, "Required Tier 1 and Tier 2 checks", green=True)
    record({**details, "missing_numbers": 5})
    gate(invoke(review), "Required Tier 1 and Tier 2 checks", green=False)
    for field, invalid in (
        ("as_of", "2019-01-31"),
        ("source_config_sha256", "0" * 64),
        ("source_date_from", "2019-01-01"),
        ("source_date_to", "2019-12-31"),
    ):
        record({**details, field: invalid})
        result = invoke(review)
        gate(result, "Required Tier 1 and Tier 2 checks", green=False)
        assert "STALE PASS" in result.output
    record(details)
    db.execute(
        "UPDATE ops_history SET last_manifest_change_at=statement_timestamp() WHERE id=1"
    )
    result = invoke(review)
    gate(result, "Required Tier 1 and Tier 2 checks", green=False)


def test_bps_building_cells_require_bound_benchmark_evidence(db, signoff):
    from permits.checks.tier2 import source_config_sha256

    review, _ = signoff
    db.execute("INSERT INTO issuer_bps VALUES ('city',%s)", ("a" * 64,))
    result = invoke(review)
    gate(result, "Required Tier 1 and Tier 2 checks", green=False)
    assert "portal / bps_benchmark | MISSING" in result.output
    config = {
        "tier2": {
            "format": "csv",
            "task_kinds": ["file"],
            "request_params": {},
            "permit_id_field": "number",
            "issued_date_field": "issued",
            "bps_benchmark": {
                "applicable": True,
                "type_field": "work",
                "new_residential_values": ["new"],
                "housing_units_field": "units",
                "scope": "complete_place",
                "scope_reason": "Reviewed complete place.",
            },
        }
    }
    db.execute("UPDATE sources SET config=%s,date_from='2019-01-01'", (Jsonb(config),))
    details = {
        "as_of": AS_OF,
        "source_config_sha256": source_config_sha256(config),
        "source_date_from": "2019-01-01",
        "source_date_to": AS_OF,
        "bps_issuer_ids": ["city"],
    }

    def record(evidence):
        db.execute(
            "INSERT INTO completeness_checks(source_id,check_name,passed,details) "
            "VALUES ('portal','bps_benchmark',true,%s)",
            (Jsonb(evidence),),
        )
        return invoke(review)

    comparison = {
        "issuer_id": "city",
        "year": 2019,
        "bps_housing_units": 10,
        "observed_housing_units": 9,
    }
    details.update(
        manifest_snapshot_id=123,
        object_count=1,
        bps_seed_sha256="a" * 64,
        comparisons=[comparison],
    )
    for field in ("bps_seed_sha256", "manifest_snapshot_id", "comparisons"):
        result = record({k: v for k, v in details.items() if k != field})
        gate(result, "Required Tier 1 and Tier 2 checks", green=False)
        assert "INCOMPLETE PASS" in result.output
    for comparisons in (
        [],
        [dict(comparison, year=2018)],
        [dict(comparison, observed_housing_units=5)],
    ):
        gate(
            record({**details, "comparisons": comparisons}),
            "Required Tier 1 and Tier 2 checks",
            green=False,
        )
    record(details)
    result = invoke(review)
    gate(result, "Required Tier 1 and Tier 2 checks", green=True)
    db.execute("INSERT INTO issuer_bps VALUES ('federal',%s)", ("a" * 64,))
    result = invoke(review)
    gate(result, "Required Tier 1 and Tier 2 checks", green=False)
    assert "STALE PASS" in result.output


@pytest.mark.parametrize("missing, orphans", [(1, 0), (0, 1)])
def test_latest_published_reconciliation_must_balance_both_counts(
    db, signoff, missing, orphans
):
    review, _ = signoff
    publish(db, missing, orphans)
    result = invoke(review)
    assert result.exit_code == 1
    gate(result, "Balanced and current raw ledger", green=False)
    assert f"missing_objects={missing}; orphan_objects={orphans}" in result.output


def test_reconciliation_absence_is_red(db, signoff):
    review, _ = signoff
    db.execute("DELETE FROM ops_reconciliations")
    result = invoke(review)
    gate(result, "Balanced and current raw ledger", green=False)
    assert "Published reconciliation | MISSING" in result.output


def test_pending_manifest_staging_is_red_even_with_zero_discrepancies(db, signoff):
    review, _ = signoff
    fetch_id = uuid4()
    db.execute(
        "INSERT INTO fetch_staging(fetch_id,origin,bytes,sha256,s3_key,fetched_at) "
        "VALUES (%s,'manual',1,%s,%s,now())",
        (fetch_id, "a" * 64, "raw/sha256/aa/" + "a" * 64),
    )
    result = invoke(review)
    gate(result, "Balanced and current raw ledger", green=False)
    assert str(fetch_id) in result.output
    assert "Pending manifest staging" in result.output


@pytest.mark.parametrize("change", ["task", "manifest", "inventory"])
def test_reconciliation_must_postdate_crawl_and_archive_changes(db, signoff, change):
    review, _ = signoff
    if change == "task":
        db.execute("UPDATE tasks SET finished_at=statement_timestamp()")
    elif change == "manifest":
        db.execute(
            "UPDATE ops_history SET last_manifest_change_at=statement_timestamp() WHERE id=1"
        )
    else:
        db.execute("UPDATE ops_reconciliations SET inventory_at='2010-01-01'")
    result = invoke(review)
    gate(result, "Balanced and current raw ledger", green=False)
    assert "STALE" in result.output


def test_missing_coverage_review_is_red_without_fabricating_publication(db, signoff):
    review, _ = signoff
    update_review(review, coverage=None)
    result = invoke(review)
    assert result.exit_code == 1
    gate(result, "Coverage targets and publication", green=False)


@pytest.mark.parametrize(
    "status", ["blocked", "no_online_source", "partial", "requested"]
)
def test_gap_request_must_be_filed_and_cover_exact_issuer_and_type(db, signoff, status):
    review, _ = signoff
    db.execute(
        "UPDATE cells SET status=%s,reason='Missing historical records' WHERE issuer_id='city'",
        (status,),
    )
    request_id = db.execute(
        "INSERT INTO records_requests(issuer_id,permit_types,status,law,channel,requester) "
        "VALUES ('city',ARRAY['building'],'filed','Fixture law','email','Fake Person') RETURNING request_id"
    ).fetchone()[0]
    result = invoke(review)
    gate(result, "Records requests or written no-file decisions", green=False)
    assert "filed_at=MISSING" in result.output
    db.execute(
        "UPDATE records_requests SET filed_at='2020-01-01' WHERE request_id=%s",
        (request_id,),
    )
    result = invoke(review)
    gate(result, "Records requests or written no-file decisions", green=True)
    assert f"request_id={request_id} status=filed filed_at=2020-01-01" in result.output
    db.execute(
        "UPDATE records_requests SET permit_types=ARRAY['test_type'] WHERE request_id=%s",
        (request_id,),
    )
    result = invoke(review)
    gate(result, "Records requests or written no-file decisions", green=False)
    db.execute(
        "UPDATE records_requests SET permit_types=ARRAY['building'],issuer_id='federal' WHERE request_id=%s",
        (request_id,),
    )
    result = invoke(review)
    gate(result, "Records requests or written no-file decisions", green=False)


@pytest.mark.parametrize(
    "status", ["blocked", "no_online_source", "partial", "requested"]
)
def test_written_no_file_decision_only_accepts_three_specified_gap_statuses(
    db, signoff, status
):
    review, _ = signoff
    db.execute(
        "UPDATE cells SET status=%s,reason='Agency records destroyed' WHERE issuer_id='city'",
        (status,),
    )
    update_review(
        review,
        decisions_not_to_file=[
            {
                "issuer_id": "city",
                "permit_type": "building",
                "reviewer": "Records Owner",
                "reason": "Agency confirmed that historical records were destroyed under its retention schedule.",
            }
        ],
    )
    result = invoke(review)
    gate(
        result,
        "Records requests or written no-file decisions",
        green=status != "requested",
    )
    if status != "requested":
        assert "DECISION NOT TO FILE by Records Owner" in result.output


@pytest.mark.parametrize("change", ["date", "unknown", "blank", "duplicate"])
def test_invalid_review_is_rejected_before_report(db, signoff, change):
    review, _ = signoff
    value = deepcopy(REVIEW)
    if change == "date":
        value["backfill_as_of"] = "2020-02-01"
    elif change == "unknown":
        value["accept_all"] = True
    else:
        decision = {
            "issuer_id": "city",
            "permit_type": "building",
            "reviewer": "Owner",
            "reason": "Written decision",
        }
        if change == "blank":
            decision["reason"] = " "
        value["decisions_not_to_file"] = [decision] * (
            2 if change == "duplicate" else 1
        )
    review.write_text(yaml.safe_dump(value))
    result = invoke(review)
    assert result.exit_code == 2
    assert "--review" in unstyle(result.output)
    assert "M1 signoff report" not in result.output


def test_atomic_output_contains_complete_report_and_preserves_stdout_default(
    db, signoff, tmp_path
):
    review, _ = signoff
    output = tmp_path / "signoff.md"
    output.write_text("Previous report")
    result = invoke(review, "--output", str(output))
    assert result.exit_code == 0, result.output or repr(result.exception)
    report = output.read_text()
    assert report.count("- [x] GREEN ") == 7
    assert "Previous report" not in report
    assert list(tmp_path.glob(".signoff.md.*")) == []
    assert result.output == ""


def test_signoff_reads_one_snapshot_during_a_concurrent_cell_change(
    db, database_url, signoff, monkeypatch
):
    import permits.cli.signoff as signoff_module

    review, _ = signoff
    evaluate = signoff_module.evaluate_coverage

    def concurrent_update(connection, coverage_review, as_of, checks):
        with psycopg.connect(database_url) as writer:
            writer.execute("UPDATE cells SET status='searching' WHERE issuer_id='city'")
        return evaluate(connection, coverage_review, as_of, checks)

    monkeypatch.setattr(signoff_module, "evaluate_coverage", concurrent_update)
    result = invoke(review)
    assert result.exit_code == 0, result.output or repr(result.exception)
    assert "searching" not in result.output
    assert db.execute("SELECT status FROM cells WHERE issuer_id='city'").fetchone() == (
        "searching",
    )
    monkeypatch.setattr(signoff_module, "evaluate_coverage", evaluate)
    result = invoke(review)
    gate(result, "Final cells and written reasons", green=False)


def test_duplicate_yaml_keys_are_rejected(db, signoff):
    review, _ = signoff
    review.write_text(review.read_text() + "\nbackfill_as_of: 2020-01-31\n")
    result = invoke(review)
    assert result.exit_code == 2
    assert "duplicate configuration key" in result.output


def test_evidence_cannot_inject_markdown_images_or_html(db, signoff):
    review, task_id = signoff
    db.execute(
        "UPDATE tasks SET status='dead',last_error=%s WHERE task_id=%s",
        (
            "<img src=x> ![tracker](https://example.test/private)\n| forged | row |",
            task_id,
        ),
    )
    result = invoke(review)
    assert "<img" not in result.output
    assert "![tracker]" not in result.output
    assert "&lt;img src=x&gt;" in result.output
    assert "\\!\\[tracker\\]" in result.output
    assert "<br>\\| forged \\| row \\|" in result.output


def test_empty_database_does_not_claim_readiness(db, database_url, monkeypatch):
    db.commit()
    db.autocommit = True
    monkeypatch.setenv("DATABASE_URL", database_url)
    result = invoke()
    assert result.exit_code == 1
    gate(result, "Final cells and written reasons", green=False)
    gate(result, "Finished sources and drained task lanes", green=False)
    gate(result, "Required Tier 1 and Tier 2 checks", green=False)
    gate(result, "Balanced and current raw ledger", green=False)
    assert "No expected-cell evidence is available" in result.output
    assert "M1 status: BLOCKED" in result.output


def test_normal_blocked_task_error_is_written_source_evidence(db, signoff):
    review, _ = signoff
    db.execute("UPDATE sources SET status='blocked',notes=NULL")
    db.execute(
        "UPDATE tasks SET status='blocked',last_error='CAPTCHA requires agency export'"
    )
    result = invoke(review)
    gate(result, "Finished sources and drained task lanes", green=True)
    assert "CAPTCHA requires agency export" in result.output


def test_explicit_tier2_exemptions_are_visible_with_their_reasons(db, signoff):
    review, _ = signoff
    db.execute(
        "UPDATE sources SET config=%s",
        (
            Jsonb(
                {
                    "tier2": {
                        "number_gaps": {
                            "applicable": False,
                            "reason": "Agency assigns random identifiers",
                        },
                        "bps_benchmark": {
                            "applicable": False,
                            "reason": "Contains only electrical trade permits",
                        },
                    }
                }
            ),
        ),
    )
    result = invoke(review)
    gate(result, "Required Tier 1 and Tier 2 checks", green=True)
    assert "portal / number_gaps | NOT APPLICABLE" in result.output
    assert "Agency assigns random identifiers" in result.output
    assert "portal / bps_benchmark | NOT APPLICABLE" in result.output
    assert "Contains only electrical trade permits" in result.output


def test_closed_request_requires_actual_filing_metadata(db, signoff):
    review, _ = signoff
    db.execute(
        "UPDATE cells SET status='requested',reason='Historical export requested' WHERE issuer_id='city'"
    )
    db.execute(
        "INSERT INTO records_requests(issuer_id,permit_types,status,filed_at,law,channel,requester) "
        "VALUES ('city',ARRAY['building'],'closed','2020-01-01',' ','email','Fake Person')"
    )
    result = invoke(review)
    gate(result, "Records requests or written no-file decisions", green=False)
    db.execute("UPDATE records_requests SET law='Fixture public records law'")
    result = invoke(review)
    gate(result, "Records requests or written no-file decisions", green=True)


def test_failed_atomic_write_keeps_the_previous_report(
    db, signoff, tmp_path, monkeypatch
):
    import permits.cli.signoff as signoff_module

    review, _ = signoff
    output = tmp_path / "report.md"
    output.write_text("Previous complete report")

    def fail_replace(source, destination):
        raise OSError("Fixture rename failure")

    monkeypatch.setattr(signoff_module.os, "replace", fail_replace)
    result = invoke(review, "--output", str(output))
    assert result.exit_code == 2
    assert output.read_text() == "Previous complete report"
    assert list(tmp_path.glob(".report.md.*")) == []


def test_missing_rules_block_otherwise_green_signoff_until_each_is_waived(
    db, signoff, reviewed_rules_dir
):
    review, _ = signoff
    for state in ("OK", "AK", "GU", "DC"):
        (reviewed_rules_dir / f"{state}.yaml").unlink()
    db.execute(
        "INSERT INTO issuers(issuer_id,level,kind,name,state_code,seed_source) "
        "VALUES ('no-cells','state','state_agency','Fixture Agency','AK','fixture')"
    )
    result = invoke(review)
    assert result.exit_code == 1
    gate(result, "Coverage targets and publication", green=False)
    assert result.output.count("- [x] GREEN ") == 6
    for state, count in (("OK", 1), ("AK", 1), ("GU", 0), ("DC", 0)):
        assert f"Unruled issuers in {state} | {count} |" in result.output
    assert "2 issuers across 4 jurisdictions" in result.output
    waivers = [
        {
            "state": state,
            "reviewer": "Fixture Owner",
            "reason": f"Research deferred for {state}.",
        }
        for state in ("OK", "AK", "GU", "DC")
    ]
    update_review(review, missing_rules_waivers=waivers[:-1])
    assert invoke(review).exit_code == 1
    update_review(review, missing_rules_waivers=waivers)
    result = invoke(review)
    assert result.exit_code == 0, result.output or repr(result.exception)
    assert "WAIVED by Fixture Owner: Research deferred for DC." in result.output
    assert "Unruled issuers in DC | 0 |" in result.output
    custom_rules = review.parent / "reviewed-rules"
    (review.parent / "config" / "rules").rename(custom_rules)
    assert invoke(review, "--rules-dir", str(custom_rules)).exit_code == 0


@pytest.mark.parametrize("change", ["reviewer", "reason", "state", "duplicate"])
def test_missing_rules_waiver_requires_complete_unique_jurisdiction_review(
    signoff, change
):
    review, _ = signoff
    waiver = {"state": "OK", "reviewer": "Owner", "reason": "Research deferred."}
    if change in {"reviewer", "reason"}:
        waiver[change] = " "
    elif change == "state":
        waiver[change] = "US"
    update_review(
        review, missing_rules_waivers=[waiver] * (2 if change == "duplicate" else 1)
    )
    result = invoke(review)
    assert result.exit_code == 2
    assert "--review" in unstyle(result.output)
