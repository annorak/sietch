"""Replay runs validators against archived bodies and never falls through to HTTP."""

from dataclasses import replace
from datetime import UTC, datetime
from hashlib import sha256
from uuid import uuid4

import pytest

from permits.core.models import FetchRecord
from permits.fetch.errors import BlockedError, ShapeError
from permits.fetch.replay import ReplayFetcher


def record(**changes):
    values = {
        "fetch_id": uuid4(),
        "origin": "crawler",
        "task_id": 1,
        "task_kind": "file",
        "task_params": {},
        "source_id": "source",
        "issuer_id": "city",
        "request_id": None,
        "url": "https://data.test/permits.csv",
        "final_url": "https://data.test/permits.csv",
        "method": "GET",
        "request_params": None,
        "status_code": 200,
        "response_headers": {"content-type": "text/csv"},
        "content_type": "text/csv",
        "bytes": 20,
        "sha256": sha256(b"id,type\n1,building\n").hexdigest(),
        "s3_key": "raw/key",
        "fetched_at": datetime.now(UTC),
        "connector": "bulk_file",
        "connector_version": "1",
        "operator": None,
        "note": None,
        "batch_id": None,
    }
    return FetchRecord(**(values | changes))


def test_replay_validates_saved_file_without_writes():
    row = record()
    reads = []

    def read(digest):
        reads.append(digest)
        return b"id,type\n1,building\n"

    fetch = ReplayFetcher([row], read)
    try:
        fetch.download_file(row.url, file_format="csv")
        assert reads == [row.sha256]
    finally:
        fetch.close()


def test_replay_missing_request_fails_without_network_fallback():
    fetch = ReplayFetcher([], lambda digest: pytest.fail("Unexpected raw read"))
    with pytest.raises(ShapeError, match="No archived response"):
        fetch.get("https://unrecorded.test")
    fetch.close()


def test_replay_checks_challenge_header_in_archived_headers():
    row = record(response_headers={"CF-Mitigated": "challenge", "X-Publisher": "Café"})
    fetch = ReplayFetcher([row], lambda digest: b"id,type\n1,building\n")
    try:
        with pytest.raises(BlockedError) as error:
            fetch.download_file(row.url, file_format="csv")
        assert error.value.reason == "captcha"
    finally:
        fetch.close()


def test_replay_matches_method_and_parameters():
    row = record(method="POST", request_params={"page": 2})
    fetch = ReplayFetcher([row], lambda digest: b"id,type\n1,building\n")
    with pytest.raises(ShapeError, match="No archived response"):
        fetch.get(row.url, params={"page": 2})
    with pytest.raises(ShapeError, match="No archived response"):
        fetch.post(row.url, data={"page": 3})
    assert fetch.post(row.url, data={"page": 2}).body.read().startswith(b"id,type")
    fetch.close()


def test_replay_rejects_saved_fake_success():
    row = record(content_type="text/html")
    fetch = ReplayFetcher(
        [row], lambda digest: b"<html><form><input type='password'></form></html>"
    )
    with pytest.raises(Exception, match="(?i)login|password|html"):
        fetch.download_file(row.url, file_format="csv")
    fetch.close()


def test_replay_consumes_duplicate_requests_in_saved_order():
    first = record()
    second = replace(first, fetch_id=uuid4(), sha256="second")
    fetched = []
    fetch = ReplayFetcher(
        [first, second],
        lambda digest: fetched.append(digest) or b"id,type\n1,building\n",
    )
    fetch.get(first.url)
    fetch.get(first.url)
    assert set(fetched) == {first.sha256, "second"}
    with pytest.raises(ShapeError, match="No archived response"):
        fetch.get(first.url)
    fetch.close()


def test_raw_archive_reads_stream_and_verifies_content_address():
    from io import BytesIO
    from types import SimpleNamespace

    from permits.fetch.replay import read_raw_body

    body = b"id,type\n1,building\n"
    stream = BytesIO(body)
    digest = sha256(body).hexdigest()
    calls = []

    def get_object(**kwargs):
        calls.append(kwargs)
        return {"Body": stream}

    client = SimpleNamespace(get_object=get_object)
    with read_raw_body(client, "bucket", digest) as saved:
        assert saved.read() == body
    assert stream.closed
    assert calls == [{"Bucket": "bucket", "Key": f"raw/sha256/{digest[:2]}/{digest}"}]


def test_raw_archive_rejects_corrupt_bytes():
    from io import BytesIO
    from types import SimpleNamespace

    from permits.fetch.replay import read_raw_body

    stream = BytesIO(b"corrupt")
    client = SimpleNamespace(get_object=lambda **kwargs: {"Body": stream})
    with pytest.raises(ValueError, match="does not match SHA-256"):
        read_raw_body(client, "bucket", "a" * 64)
    assert stream.closed


def test_staging_only_replay_does_not_initialize_absent_sql_catalog(monkeypatch):
    from dataclasses import asdict
    from unittest.mock import MagicMock

    from permits.cli.fetches import read_fetches
    from permits.core.config import Settings

    row = record()
    db = MagicMock()
    db.cursor.return_value.__enter__.return_value.execute.return_value.fetchall.return_value = [
        asdict(row)
    ]
    db.execute.return_value.fetchone.return_value = (None,)
    monkeypatch.setattr(
        "permits.iceberg.catalog.load_iceberg_catalog",
        lambda *args, **kwargs: pytest.fail("Absent catalog must not be initialized"),
    )
    assert read_fetches(db, Settings(), task=row.task_id) == [row]
    db.execute.assert_called_once_with("SELECT to_regclass('iceberg_tables')")


def test_committed_replay_merges_manifest_and_staging_by_fetch_id(monkeypatch):
    import json
    from dataclasses import asdict
    from unittest.mock import MagicMock

    from permits.cli.fetches import read_fetches
    from permits.core.config import Settings

    staged = record()
    committed = replace(staged, fetch_id=uuid4(), batch_id=uuid4())
    archived = asdict(committed)
    for name in ("task_params", "request_params", "response_headers"):
        if archived[name] is not None:
            archived[name] = json.dumps(archived[name])
    archived["fetch_id"] = str(committed.fetch_id)
    archived["batch_id"] = str(committed.batch_id)
    catalog = MagicMock()
    batch = MagicMock()
    batch.to_pylist.return_value = [archived]
    catalog.load_table.return_value.scan.return_value.to_arrow_batch_reader.return_value.__enter__.return_value = [
        batch
    ]
    opened = MagicMock()
    opened.__enter__.return_value = catalog
    load_catalog = MagicMock(return_value=opened)
    monkeypatch.setattr("permits.iceberg.catalog.load_iceberg_catalog", load_catalog)
    db = MagicMock()
    db.cursor.return_value.__enter__.return_value.execute.return_value.fetchall.return_value = [
        asdict(staged)
    ]
    db.execute.return_value.fetchone.return_value = ("iceberg_tables",)
    settings = Settings()
    assert {row.fetch_id for row in read_fetches(db, settings, task=1)} == {
        staged.fetch_id,
        committed.fetch_id,
    }
    load_catalog.assert_called_once_with(settings, initialize=False)


def test_fetches_limit_returns_latest_across_staging_and_unordered_manifest(
    monkeypatch,
):
    import json
    from dataclasses import asdict
    from datetime import timedelta
    from unittest.mock import MagicMock

    from permits.cli.fetches import read_fetches
    from permits.core.config import Settings

    oldest = record()
    middle = replace(
        oldest, fetch_id=uuid4(), fetched_at=oldest.fetched_at + timedelta(seconds=1)
    )
    latest = replace(
        oldest, fetch_id=uuid4(), fetched_at=oldest.fetched_at + timedelta(seconds=2)
    )
    committed = []
    for row in (oldest, latest, middle):
        archived = asdict(row)
        for field in ("task_params", "request_params", "response_headers"):
            if archived[field] is not None:
                archived[field] = json.dumps(archived[field])
        committed.append(archived)
    batches = []
    for row in committed:
        batch = MagicMock()
        batch.to_pylist.return_value = [row]
        batches.append(batch)
    catalog = MagicMock()
    scan = catalog.load_table.return_value.scan
    scan.return_value.to_arrow_batch_reader.return_value.__enter__.return_value = (
        batches
    )
    opened = MagicMock()
    opened.__enter__.return_value = catalog
    monkeypatch.setattr(
        "permits.iceberg.catalog.load_iceberg_catalog", lambda *args, **kwargs: opened
    )
    db = MagicMock()
    db.cursor.return_value.__enter__.return_value.execute.return_value.fetchall.return_value = [
        asdict(latest),
        asdict(middle),
    ]
    db.execute.return_value.fetchone.return_value = ("iceberg_tables",)
    rows = read_fetches(db, Settings(), source="source", limit=2)
    assert [row.fetch_id for row in rows] == [latest.fetch_id, middle.fetch_id]
    assert "limit" not in scan.call_args.kwargs
