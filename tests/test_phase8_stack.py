"""Run Phase 8 against the Compose services and read the report an operator sees."""

import json
from contextlib import closing
from hashlib import sha256
from io import BytesIO
from uuid import uuid4

from psycopg.types.json import Jsonb
from typer.testing import CliRunner

from permits.cli import app
from permits.core.config import load_settings
from permits.storage.client import create_s3_client
from permits.storage.raw import RawStore

pytest_plugins = ("test_migrations",)


def test_committed_csv_to_m1_report(
    db, database_url, monkeypatch, tmp_path, reviewed_rules_dir
):
    body = (
        b"number,issued,work,units\n"
        b"B-100,2020-04-01,New residential,3\n"
        b"B-101,2020-10-01,New residential,2\n"
        b"B-102,2020-10-04,Renovation,99\n"
    )
    bucket = "permits-phase8-test-" + sha256(body).hexdigest()[:16]
    monkeypatch.setenv("DATABASE_URL", database_url)
    monkeypatch.setenv("S3_BUCKET", bucket)
    monkeypatch.setenv("BACKFILL_AS_OF", "2020-12-31")
    settings = load_settings()
    with closing(create_s3_client(settings)) as s3:
        try:
            s3.create_bucket(Bucket=bucket)
        except s3.exceptions.BucketAlreadyOwnedByYou:
            pass
        stored = RawStore(s3, bucket).put(BytesIO(body), content_type="text/csv")

    mapping = {
        "format": "csv",
        "task_kinds": ["file"],
        "request_params": {},
        "permit_id_field": "number",
        "issued_date_field": "issued",
        "number_gaps": {
            "applicable": True,
            "field": "number",
            "pattern": "^B-([0-9]+)$",
        },
        "bps_benchmark": {
            "applicable": True,
            "type_field": "work",
            "new_residential_values": ["New residential"],
            "housing_units_field": "units",
            "scope": "complete_place",
            "scope_reason": "The synthetic file contains all permits in the test place.",
        },
    }
    db.execute(
        "UPDATE issuers SET level='federal', population=100 WHERE issuer_id='city'"
    )
    db.execute("INSERT INTO permit_types VALUES ('building','trade','Building','Test')")
    db.execute("INSERT INTO cells(issuer_id,permit_type) VALUES ('city','building')")
    db.execute("INSERT INTO source_cells VALUES ('portal','city','building')")
    db.execute("INSERT INTO issuer_bps VALUES ('city',%s)", ("1" * 64,))
    db.execute(
        "UPDATE sources SET config=%s,platform='bulk_file',date_from='2020-01-01',"
        "date_to='2020-12-31' WHERE source_id='portal'",
        (Jsonb({"tier2": mapping}),),
    )
    (task_id,) = db.execute(
        "INSERT INTO tasks(source_id,kind,params,params_hash,host,status,saved_count,finished_at) "
        "VALUES ('portal','file','{}','fixture','fixture.test','done',3,now()) RETURNING task_id"
    ).fetchone()
    db.execute(
        "INSERT INTO fetch_staging(fetch_id,origin,task_id,task_kind,source_id,issuer_id,"
        "status_code,content_type,bytes,sha256,s3_key,fetched_at) VALUES "
        "(%s,'crawler',%s,'file','portal','city',200,'text/csv',%s,%s,%s,now())",
        (uuid4(), task_id, len(body), stored.sha256, stored.s3_key),
    )
    db.commit()
    seed = tmp_path / "annual.csv"
    seed.write_text("issuer_id,year,housing_units\ncity,2020,5\n")
    review = tmp_path / "review.yaml"
    review.write_text(
        "backfill_as_of: 2020-12-31\n"
        "coverage:\n"
        "  publication: {published_by: Fixture, location: fixture/report}\n"
        "  federal_online_scope: {reviewed_by: Fixture, evidence: fixture/scope, note: All places reviewed}\n"
        "  target_misses:\n"
        "    - {metric: precision, reviewed_by: Fixture, reason: Only one source exists, evidence: fixture/sources}\n"
    )

    def run(*args, expected=0):
        result = CliRunner().invoke(app, args, catch_exceptions=False)
        assert result.exit_code == expected, result.output
        return result.stdout

    run("commit", "--once")
    run("checks", "run", "--tier", "1")
    checks_args = ("checks", "run", "--tier", "2", "--bps-seed", str(seed))
    result = json.loads(run(*checks_args))
    checks = {check["name"]: check for check in result["checks"]}
    assert checks["number_gaps"]["details"]["missing_numbers"] == 0
    assert (
        checks["bps_benchmark"]["details"]["comparisons"][0]["observed_housing_units"]
        == 5
    )
    assert all(check["passed"] for check in checks.values())
    assert "Missing objects: 0. Orphans: 0." in run("reconcile", "--publish")
    report = tmp_path / "signoff.md"
    report_args = (
        "report",
        "signoff",
        "--review",
        str(review),
        "--rules-dir",
        str(reviewed_rules_dir),
        "--output",
        str(report),
    )
    run(*report_args)
    assert "READY FOR OWNER REVIEW" in report.read_text()

    seed.write_text("issuer_id,year,housing_units\ncity,2020,10\n")
    failed = json.loads(run(*checks_args, expected=1))
    benchmark = next(c for c in failed["checks"] if c["name"] == "bps_benchmark")
    assert not benchmark["passed"]
    assert {r["permit_id"] for r in benchmark["details"]["review_sample"]} == {
        "B-100",
        "B-101",
    }
    run(*report_args, expected=1)
    markdown = report.read_text()
    assert "BLOCKED" in markdown and "bps_benchmark" in markdown
