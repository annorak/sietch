"""Conditional writes of unchanged bytes under raw/sha256/."""

from base64 import b64encode
from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
from re import fullmatch
from time import sleep
from typing import TYPE_CHECKING, BinaryIO

import structlog
from botocore.exceptions import BotoCoreError, ClientError

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client
    from mypy_boto3_s3.type_defs import (
        CompletedPartTypeDef,
        CreateMultipartUploadRequestTypeDef,
        PutObjectRequestTypeDef,
    )


DOCTOR_PROBE_KEY = "raw/_doctor/v1/conditional"
DOCTOR_MULTIPART_PREFIX = "raw/_doctor/v1/multipart/"
DOCTOR_MULTIPART_PATTERN = "^" + DOCTOR_MULTIPART_PREFIX + "[0-9a-f]{32}$"
MULTIPART_THRESHOLD_BYTES = 64 * 1024 * 1024
MULTIPART_PART_BYTES = 64 * 1024 * 1024
MAX_MULTIPART_PARTS = 10_000
CONFLICT_ATTEMPTS = 5
_log = structlog.get_logger()


def raw_key(sha256: str) -> str:
    return f"raw/sha256/{sha256[:2]}/{sha256}"


@dataclass(frozen=True)
class RawObject:
    """Identity and length of a body known to exist in immutable storage."""

    sha256: str
    s3_key: str
    size: int


class RawStore:
    """Store content-addressed files in S3."""

    def __init__(self, client: "S3Client", bucket: str) -> None:
        self._client = client
        self._bucket = bucket

    def read(self, digest: str) -> bytes:
        """Read a seed by its content address and verify its bytes before parsing."""
        digest = digest.lower()
        if not fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError("Expected a 64-digit hexadecimal SHA-256 digest")
        response = self._client.get_object(Bucket=self._bucket, Key=raw_key(digest))
        with response["Body"] as stream:
            data = stream.read()
        if sha256(data).hexdigest() != digest:
            raise ValueError(f"Raw object does not match its SHA-256: {digest}")
        return data

    def put(
        self,
        body: BinaryIO,
        *,
        content_type: str | None,
        check_active: Callable[[], None] | None = None,
    ) -> RawObject:
        """Hash and upload a seekable decoded body, leaving it rewound for its owner."""
        check = check_active if check_active is not None else lambda: None
        try:
            body.seek(0)
            digest = sha256()
            check()
            while chunk := body.read(1024 * 1024):
                check()
                digest.update(chunk)
            size = body.tell()
            hex_digest = digest.hexdigest()
            key = raw_key(hex_digest)
            for attempt in range(CONFLICT_ATTEMPTS):
                check()
                body.seek(0)
                try:
                    if size >= MULTIPART_THRESHOLD_BYTES:
                        self._put_multipart(
                            body, key, size, digest.digest(), content_type, check
                        )
                    else:
                        self._put_single(body, key, digest.digest(), content_type)
                except ClientError as error:
                    if error.operation_name not in {
                        "PutObject",
                        "CompleteMultipartUpload",
                    }:
                        raise
                    status = error.response["ResponseMetadata"]["HTTPStatusCode"]
                    if status == 412:
                        break
                    if (
                        status != 409
                        or error.response["Error"]["Code"]
                        not in {"ConditionalRequestConflict", "409"}
                        or attempt == CONFLICT_ATTEMPTS - 1
                    ):
                        raise
                    sleep(2**attempt)
                else:
                    break
            return RawObject(sha256=hex_digest, s3_key=key, size=size)
        finally:
            body.seek(0)

    def _put_single(
        self, body: BinaryIO, key: str, checksum: bytes, content_type: str | None
    ) -> None:
        params: PutObjectRequestTypeDef = {
            "Bucket": self._bucket,
            "Key": key,
            "Body": body,
            "ChecksumSHA256": b64encode(checksum).decode("ascii"),
            "IfNoneMatch": "*",
        }
        if content_type is not None:
            params["ContentType"] = content_type
        self._client.put_object(**params)

    def _put_multipart(
        self,
        body: BinaryIO,
        key: str,
        size: int,
        expected_digest: bytes,
        content_type: str | None,
        check_active: Callable[[], None],
    ) -> None:
        params: CreateMultipartUploadRequestTypeDef = {
            "Bucket": self._bucket,
            "Key": key,
            "ChecksumAlgorithm": "SHA256",
        }
        if content_type is not None:
            params["ContentType"] = content_type
        upload_id = self._client.create_multipart_upload(**params)["UploadId"]
        part_size = max(
            MULTIPART_PART_BYTES,
            (size + MAX_MULTIPART_PARTS - 1) // MAX_MULTIPART_PARTS,
        )
        parts: list[CompletedPartTypeDef] = []
        uploaded_digest = sha256()
        uploaded_size = 0
        try:
            while chunk := body.read(part_size):
                check_active()
                number = len(parts) + 1
                uploaded_digest.update(chunk)
                uploaded_size += len(chunk)
                checksum = b64encode(sha256(chunk).digest()).decode("ascii")
                response = self._client.upload_part(
                    Bucket=self._bucket,
                    Key=key,
                    UploadId=upload_id,
                    PartNumber=number,
                    Body=chunk,
                    ChecksumSHA256=checksum,
                )
                parts.append(
                    {
                        "PartNumber": number,
                        "ETag": response["ETag"],
                        "ChecksumSHA256": checksum,
                    }
                )
            if uploaded_size != size or uploaded_digest.digest() != expected_digest:
                raise ValueError("Body changed during multipart upload")
            check_active()
            self._client.complete_multipart_upload(
                Bucket=self._bucket,
                Key=key,
                UploadId=upload_id,
                MultipartUpload={"Parts": parts},
                IfNoneMatch="*",
            )
        except BaseException:
            try:
                self._client.abort_multipart_upload(
                    Bucket=self._bucket, Key=key, UploadId=upload_id
                )
            except (ClientError, BotoCoreError) as cleanup_error:
                # A lost completion response can leave an already completed upload.
                if not (
                    isinstance(cleanup_error, ClientError)
                    and cleanup_error.response["Error"]["Code"] == "NoSuchUpload"
                    and cleanup_error.response["ResponseMetadata"]["HTTPStatusCode"]
                    == 404
                ):
                    _log.warning(
                        "raw_multipart_abort_failed",
                        bucket=self._bucket,
                        key=key,
                        upload_id=upload_id,
                        exc_info=True,
                    )
            raise
