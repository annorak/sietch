import gzip
from base64 import b64encode
from concurrent.futures import CancelledError
from contextlib import closing
from dataclasses import replace
from hashlib import sha256
from io import BytesIO
from unittest.mock import Mock
from uuid import uuid4

import httpx
import pytest
from botocore.exceptions import ClientError, EndpointConnectionError, HTTPClientError
from botocore.stub import ANY, Stubber
from structlog.testing import capture_logs

from permits.cli.doctor import create_s3_client
from permits.core.config import Settings
from permits.db.hosts import Hosts
from permits.db.queue import Queue
from permits.fetch.fetcher import open_fetcher
from permits.storage import raw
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


@pytest.mark.parametrize("status", [None, 412, 409])
def test_large_upload_streams_parts_and_restarts_on_conflict(monkeypatch, status):
    monkeypatch.setattr(raw, "MULTIPART_PART_BYTES", 8)
    monkeypatch.setattr(raw, "MULTIPART_THRESHOLD_BYTES", 8)
    monkeypatch.setattr(raw, "sleep", lambda seconds: None)
    data = b"abcdefghijklmnopq"
    client = Mock()
    client.create_multipart_upload.side_effect = [
        {"UploadId": "first"},
        {"UploadId": "retry"},
    ]
    client.upload_part.return_value = {"ETag": "etag"}
    if status:
        error = ClientError(
            {
                "Error": {"Code": "ConditionalRequestConflict"},
                "ResponseMetadata": {"HTTPStatusCode": status},
            },
            "CompleteMultipartUpload",
        )
        client.complete_multipart_upload.side_effect = [error, {}]
    stream = BytesIO(data)
    result = RawStore(client, "bucket").put(stream, content_type="text/plain")
    assert result == RawObject(
        sha256(data).hexdigest(), raw.raw_key(sha256(data).hexdigest()), len(data)
    )
    assert stream.tell() == 0
    client.put_object.assert_not_called()
    uploads = client.upload_part.call_args_list
    assert [call.kwargs["Body"] for call in uploads[:3]] == [
        data[:8],
        data[8:16],
        data[16:],
    ]
    assert all(
        call.kwargs["IfNoneMatch"] == "*"
        for call in client.complete_multipart_upload.call_args_list
    )
    if status:
        client.abort_multipart_upload.assert_called_once_with(
            Bucket="bucket", Key=result.s3_key, UploadId="first"
        )
    else:
        client.abort_multipart_upload.assert_not_called()
    if status == 409:
        assert [call.kwargs["Body"] for call in uploads[3:]] == [
            data[:8],
            data[8:16],
            data[16:],
        ]
        assert all(call.kwargs["UploadId"] == "retry" for call in uploads[3:])


@pytest.mark.parametrize("multipart", [False, True])
@pytest.mark.parametrize("code", ["ConditionalRequestConflict", "409"])
def test_conditional_conflicts_stop_after_five_attempts(monkeypatch, multipart, code):
    monkeypatch.setattr(raw, "MULTIPART_THRESHOLD_BYTES", 1 if multipart else 1024)
    monkeypatch.setattr(raw, "sleep", lambda seconds: None)
    client = Mock()
    client.create_multipart_upload.return_value = {"UploadId": "upload"}
    client.upload_part.return_value = {"ETag": "etag"}
    operation = client.complete_multipart_upload if multipart else client.put_object
    operation.side_effect = ClientError(
        {
            "Error": {"Code": code},
            "ResponseMetadata": {"HTTPStatusCode": 409},
        },
        "CompleteMultipartUpload" if multipart else "PutObject",
    )
    body = BytesIO(b"permit")
    with pytest.raises(ClientError, match=code):
        RawStore(client, "bucket").put(body, content_type=None)
    assert operation.call_count == 5
    assert body.tell() == 0
    assert client.abort_multipart_upload.call_count == (5 if multipart else 0)


def test_multipart_part_failure_aborts_without_completing(monkeypatch):
    monkeypatch.setattr(raw, "MULTIPART_THRESHOLD_BYTES", 1)
    client = Mock()
    client.create_multipart_upload.return_value = {"UploadId": "upload"}
    client.upload_part.side_effect = OSError("connection lost")
    body = BytesIO(b"permit")
    with pytest.raises(OSError, match="connection lost"):
        RawStore(client, "bucket").put(body, content_type=None)
    client.complete_multipart_upload.assert_not_called()
    client.abort_multipart_upload.assert_called_once()
    assert body.tell() == 0


def test_small_put_conflict_rewinds_consumed_body(monkeypatch):
    monkeypatch.setattr(raw, "sleep", lambda seconds: None)
    client = Mock()
    seen = []

    def put(**params):
        seen.append(params["Body"].read())
        if len(seen) == 1:
            raise ClientError(
                {
                    "Error": {"Code": "ConditionalRequestConflict"},
                    "ResponseMetadata": {"HTTPStatusCode": 409},
                },
                "PutObject",
            )

    client.put_object.side_effect = put
    stream = BytesIO(b"unchanged permit")
    RawStore(client, "bucket").put(stream, content_type=None)
    assert seen == [b"unchanged permit", b"unchanged permit"]
    assert stream.tell() == 0


def test_multipart_checksums_and_completion_match_each_part(s3_client, monkeypatch):
    monkeypatch.setattr(raw, "MULTIPART_THRESHOLD_BYTES", 1)
    monkeypatch.setattr(raw, "MULTIPART_PART_BYTES", 8)
    data = b"abcdefghijklmnopq"
    digest = sha256(data).hexdigest()
    identity = {"Bucket": "bucket", "Key": raw.raw_key(digest)}
    parts = []
    with Stubber(s3_client) as stubber:
        stubber.add_response(
            "create_multipart_upload",
            {"UploadId": "upload"},
            {**identity, "ChecksumAlgorithm": "SHA256", "ContentType": "text/csv"},
        )
        for number, chunk in enumerate([data[:8], data[8:16], data[16:]], 1):
            checksum = b64encode(sha256(chunk).digest()).decode("ascii")
            stubber.add_response(
                "upload_part",
                {"ETag": f"etag{number}"},
                {
                    **identity,
                    "UploadId": "upload",
                    "PartNumber": number,
                    "Body": chunk,
                    "ChecksumSHA256": checksum,
                },
            )
            parts.append(
                {
                    "PartNumber": number,
                    "ETag": f"etag{number}",
                    "ChecksumSHA256": checksum,
                }
            )
        stubber.add_response(
            "complete_multipart_upload",
            {},
            {
                **identity,
                "UploadId": "upload",
                "MultipartUpload": {"Parts": parts},
                "IfNoneMatch": "*",
            },
        )
        assert RawStore(s3_client, "bucket").put(
            BytesIO(data), content_type="text/csv"
        ).size == len(data)
        stubber.assert_no_pending_responses()


def test_lease_loss_aborts_multipart_before_sending_next_part(monkeypatch):
    monkeypatch.setattr(raw, "MULTIPART_THRESHOLD_BYTES", 1)
    monkeypatch.setattr(raw, "MULTIPART_PART_BYTES", 8)
    client = Mock()
    client.create_multipart_upload.return_value = {"UploadId": "upload"}
    client.upload_part.return_value = {"ETag": "etag"}

    def check_active():
        if client.upload_part.call_count:
            raise CancelledError("lease lost")

    stream = BytesIO(b"abcdefghijklmnopq")
    with pytest.raises(CancelledError, match="lease lost"):
        RawStore(client, "bucket").put(
            stream, content_type=None, check_active=check_active
        )
    client.upload_part.assert_called_once()
    client.complete_multipart_upload.assert_not_called()
    client.abort_multipart_upload.assert_called_once()
    assert stream.tell() == 0


@pytest.mark.parametrize("stage", ["create", "part"])
def test_precondition_failure_before_completion_is_not_stored(monkeypatch, stage):
    monkeypatch.setattr(raw, "MULTIPART_THRESHOLD_BYTES", 1)
    client = Mock()
    client.create_multipart_upload.return_value = {"UploadId": "upload"}
    operation = (
        client.create_multipart_upload if stage == "create" else client.upload_part
    )
    operation.side_effect = ClientError(
        {
            "Error": {"Code": "PreconditionFailed"},
            "ResponseMetadata": {"HTTPStatusCode": 412},
        },
        "CreateMultipartUpload" if stage == "create" else "UploadPart",
    )
    with pytest.raises(ClientError, match="PreconditionFailed"):
        RawStore(client, "bucket").put(BytesIO(b"permit"), content_type=None)
    client.complete_multipart_upload.assert_not_called()
    assert client.abort_multipart_upload.call_count == (0 if stage == "create" else 1)


@pytest.mark.parametrize("outcome", ["duplicate", "conflict", "cancelled"])
@pytest.mark.parametrize(
    "cleanup_error",
    [
        ClientError(
            {
                "Error": {"Code": "NoSuchUpload"},
                "ResponseMetadata": {"HTTPStatusCode": 404},
            },
            "AbortMultipartUpload",
        ),
        ClientError(
            {
                "Error": {"Code": "AccessDenied"},
                "ResponseMetadata": {"HTTPStatusCode": 403},
            },
            "AbortMultipartUpload",
        ),
        ClientError(
            {
                "Error": {"Code": "NoSuchUpload"},
                "ResponseMetadata": {"HTTPStatusCode": 403},
            },
            "AbortMultipartUpload",
        ),
        EndpointConnectionError(endpoint_url="http://127.0.0.1:9000"),
        HTTPClientError(error="connection lost"),
    ],
    ids=["missing", "denied", "missing_wrong_status", "connection", "http"],
)
def test_abort_failure_preserves_primary_outcome(monkeypatch, outcome, cleanup_error):
    monkeypatch.setattr(raw, "MULTIPART_THRESHOLD_BYTES", 1)
    monkeypatch.setattr(raw, "sleep", lambda seconds: None)
    client = Mock()
    client.create_multipart_upload.return_value = {"UploadId": "upload"}
    client.upload_part.return_value = {"ETag": "etag"}
    primary_error = (
        CancelledError("lease lost")
        if outcome == "cancelled"
        else ClientError(
            {
                "Error": {
                    "Code": "PreconditionFailed"
                    if outcome == "duplicate"
                    else "ConditionalRequestConflict"
                },
                "ResponseMetadata": {
                    "HTTPStatusCode": 412 if outcome == "duplicate" else 409
                },
            },
            "CompleteMultipartUpload",
        )
    )
    client.complete_multipart_upload.side_effect = [primary_error, {}]
    client.abort_multipart_upload.side_effect = cleanup_error
    stream = BytesIO(b"permit")

    def check_active():
        if outcome == "cancelled" and client.upload_part.call_count:
            raise primary_error

    with capture_logs() as logs:
        if outcome == "cancelled":
            with pytest.raises(CancelledError) as raised:
                RawStore(client, "bucket").put(
                    stream, content_type=None, check_active=check_active
                )
            assert raised.value is primary_error
        else:
            assert RawStore(client, "bucket").put(
                stream, content_type=None
            ) == RawObject(
                sha256(b"permit").hexdigest(),
                raw.raw_key(sha256(b"permit").hexdigest()),
                6,
            )
    client.abort_multipart_upload.assert_called_once()
    assert (
        client.complete_multipart_upload.call_count
        == {
            "conflict": 2,
            "duplicate": 1,
            "cancelled": 0,
        }[outcome]
    )
    assert stream.tell() == 0
    if (
        isinstance(cleanup_error, ClientError)
        and cleanup_error.response["Error"]["Code"] == "NoSuchUpload"
        and cleanup_error.response["ResponseMetadata"]["HTTPStatusCode"] == 404
    ):
        assert logs == []
    else:
        assert len(logs) == 1
        assert logs[0]["event"] == "raw_multipart_abort_failed"
        assert logs[0]["log_level"] == "warning"
        assert logs[0]["upload_id"] == "upload"
        assert logs[0]["exc_info"]


@pytest.mark.parametrize("multipart", [False, True])
def test_unrelated_conflict_is_not_retried(monkeypatch, multipart):
    monkeypatch.setattr(raw, "MULTIPART_THRESHOLD_BYTES", 1 if multipart else 1024)
    client = Mock()
    client.create_multipart_upload.return_value = {"UploadId": "upload"}
    client.upload_part.return_value = {"ETag": "etag"}
    operation = client.complete_multipart_upload if multipart else client.put_object
    error = ClientError(
        {
            "Error": {"Code": "OperationAborted"},
            "ResponseMetadata": {"HTTPStatusCode": 409},
        },
        "CompleteMultipartUpload" if multipart else "PutObject",
    )
    operation.side_effect = error
    with pytest.raises(ClientError) as raised:
        RawStore(client, "bucket").put(BytesIO(b"permit"), content_type=None)
    assert raised.value is error
    operation.assert_called_once()


def test_abort_does_not_suppress_shutdown(monkeypatch):
    monkeypatch.setattr(raw, "MULTIPART_THRESHOLD_BYTES", 1)
    client = Mock()
    client.create_multipart_upload.return_value = {"UploadId": "upload"}
    client.upload_part.side_effect = OSError("connection lost")
    client.abort_multipart_upload.side_effect = KeyboardInterrupt
    stream = BytesIO(b"permit")
    with pytest.raises(KeyboardInterrupt):
        RawStore(client, "bucket").put(stream, content_type=None)
    assert stream.tell() == 0


def test_hash_failure_rewinds_without_creating_upload():
    client = Mock()
    stream = BytesIO(b"permit")
    check = Mock(side_effect=[None, CancelledError("lease lost")])
    with pytest.raises(CancelledError, match="lease lost"):
        RawStore(client, "bucket").put(stream, content_type=None, check_active=check)
    assert stream.tell() == 0
    client.create_multipart_upload.assert_not_called()
    client.put_object.assert_not_called()


def test_multipart_refuses_body_changed_between_hashing_and_upload(monkeypatch):
    monkeypatch.setattr(raw, "MULTIPART_THRESHOLD_BYTES", 1)
    monkeypatch.setattr(raw, "MULTIPART_PART_BYTES", 8)

    class ChangingBody(BytesIO):
        rewinds = 0

        def seek(self, offset, whence=0):
            if offset == 0 and whence == 0:
                self.rewinds += 1
                if self.rewinds == 2:
                    super().seek(0)
                    self.write(b"changed permit!!!")
            return super().seek(offset, whence)

    body = ChangingBody(b"initial permit!!!")
    client = Mock()
    client.create_multipart_upload.return_value = {"UploadId": "upload"}
    client.upload_part.return_value = {"ETag": "etag"}
    with pytest.raises(ValueError, match="Body changed during multipart upload"):
        RawStore(client, "bucket").put(body, content_type=None)
    client.complete_multipart_upload.assert_not_called()
    client.abort_multipart_upload.assert_called_once()
    assert body.tell() == 0


def test_multipart_two_part_upload_and_duplicate_on_minio(minio, monkeypatch):
    monkeypatch.setattr(raw, "MULTIPART_THRESHOLD_BYTES", 1)
    monkeypatch.setattr(raw, "MULTIPART_PART_BYTES", 5 * 1024 * 1024)
    client, bucket = minio
    data = b"p" * (5 * 1024 * 1024) + uuid4().bytes
    store = RawStore(client, bucket)
    first = store.put(BytesIO(data), content_type="application/octet-stream")
    second = store.put(BytesIO(data), content_type="application/octet-stream")
    assert first == second
    assert first.sha256 == sha256(data).hexdigest()
    with client.get_object(Bucket=bucket, Key=first.s3_key)["Body"] as stream:
        assert stream.read() == data
    assert not client.list_multipart_uploads(Bucket=bucket, Prefix=first.s3_key).get(
        "Uploads"
    )
