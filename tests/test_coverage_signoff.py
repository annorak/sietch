from datetime import date

import pytest
from pydantic import ValidationError

from permits.checks.coverage_signoff import CoverageReview, evaluate_coverage
from permits.checks.signoff_evidence import SourceChecks

pytest_plugins = ("test_migrations",)
AS_OF = date(2020, 12, 31)
CHECKS = [
    "slice_counts",
    "window_coverage",
    "empty_months",
    "task_states",
    "total_reconciles",
]


def review_data():
    return {
        "publication": {
            "published_by": "Fixture owner",
            "location": "https://reports.example.test/coverage",
        },
        "federal_online_scope": {
            "reviewed_by": "Fixture researcher",
            "evidence": "https://reports.example.test/federal-inventory",
            "note": "Reviewed all active federal source links and offline classifications.",
        },
        "target_misses": [miss("precision")],
    }


def miss(metric):
    return {
        "metric": metric,
        "reviewed_by": "Fixture owner",
        "reason": "Reviewed source inventory and documented this individual target miss.",
        "evidence": "https://reports.example.test/target-review",
    }


def result(db, data=None):
    return evaluate_coverage(
        db,
        CoverageReview.model_validate(review_data() if data is None else data),
        AS_OF,
        SourceChecks.read(db),
    )


@pytest.fixture
def coverage_db(db):
    db.execute("UPDATE issuers SET level='federal',population=100")
    db.execute(
        "INSERT INTO permit_types(code,family,name,description) "
        "VALUES ('building','building_trades','Building','Fixture')"
    )
    db.execute(
        "INSERT INTO cells(issuer_id,permit_type,status,covered_to) "
        "VALUES ('city','building','covered','2019-12-31')"
    )
    db.execute("INSERT INTO source_cells VALUES ('portal','city','building')")
    db.execute("UPDATE sources SET status='done'")
    for name in CHECKS:
        db.execute(
            "INSERT INTO completeness_checks(source_id,check_name,passed,details) "
            "VALUES ('portal',%s,true,jsonb_build_object('as_of', %s::text))",
            (name, AS_OF.isoformat()),
        )
    return db


def test_small_covered_inventory_can_explain_precision_target(coverage_db):
    passed, rows = result(coverage_db)
    assert passed
    assert len(rows) == 8
    assert "zero eligible cells" in rows[7][1]
    assert rows[1][1] == "100.00% (1/1)"
    assert rows[2][1] == "100.00% (100/100)"
    assert rows[3][1] == rows[4][1] == rows[5][1] == "100.00% (1/1)"
    assert rows[6][1] == "unknown (0/0, zero denominator)"
    assert "Miss explained by Fixture owner" in rows[6][2]
    assert "2020-12-31" in rows[0][2]


def test_publication_is_required_even_when_all_target_misses_explained(coverage_db):
    data = review_data()
    del data["publication"]
    passed, rows = result(coverage_db, data)
    assert not passed
    assert rows[0][1] == "unknown"
    assert "publisher and report location" in rows[0][2]


def test_absent_review_does_not_report_success(coverage_db):
    passed, rows = evaluate_coverage(
        coverage_db, None, AS_OF, SourceChecks.read(coverage_db)
    )
    assert not passed
    assert "Missing human review" in rows[3][2]
    assert "No written explanation" in rows[6][2]


def test_final_status_remains_hard_requirement(coverage_db):
    coverage_db.execute("UPDATE cells SET status='searching'")
    data = review_data()
    data["target_misses"] += [
        miss("building_population"),
        miss("federal_online"),
        miss("federal_state"),
    ]
    passed, rows = result(coverage_db, data)
    assert not passed
    assert rows[1][1] == "0.00% (0/1)"
    assert "must have a final status" in rows[1][2]


def test_retired_cells_are_excluded_and_zero_universe_is_unknown(coverage_db):
    coverage_db.execute("UPDATE cells SET status='searching',retired_at=now()")
    data = review_data()
    data["target_misses"] += [
        miss("building_population"),
        miss("federal_online"),
        miss("federal_state"),
    ]
    passed, rows = result(coverage_db, data)
    assert not passed
    assert all(
        rows[index][1] == "unknown (0/0, zero denominator)" for index in (1, 2, 3, 4)
    )


def test_population_target_uses_weight_and_online_sources(coverage_db):
    coverage_db.execute(
        "INSERT INTO issuers(issuer_id,level,kind,name,population,seed_source) "
        "VALUES ('small','local','municipality','Small place',10,'fixture')"
    )
    coverage_db.execute(
        "INSERT INTO cells(issuer_id,permit_type,status,reason) "
        "VALUES ('small','building','no_online_source','Paper archive')"
    )
    assert not result(coverage_db)[
        0
    ]  # The new absence requires a recall audit or a documented miss.
    data = review_data()
    data["target_misses"].append(miss("recall"))
    assert result(coverage_db, data)[0]
    coverage_db.execute("UPDATE issuers SET population=20 WHERE issuer_id='small'")
    passed, rows = result(coverage_db, data)
    assert not passed
    assert rows[2][1] == "83.33% (100/120)"
    data["target_misses"].append(miss("building_population"))
    assert result(coverage_db, data)[0]
    coverage_db.execute("UPDATE issuers SET population=10 WHERE issuer_id='small'")
    coverage_db.execute("DELETE FROM source_cells")
    assert result(coverage_db)[1][2][1] == "0.00% (0/110)"


def test_unknown_population_does_not_hide_behind_known_100_percent(coverage_db):
    coverage_db.execute("UPDATE issuers SET population=NULL")
    passed, rows = result(coverage_db)
    assert not passed
    assert rows[2][1] == "unknown (0/0, zero denominator)"
    assert "1 have unknown or invalid population" in rows[2][2]
    data = review_data()
    data["target_misses"].append(miss("building_population"))
    assert result(coverage_db, data)[0]


def test_federal_online_inventory_is_reviewed_and_unlinked_cells_unknown(coverage_db):
    data = review_data()
    del data["federal_online_scope"]
    assert not result(coverage_db, data)[0]
    coverage_db.execute("DELETE FROM source_cells")
    passed, rows = result(coverage_db)
    assert not passed
    assert "unclassified for 1." in rows[3][2]
    coverage_db.execute(
        "UPDATE cells SET status='no_online_source',reason='Paper only'"
    )
    assert "unclassified for 0." in result(coverage_db)[1][3][2]


def test_federal_state_requested_needs_filing_metadata(coverage_db):
    coverage_db.execute(
        "UPDATE cells SET status='requested',reason='Requested archive'"
    )
    data = review_data()
    data["target_misses"] += [miss("building_population"), miss("federal_online")]
    coverage_db.execute(
        "INSERT INTO records_requests(issuer_id,permit_types,status) "
        "VALUES ('city',ARRAY['building'],'draft')"
    )
    assert not result(coverage_db, data)[0]
    coverage_db.execute(
        "UPDATE records_requests SET status='closed',notes='Cancelled unfiled draft'"
    )
    assert not result(coverage_db, data)[0]
    coverage_db.execute(
        "UPDATE records_requests SET status='filed',filed_at='2021-01-02',"
        "law='Fixture FOIA',channel='email',requester='Fixture coordinator'"
    )
    assert result(coverage_db, data)[0]


def test_latest_tier1_waivers_do_not_count_as_passing_or_cross_checks(coverage_db):
    coverage_db.execute(
        "INSERT INTO completeness_checks(source_id,check_name,passed,waived_by,waiver_reason,details) "
        "VALUES ('portal','slice_counts',false,'Fixture owner','Portal count defect','{}')"
    )
    passed, rows = result(coverage_db)
    assert not passed
    assert rows[5][1] == "0.00% (0/1)"
    data = review_data()
    data["target_misses"].append(miss("tier1"))
    assert result(coverage_db, data)[0]
    coverage_db.execute(
        "INSERT INTO completeness_checks(source_id,check_name,passed,details) "
        "VALUES ('portal','empty_months',false,'{}')"
    )
    passed, rows = result(coverage_db, data)
    assert not passed
    assert "portal/empty_months" in rows[5][2]


def test_missing_tier1_check_requires_its_own_result(coverage_db):
    coverage_db.execute(
        "DELETE FROM completeness_checks WHERE check_name='task_states'"
    )
    data = review_data()
    data["target_misses"].append(miss("tier1"))
    passed, rows = result(coverage_db, data)
    assert not passed
    assert "portal/task_states" in rows[5][2]


def test_latest_check_uses_checked_time_before_id(coverage_db):
    coverage_db.execute(
        "INSERT INTO completeness_checks(source_id,check_name,passed,details,checked_at) "
        "VALUES ('portal','slice_counts',false,'{}','1999-01-01')"
    )
    assert result(coverage_db)[0]


def test_new_task_invalidates_previous_passes_in_coverage_target(coverage_db):
    coverage_db.execute(
        "INSERT INTO tasks(source_id, kind, params, params_hash, host, status) "
        "VALUES ('portal','page','{}','new-work','example.test','done')"
    )
    passed, rows = result(coverage_db)
    assert not passed
    assert rows[5][1] == "0.00% (0/1)"
    assert "portal/slice_counts" in rows[5][2]


def test_previous_cutoff_does_not_certify_current_total(coverage_db):
    coverage_db.execute(
        """UPDATE completeness_checks SET details='{"as_of":"2019-12-31"}'
        WHERE check_name='total_reconciles'"""
    )
    passed, rows = result(coverage_db)
    assert not passed
    assert "portal/total_reconciles" in rows[5][2]


def add_hundred_sources(db):
    db.execute(
        "INSERT INTO sources(source_id,issuer_id,platform,config,status) "
        "SELECT 'source-'||n,'city','socrata','{}','done' FROM generate_series(1,99) n"
    )
    db.execute(
        "INSERT INTO source_cells SELECT source_id,'city','building' FROM sources WHERE source_id<>'portal'"
    )
    db.execute(
        "INSERT INTO completeness_checks(source_id,check_name,passed,details) "
        "SELECT s.source_id,c,true,jsonb_build_object('as_of', %s::text) FROM sources s CROSS JOIN unnest(%s::text[]) c "
        "WHERE s.source_id<>'portal'",
        (AS_OF.isoformat(), CHECKS),
    )


def audit_data():
    return {
        "reviewed_by": "Fixture auditor",
        "evidence": "https://reports.example.test/audit.csv",
        "sample_method": "100 distinct randomly selected permit sources",
        "samples": [
            {
                "source_id": source,
                "issuer_id": "city",
                "permit_type": "building",
                "issuer_correct": index < 98,
                "permit_type_correct": True,
            }
            for index, source in enumerate(
                ["portal", *[f"source-{n}" for n in range(1, 100)]]
            )
        ],
    }


def test_99_percent_requires_every_nonpassing_source_waived(coverage_db):
    add_hundred_sources(coverage_db)
    coverage_db.execute(
        "UPDATE completeness_checks SET passed=false,waived_by='Fixture owner',"
        "waiver_reason='Source reviewed' WHERE source_id='portal'"
    )
    passed, rows = result(coverage_db)
    assert passed
    assert rows[5][1] == "99.00% (99/100)"
    coverage_db.execute(
        "UPDATE completeness_checks SET waived_by=' ' WHERE source_id='portal' AND check_name='slice_counts'"
    )
    data = review_data()
    data["target_misses"].append(miss("tier1"))
    assert not result(coverage_db, data)[0]


def test_98_of_100_precision_and_incorrect_membership(coverage_db):
    add_hundred_sources(coverage_db)
    data = review_data()
    data["target_misses"] = []
    data["precision_audit"] = audit_data()
    passed, rows = result(coverage_db, data)
    assert passed
    assert rows[6][1] == "98.00% (98/100)"
    data["precision_audit"]["samples"][0]["issuer_id"] = "wrong-issuer"
    passed, rows = result(coverage_db, data)
    assert not passed
    assert rows[6][1] == "97.00% (97/100)"
    data["target_misses"] = [miss("precision")]
    assert result(coverage_db, data)[0]


@pytest.mark.parametrize("count", [0, 99, 101])
def test_precision_audit_requires_100_distinct_samples(count):
    audit = audit_data()
    audit["samples"] = (audit["samples"] + audit["samples"])[:count]
    with pytest.raises(ValidationError):
        CoverageReview(precision_audit=audit)


def test_precision_duplicate_sources_are_rejected():
    audit = audit_data()
    audit["samples"][-1] = audit["samples"][0]
    with pytest.raises(ValidationError):
        CoverageReview(precision_audit=audit)


@pytest.mark.parametrize(
    "data",
    [
        {"publication": {"published_by": " ", "location": "somewhere"}},
        {"target_misses": [miss("precision"), miss("precision")]},
        {"target_misses": [miss("final_status")]},
        {"publication": {"published_by": "Owner", "location": " "}},
        {
            "federal_online_scope": {
                "reviewed_by": "Owner",
                "note": "Reviewed",
                "evidence": " ",
            }
        },
        {"unknown_field": True},
    ],
)
def test_review_rejects_blank_evidence_duplicate_misses_and_unknown_fields(data):
    with pytest.raises(ValidationError):
        CoverageReview.model_validate(data)
