"""Run the Phase 1 operator workflow against the local Postgres and MinIO services."""

import csv
import json
from hashlib import sha256
from pathlib import Path

import psycopg
from test_migrations import migrate
from typer.testing import CliRunner

from permits.cli import app

pytest_plugins = ("test_migrations",)


def test_seed_files_to_grouped_report(
    database_url, monkeypatch, tmp_path, raw_fixture_bucket
):
    migrate(database_url, "upgrade", "head")
    monkeypatch.setenv("PERMITS_ENV", "local")
    monkeypatch.setenv("DATABASE_URL", database_url)
    monkeypatch.setenv("S3_BUCKET", raw_fixture_bucket)
    monkeypatch.setenv("S3_ENDPOINT", "http://127.0.0.1:9000")
    runner = CliRunner()

    def permits(*args):
        result = runner.invoke(app, args)
        assert result.exit_code == 0, (result.output, result.exception)
        return result.stdout.strip()

    permits("load-taxonomy")
    permits("cells", "validate")
    seeds = Path(__file__).with_name("fixtures") / "seeds"
    exceptions = tmp_path / "exceptions" / "bps_unmatched.csv"
    for name, filename in (
        ("census-puf", "census-puf.csv"),
        ("bps", "bps.csv"),
        ("federal-inventory", "federal-inventory.csv"),
        ("tribes", "tribes.xml"),
    ):
        path = seeds / filename
        digest = permits(
            "manual", "ingest", "--file", str(path), "--how", "Phase 1 fixture"
        )
        assert digest == sha256(path.read_bytes()).hexdigest()
        options = ["--exceptions", str(exceptions)] if name == "bps" else []
        permits("issuers", "load", name, "--sha256", digest, *options)
    with exceptions.open(newline="") as stream:
        unresolved = list(csv.DictReader(stream))
    assert [row["name"] for row in unresolved] == ["Unmatched city"]
    permits("issuers", "load", "research")
    permits("cells", "generate")
    with psycopg.connect(database_url) as db:
        rows = db.execute(
            "SELECT i.name, c.permit_type FROM cells c JOIN issuers i USING (issuer_id) "
            "WHERE i.state_code = 'CA' AND i.level = 'local' ORDER BY c.permit_type"
        ).fetchall()
        assert rows == [
            ("CITY AND COUNTY OF SAN FRANCISCO", code)
            for code in ("building", "electrical", "mechanical", "plumbing")
        ]
        assert db.execute(
            "SELECT i.name, c.permit_type, c.status FROM cells c JOIN issuers i USING (issuer_id) "
            "WHERE i.level = 'local' AND i.state_code IN ('CT', 'OK') "
            "ORDER BY i.name, c.permit_type"
        ).fetchall() == [
            ("CITY OF TULSA", "building", "expected"),
            ("CITY OF TULSA", "demolition", "expected"),
            ("CITY OF TULSA", "electrical", "expected"),
            ("CITY OF TULSA", "mechanical", "expected"),
            ("CITY OF TULSA", "plumbing", "expected"),
            ("TOWN OF TOLLAND", "building", "expected"),
        ]
        before = db.execute(
            "SELECT * FROM cells ORDER BY issuer_id, permit_type"
        ).fetchall()
        permits("cells", "generate")
        assert (
            db.execute("SELECT * FROM cells ORDER BY issuer_id, permit_type").fetchall()
            == before
        )
    sample = json.loads(permits("cells", "sample", "--n", "100"))
    assert len(sample) == min(len(before), 100)
    report = permits("report", "cells", "--by", "level", "--by", "state")
    groups = json.loads(report)
    assert {"state": "CA", "level": "local", "count": 4, "status": "expected"} in groups
    federal_cells = {
        (row[0], row[1]) for row in before if row[0].startswith("us-federal-agency-")
    }
    assert {
        ("us-federal-agency-ferc-office-of-energy-projects", "hydropower_license"),
        ("us-federal-agency-fcc", "wireless_license"),
    } <= federal_cells
    assert {
        "state": "US",
        "level": "federal",
        "count": len(federal_cells),
        "status": "expected",
    } in groups
    assert any(row["level"] == "state" and row["state"] == "CA" for row in groups)
    assert sum(row["count"] for row in groups) == len(before)
    print(report)
