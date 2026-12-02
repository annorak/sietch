"""Conditional writes of unchanged bytes under raw/sha256/."""

from base64 import b64encode
from dataclasses import dataclass
from hashlib import sha256
from re import fullmatch
from typing import TYPE_CHECKING, BinaryIO

from botocore.exceptions import ClientError

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client
    from mypy_boto3_s3.type_defs import PutObjectRequestTypeDef


DOCTOR_PROBE_KEY = "raw/_doctor/v1/conditional"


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

    def put(self, body: BinaryIO, *, content_type: str | None) -> RawObject:
        """Hash and upload a seekable decoded body, leaving it rewound for its owner."""
        body.seek(0)
        digest = sha256()
        while chunk := body.read(1024 * 1024):
            digest.update(chunk)
        size = body.tell()
        body.seek(0)

        hex_digest = digest.hexdigest()
        key = raw_key(hex_digest)
        params: PutObjectRequestTypeDef = {
            "Bucket": self._bucket,
            "Key": key,
            "Body": body,
            "ChecksumSHA256": b64encode(digest.digest()).decode("ascii"),
            "IfNoneMatch": "*",
        }
        if content_type is not None:
            params["ContentType"] = content_type
        try:
            self._client.put_object(**params)
        except ClientError as error:
            if error.response["ResponseMetadata"]["HTTPStatusCode"] != 412:
                raise
        finally:
            body.seek(0)
        return RawObject(sha256=hex_digest, s3_key=key, size=size)
