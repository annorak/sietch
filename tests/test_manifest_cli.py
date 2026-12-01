"""Exercise the installed commands with the Compose Postgres and MinIO services."""

import subprocess
import sys
from contextlib import closing
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from uuid import uuid4

from permits.cli.doctor import create_s3_client
from permits.core.config import load_settings
from permits.iceberg.catalog import load_iceberg_catalog
from permits.storage.raw import RawStore

pytest_plugins = ("test_migrations",)


def test_commit_and_reconcile_local_stack(db, database_url, monkeypatch):
    bucket = "permits-local-manifest-cli-test"
    for name, value in {
        "PERMITS_ENV": "local",
        "DATABASE_URL": database_url,
        "S3_BUCKET": bucket,
        "S3_ENDPOINT": "http://127.0.0.1:9000",
        "ICEBERG_CATALOG": "sql",
    }.items():
        monkeypatch.setenv(name, value)

    def permits(*args, expected_status=0):
        result = subprocess.run(
            [Path(sys.executable).with_name("permits"), *args],
            check=False,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert result.returncode == expected_status, result.stdout + result.stderr
        return result.stdout

    with closing(create_s3_client(load_settings())) as s3:
        try:
            s3.create_bucket(Bucket=bucket)
        except s3.exceptions.BucketAlreadyOwnedByYou:
            pass
        store = RawStore(s3, bucket)
        present = store.put(BytesIO(b"manifest CLI fixture"), content_type=None)
        orphan = store.put(BytesIO(b"manifest CLI orphan"), content_type=None)

    def stage(digest, key, size):
        db.execute(
            """INSERT INTO fetch_staging
               (fetch_id, origin, bytes, sha256, s3_key, fetched_at, operator, note)
               VALUES (%s, 'manual', %s, %s, %s, now(), 'fixture', 'CLI test')""",
            (uuid4(), size, digest, key),
        )
        db.commit()

    stage(present.sha256, present.s3_key, present.size)
    processes = [
        subprocess.Popen(
            [Path(sys.executable).with_name("permits"), "commit", "--once"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for _ in range(2)
    ]
    outputs = []
    try:
        for process in processes:
            stdout, stderr = process.communicate(timeout=60)
            assert process.returncode == 0, stdout + stderr
            outputs.append(stdout.strip())
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
            process.wait()
    assert sorted(outputs) == [
        "Finalized 0 staged fetches",
        "Finalized 1 staged fetch",
    ]
    with load_iceberg_catalog(load_settings(), initialize=False) as catalog:
        rows = catalog.load_table("raw.fetches").scan().to_arrow().to_pylist()
        assert len(rows) == 1
        assert rows[0]["sha256"] == present.sha256
    assert "Finalized 0 staged fetches" in permits("commit", "--once")
    healthy = permits("reconcile")
    assert f"orphan {orphan.s3_key}" in healthy
    assert "Missing objects: 0. Orphans: 1." in healthy

    missing = sha256(b"deliberately absent").hexdigest()
    missing_key = f"raw/sha256/{missing[:2]}/{missing}"
    stage(missing, missing_key, len(b"deliberately absent"))
    permits("commit", "--once")
    report = permits("reconcile", expected_status=1)
    assert f"missing {missing_key}" in report
    assert f"orphan {orphan.s3_key}" in report
    assert "Missing objects: 1. Orphans: 1." in report
