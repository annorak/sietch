from datetime import date
from hashlib import sha256

from typer.testing import CliRunner

from permits.cli import app

pytest_plugins = ("test_migrations",)


def test_manual_ingest_associates_only_the_supplied_cell(
    db, database_url, monkeypatch, tmp_path, raw_fixture_bucket
):
    monkeypatch.setenv("PERMITS_ENV", "local")
    monkeypatch.setenv("DATABASE_URL", database_url)
    monkeypatch.setenv("S3_BUCKET", raw_fixture_bucket)
    monkeypatch.setenv("S3_ENDPOINT", "http://127.0.0.1:9000")
    seed = tmp_path / "received.pdf"
    seed.write_bytes(b"%PDF-1.4\nsynthetic records fixture\n")
    digest = sha256(seed.read_bytes()).hexdigest()
    db.execute(
        "INSERT INTO cells (issuer_id, permit_type, covered_from, covered_to) "
        "VALUES ('city', 'test_type', '2022-01-01', '2022-06-30')"
    )
    (request_id,) = db.execute(
        "INSERT INTO records_requests (issuer_id, permit_types) "
        "VALUES ('city', ARRAY['test_type']) RETURNING request_id"
    ).fetchone()
    db.commit()
    runner = CliRunner()

    def ingest(*args):
        return runner.invoke(
            app,
            [
                "manual",
                "ingest",
                "--file",
                str(seed),
                "--operator",
                "Fixture Operator",
                "--how",
                "Synthetic response",
                *args,
            ],
        )

    for flags in (["--issuer", "city"], ["--permit-type", "test_type"]):
        result = ingest(*flags)
        assert result.exit_code == 0, result.output
        assert result.stdout.strip() == digest
        assert db.execute("SELECT covered_from, covered_to FROM cells").fetchone() == (
            date(2022, 1, 1),
            date(2022, 6, 30),
        )
    result = ingest(
        "--issuer",
        "city",
        "--permit-type",
        "test_type",
        "--request",
        str(request_id),
        "--covers-from",
        "2022-06-01",
        "--covers-to",
        "2023-01-01",
    )
    assert result.exit_code == 0, result.output
    assert result.stdout.strip() == digest
    assert db.execute(
        "SELECT status, covered_from, covered_to FROM cells"
    ).fetchone() == ("expected", date(2022, 1, 1), date(2023, 1, 1))
    assert db.execute(
        "SELECT issuer_id, request_id, operator, note, sha256 FROM fetch_staging "
        "WHERE origin = 'records_request'"
    ).fetchone() == (
        "city",
        request_id,
        "Fixture Operator",
        "Synthetic response",
        digest,
    )
    invalid = ingest(
        "--issuer",
        "city",
        "--permit-type",
        "test_type",
        "--request",
        str(request_id + 1),
    )
    assert invalid.exit_code != 0
    assert db.execute("SELECT count(*) FROM fetch_staging").fetchone() == (3,)
