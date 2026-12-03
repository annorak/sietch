import gzip
from base64 import b64encode
from contextlib import closing
from dataclasses import replace
from hashlib import sha256
from io import BytesIO
from uuid import uuid4

import httpx
import pytest
from botocore.exceptions import ClientError
from botocore.stub import ANY, Stubber

from permits.cli.doctor import create_s3_client
from permits.core.config import Settings
from permits.db.hosts import Hosts
from permits.db.queue import Queue
from permits.fetch.fetcher import open_fetcher
from permits.storage.raw import RawObject, RawStore
from permits.storage.staging import Staging

pytest_plugins = ("test_migrations",)

URL = "https://example.test/download"


@pytest.fixture
def s3_client():
    settings = Settings(
        permits_env="local", s3_endpoint="http://127.0.0.1:9000", _env_file=None
    )
    with closing(create_s3_client(settings)) as client:
        yield client


@pytest.fixture
def minio(s3_client, raw_fixture_bucket):
    return s3_client, raw_fixture_bucket


def test_conditional_put_includes_the_sha256_checksum(s3_client):
    client, bucket = s3_client, "stubbed-bucket"
    body = b"one permit\n"
    digest = sha256(body)
    key = f"raw/sha256/{digest.hexdigest()[:2]}/{digest.hexdigest()}"
    params = {
        "Bucket": bucket,
        "Key": key,
        "Body": ANY,
        "ChecksumSHA256": b64encode(digest.digest()).decode("ascii"),
        "IfNoneMatch": "*",
        "ContentType": "text/plain",
    }
    with Stubber(client) as s3:
        s3.add_response("put_object", {}, params)
        s3.add_client_error(
            "put_object",
            "PreconditionFailed",
            http_status_code=412,
            expected_params=params,
        )
        s3.add_client_error(
            "put_object", "AccessDenied", http_status_code=403, expected_params=params
        )
        store = RawStore(client, bucket)
        for _ in range(2):
            assert store.put(BytesIO(body), content_type="text/plain") == RawObject(
                digest.hexdigest(), key, len(body)
            )
        with pytest.raises(ClientError, match="AccessDenied"):
            store.put(BytesIO(body), content_type="text/plain")
        s3.assert_no_pending_responses()


def test_read_seed_rejects_forged_address_and_corrupt_body(s3_client):
    client, bucket = s3_client, "stubbed-bucket"
    store = RawStore(client, bucket)
    digest = sha256(b"expected").hexdigest()
    with Stubber(client) as s3:
        with pytest.raises(ValueError, match="64-digit"):
            store.read("../other-key")
        stream = BytesIO(b"unexpected")
        s3.add_response(
            "get_object",
            {"Body": stream},
            {"Bucket": bucket, "Key": f"raw/sha256/{digest[:2]}/{digest}"},
        )
        with pytest.raises(ValueError, match="does not match"):
            store.read(digest)
        assert stream.closed
        s3.assert_no_pending_responses()


@pytest.fixture
def task(db):
    db.execute("INSERT INTO hosts (host, min_interval_ms) VALUES ('example.test', 0)")
    db.execute(
        "INSERT INTO tasks (source_id, kind, params, params_hash, host) "
        """VALUES ('portal', 'file', '{"year":2023}', 'year-2023', 'example.test')"""
    )
    db.commit()
    db.autocommit = True
    claimed = Queue(db, max_claim_seconds=600).claim("http", "storage-test")
    assert claimed is not None
    return claimed


def test_duplicate_downloads_share_one_object_and_stage_both_fetches(
    minio, db, task, respx_mock
):
    client, bucket = minio
    body = f"permit,year\n{uuid4()},2023\n".encode()
    digest = sha256(body)
    key = f"raw/sha256/{digest.hexdigest()[:2]}/{digest.hexdigest()}"
    assert client.list_objects_v2(Bucket=bucket, Prefix=key)["KeyCount"] == 0
    route = respx_mock.get(URL, params={"page": "1"})
    compressed = gzip.compress(body)

    async def gzip_stream():
        yield compressed[:-8]
        yield compressed[-8:]

    route.side_effect = [
        httpx.Response(
            200,
            headers={"Content-Encoding": "gzip", "Content-Type": content_type},
            content=gzip_stream(),
        )
        for content_type in ("text/csv", "text/plain")
    ]
    with (
        Hosts(db).sending() as hosts,
        open_fetcher(task, "v1", hosts, RawStore(client, bucket), Staging(db)) as fetch,
    ):
        first = fetch.get(URL, params={"page": "1"})
        second = fetch.get(URL, params={"page": "1"})
        assert first.fetch_id != second.fetch_id
        assert first.body.read() == second.body.read() == body
        assert first.s3_key == second.s3_key == key

    assert [
        obj["Key"]
        for obj in client.list_objects_v2(Bucket=bucket, Prefix=key)["Contents"]
    ] == [key]
    stored = client.get_object(Bucket=bucket, Key=key)
    with stored["Body"] as stream:
        assert stream.read() == body
    assert stored["ContentType"] == "text/csv"
    for fetched, content_type in ((first, "text/csv"), (second, "text/plain")):
        assert db.execute(
            """SELECT origin, task_id, task_kind, task_params, source_id, issuer_id,
                      connector, connector_version, method, final_url, request_params,
                      status_code, content_type, response_headers->>'content-type',
                      bytes, sha256, s3_key, fetched_at IS NOT NULL, batch_id
               FROM fetch_staging WHERE fetch_id = %s""",
            (fetched.fetch_id,),
        ).fetchone() == (
            "crawler",
            task.task_id,
            "file",
            {"year": 2023},
            "portal",
            "city",
            "socrata",
            "v1",
            "GET",
            f"{URL}?page=1",
            {"page": "1"},
            200,
            content_type,
            content_type,
            len(body),
            digest.hexdigest(),
            key,
            True,
            None,
        )
    assert db.execute("SELECT count(*) FROM fetch_staging").fetchone() == (2,)


def test_crash_after_upload_leaves_an_orphan(minio, db, task, respx_mock, monkeypatch):
    client, bucket = minio
    body = b"simulated interrupted fetch " + uuid4().bytes
    digest = sha256(body).hexdigest()
    key = f"raw/sha256/{digest[:2]}/{digest}"
    respx_mock.get(URL).respond(200, content=body)
    staging = Staging(db)

    def crash_before_insert(record):
        raise SystemExit("worker interrupted")

    monkeypatch.setattr(staging, "insert", crash_before_insert)
    with (
        Hosts(db).sending() as hosts,
        open_fetcher(task, "v1", hosts, RawStore(client, bucket), staging) as fetch,
        pytest.raises(SystemExit, match="worker interrupted"),
    ):
        fetch.get(URL)

    with client.get_object(Bucket=bucket, Key=key)["Body"] as stream:
        assert stream.read() == body
    assert db.execute("SELECT count(*) FROM fetch_staging").fetchone() == (0,)


def test_failed_upload_creates_no_staging_row(minio, db, task, respx_mock):
    client, _ = minio
    respx_mock.get(URL).respond(200, content=b"unstored permit")
    raw = RawStore(client, f"absent-{uuid4().hex}")
    with (
        Hosts(db).sending() as hosts,
        open_fetcher(task, "v1", hosts, raw, Staging(db)) as fetch,
        pytest.raises(ClientError, match="NoSuchBucket"),
    ):
        fetch.get(URL)
    assert db.execute("SELECT count(*) FROM fetch_staging").fetchone() == (0,)


def test_bulk_validators_survive_commit_and_a_new_fetcher(minio, db, task, respx_mock):
    client, bucket = minio
    task = replace(task, source=replace(task.source, platform="bulk_file"))
    body = f"permit,year\n{uuid4()},2020\n".encode()
    route = respx_mock.get(URL)
    route.side_effect = [
        httpx.Response(
            200,
            content=body,
            headers={
                "ETag": '"rev1"',
                "Last-Modified": "Thu, 01 Jan 2026 12:00:00 GMT",
            },
        ),
        httpx.Response(304),
        httpx.Response(200, content=body),
        httpx.Response(200, content=body),
    ]
    staging = Staging(db)
    for attempt in range(4):
        with (
            Hosts(db).sending() as hosts,
            open_fetcher(
                task, "v1", hosts, RawStore(client, bucket), Staging(db)
            ) as fetch,
        ):
            fetch.download_file(URL, file_format="csv")
        headers = route.calls.last.request.headers
        if attempt in (1, 2):
            assert headers["If-None-Match"] == '"rev1"'
            assert headers["If-Modified-Since"] == "Thu, 01 Jan 2026 12:00:00 GMT"
        else:
            assert "If-None-Match" not in headers and "If-Modified-Since" not in headers
        batch = staging.claim_batch(10)
        if attempt == 1:
            assert batch is None
        else:
            assert len(staging.read_batch(batch)) == 1
            staging.delete_batch(batch)
    assert staging.file_validators(task.source_id, URL, "zip", "v1") is None
    assert staging.file_validators(task.source_id, URL, "csv", "v2") is None
