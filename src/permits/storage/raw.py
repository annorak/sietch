"""Conditional writes of unchanged bytes under raw/sha256/."""

from dataclasses import dataclass
from typing import BinaryIO


@dataclass(frozen=True)
class RawObject:
    """Identity and length of a body known to exist in immutable storage."""

    sha256: str
    s3_key: str
    size: int


class RawStore:
    """Store content-addressed files in S3."""

    def put(self, body: BinaryIO, *, content_type: str | None) -> RawObject:
        """Hash decoded body bytes and conditionally upload. Treat 412 as success."""
        raise NotImplementedError
