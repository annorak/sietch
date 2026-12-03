import hashlib
import json
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import yaml

from permits.core.config import Settings
from permits.storage.client import create_s3_client
from permits.storage.raw import RawStore

pytest_plugins = ("test_migrations",)


def test_draft_all_available_history_without_guessing_a_start(
    db, database_url, monkeypatch
):
    from typer.testing import CliRunner

    from permits.cli import app

    db.execute("UPDATE issuers SET state_code='CA' WHERE issuer_id='city'")
    db.execute("INSERT INTO cells (issuer_id,permit_type) VALUES ('city','test_type')")
    db.commit()
    monkeypatch.setenv("DATABASE_URL", database_url)
    command = [
        "requests",
        "new",
        "--issuer",
        "city",
        "--types",
        "test_type",
        "--all-history",
    ]
    runner = CliRunner()
    conflict = runner.invoke(app, [*command, "--from", "2020-01-01"])
    assert conflict.exit_code != 0
    draft = runner.invoke(app, command)
    assert draft.exit_code == 0, draft.output
    assert "earliest available record" in draft.output
    request_id, start, status = db.execute(
        "SELECT request_id,date_from,status FROM records_requests"
    ).fetchone()
    assert (start, status) == (None, "draft")
    rebuilt = runner.invoke(app, ["requests", "new", "--request", str(request_id)])
    assert rebuilt.exit_code == 0 and "earliest available record" in rebuilt.output


def test_review_file_receive_close_with_installed_cli(
    db, database_url, tmp_path, monkeypatch, raw_fixture_bucket
):
    """Drive the shipped CLI against isolated test data in Postgres and MinIO."""
    db.execute("UPDATE issuers SET state_code='CA' WHERE issuer_id='city'")
    db.execute(
        "INSERT INTO cells (issuer_id, permit_type) VALUES ('city', 'test_type')"
    )
    db.commit()
    law_file = tmp_path / "reviewed.yaml"
    law_file.write_text(
        yaml.safe_dump(
            {
                "CA": {
                    "statute_name": "Fixture Records Act",
                    "citation": "Fixture section 4",
                    "review_status": "reviewed",
                    "response_days": None,
                    "response_day_type": "none",
                    "appeal_path": "Fixture appeals office",
                    "residency_rule": "Fixture residency policy",
                    "fee_notes": "Fixture fee schedule",
                    "source_url": "https://example.test/fixture",
                }
            }
        )
    )
    monkeypatch.setenv("PERMITS_ENV", "local")
    monkeypatch.setenv("DATABASE_URL", database_url)
    monkeypatch.setenv("S3_BUCKET", raw_fixture_bucket)
    monkeypatch.setenv("S3_ENDPOINT", "http://127.0.0.1:9000")
    monkeypatch.setenv("ICEBERG_CATALOG", "sql")
    monkeypatch.setenv("BACKFILL_AS_OF", "2026-11-30")

    def command(*args, success=True):
        result = subprocess.run(
            [
                str(Path(sys.executable).with_name("permits")),
                "requests",
                *map(str, args),
            ],
            capture_output=True,
            check=False,
            text=True,
            timeout=30,
        )
        assert (result.returncode == 0) == success, (result.stdout, result.stderr)
        return result

    draft = command(
        "new",
        "--issuer",
        "city",
        "--types",
        "test_type",
        "--from",
        "2000-01-01",
        "--requester",
        "Fixture Coordinator",
        "--laws",
        law_file,
    )
    request_id = int(draft.stderr.strip().removeprefix("Request "))
    assert "Fixture Records Act" in draft.stdout and "2026-11-30" in draft.stdout
    letter = tmp_path / "reviewed.txt"
    letter.write_bytes(
        (draft.stdout + "Reviewed and signed.\n").replace("\n", "\r\n").encode()
    )
    info = json.loads(
        command(
            "file",
            request_id,
            "--channel",
            "email",
            "--letter",
            letter,
            "--filed-at",
            "2026-02-06",
            "--tracking",
            "fixture-1",
            "--laws",
            law_file,
        ).stdout
    )
    assert info["letter_sha256"] == hashlib.sha256(letter.read_bytes()).hexdigest()
    assert db.execute("SELECT requester FROM records_requests").fetchone() == (
        "Fixture Coordinator",
    )
    assert info["due_at"] is None and info["next_followup_at"] == "2026-02-20"
    assert json.loads(command("due", "--as-of", "2026-02-19").stdout) == []
    assert [
        r["request_id"]
        for r in json.loads(command("due", "--as-of", "2026-02-20").stdout)
    ] == [request_id]
    assert (
        "fixture-1"
        in command("new", "--request", request_id, "--template", "follow_up").stdout
    )

    command("update", request_id, "--fee-paid", "100")
    rejected = command("update", request_id, "--fee-paid", "100.01", success=False)
    assert "approv" in rejected.stderr.lower()
    assert (
        str(db.execute("SELECT fee_paid_usd FROM records_requests").fetchone()[0])
        == "100.00"
    )
    command(
        "update", request_id, "--fee-paid", "100.01", "--approved-by", "Fixture Owner"
    )

    reply = tmp_path / "response.eml"
    reply.write_bytes(b"Subject: Synthetic records\r\n\r\nAttached\r\n")
    export = tmp_path / "response.csv"
    export.write_bytes(b"permit,year\r\nsynthetic,2000\r\n")
    command(
        "ingest",
        request_id,
        "--file",
        reply,
        "--partial",
        "--note",
        "Agency will send the export",
    )
    assert db.execute("SELECT status FROM cells").fetchone() == ("partial",)
    command(
        "ingest", request_id, "--file", export, "--note", "All requested years received"
    )
    command("update", request_id, "--status", "closed", "--note", "All files verified")
    closed = json.loads(
        command("list", "--issuer", "city", "--status", "closed").stdout
    )
    assert len(closed) == 1 and closed[0]["next_followup_at"] is None
    assert db.execute("SELECT status FROM cells").fetchone() == ("received",)
    staged = db.execute(
        "SELECT sha256, origin, issuer_id, operator, note FROM fetch_staging WHERE request_id=%s",
        (request_id,),
    ).fetchall()
    assert len(staged) == 3 and all(
        issuer == "city" and actor and note for _, _, issuer, actor, note in staged
    )
    assert {digest for digest, origin, *_ in staged if origin == "records_request"} >= {
        hashlib.sha256(path.read_bytes()).hexdigest() for path in (reply, export)
    }
    with closing(create_s3_client(Settings(_env_file=None))) as client:
        raw = RawStore(client, raw_fixture_bucket)
        assert {raw.read(digest) for digest, *_ in staged} == {
            path.read_bytes() for path in (letter, reply, export)
        }
