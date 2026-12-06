"""Replay connector requests from immutable saved responses, without network writes."""

from collections.abc import Callable, Sequence
from contextlib import ExitStack, nullcontext
from hashlib import sha256
from io import BytesIO
from tempfile import SpooledTemporaryFile
from typing import TYPE_CHECKING, BinaryIO, cast

from permits.storage.raw import raw_key

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

from permits.core.models import (
    EphemeralResponse,
    Fetched,
    FetchRecord,
    Params,
    ProviderRequest,
)
from permits.fetch.errors import ShapeError
from permits.fetch.fetcher import (
    BROWSER_INTERNAL_GET_NOTE,
    get_params,
    json_params,
    public_search_headers,
)
from permits.fetch.policy import FetchPolicy
from permits.fetch.validators import (
    ContentValidator,
    ValidateNotFound,
    Validator,
    check_challenge_header,
    validate_bulk_file,
    validate_content,
)


class ReplayFetcher:
    """Match each request to saved provenance and validate the original body again."""

    def __init__(
        self, records: Sequence[FetchRecord], read: Callable[[str], bytes | BinaryIO]
    ) -> None:
        self._records = sorted(
            records, key=lambda row: (row.fetched_at, str(row.fetch_id))
        )
        self._read = read
        self._bodies = ExitStack()
        self._used: set[int] = set()

    def close(self) -> None:
        self._bodies.close()

    def _request(
        self,
        method: str,
        url: str,
        params: Params | None,
        validate: ContentValidator | None,
        expected_content_type: str | tuple[str, ...] | None = None,
    ) -> Fetched:
        for index, row in enumerate(self._records):
            if row.method == "GET" and row.note == BROWSER_INTERNAL_GET_NOTE:
                continue
            if index in self._used or (
                row.method,
                row.url,
                row.request_params or {},
            ) != (method, url, params or {}):
                continue
            self._used.add(index)
            saved = self._read(row.sha256)
            body = self._bodies.enter_context(
                BytesIO(saved) if isinstance(saved, bytes) else saved
            )
            headers = row.response_headers or {}
            normalized = {key.lower(): value for key, value in headers.items()}
            check_challenge_header(normalized.get("cf-mitigated"))
            permitted_404 = (
                method == "GET"
                and row.status_code == 404
                and isinstance(validate, ValidateNotFound)
            )
            if row.status_code is None or (
                not 200 <= row.status_code < 300 and not permitted_404
            ):
                raise ShapeError("Archived response was not a successful full fetch")
            if row.status_code == 206 or "content-range" in normalized:
                raise ShapeError("Archived response is partial")
            final_url = row.final_url or url
            validate_content(
                body,
                final_url=final_url,
                content_type=row.content_type,
                validate=validate,
                expected_content_type=expected_content_type,
                status=row.status_code,
            )
            return Fetched(
                fetch_id=row.fetch_id,
                final_url=final_url,
                status_code=row.status_code,
                headers=headers,
                body=body,
                sha256=row.sha256,
                s3_key=row.s3_key,
            )
        raise ShapeError(
            f"No archived response for {method} {url} with these parameters"
        )

    def get(
        self,
        url: str,
        *,
        params: Params | None = None,
        headers: dict[str, str] | None = None,
        validate: ContentValidator | None = None,
        expected_content_type: str | tuple[str, ...] | None = None,
    ) -> Fetched:
        return self._request(
            "GET",
            url,
            get_params(params, public_search_headers(headers)),
            validate,
            expected_content_type,
        )

    def post(
        self,
        url: str,
        *,
        data: Params,
        validate: Validator | None = None,
        expected_content_type: str | tuple[str, ...] | None = None,
    ) -> Fetched:
        return self._request("POST", url, data, validate, expected_content_type)

    def form_session(self) -> nullcontext[None]:
        return nullcontext()

    def with_policy(self, policy: FetchPolicy) -> nullcontext[None]:
        return nullcontext()

    def provider_scope(self, request: ProviderRequest) -> nullcontext[None]:
        if not request.storage_rights:
            raise ShapeError(
                "Provider response was ephemeral; offline replay requires storage rights and a retained response"
            )
        return nullcontext()

    def get_ephemeral(
        self,
        url: str,
        *,
        params: Params,
        validate: ContentValidator,
        expected_content_type: str,
    ) -> EphemeralResponse:
        raise ShapeError("Ephemeral provider responses cannot be replayed")

    def post_json(
        self,
        url: str,
        *,
        data: Params,
        headers: dict[str, str] | None = None,
        validate: Validator | None = None,
        expected_content_type: str | tuple[str, ...] | None = "application/json",
    ) -> Fetched:
        params = json_params(data, public_search_headers(headers))
        return self._request("POST", url, params, validate, expected_content_type)

    def browser(
        self,
        url: str,
        *,
        validate: Validator | None = None,
        validate_document: Validator | None = None,
    ) -> Fetched:
        return self._request("BROWSER", url, None, validate)

    def download_file(self, url: str, *, file_format: str) -> None:
        self.get(url, validate=validate_bulk_file(file_format))


def read_raw_body(client: "S3Client", bucket: str, digest: str) -> BinaryIO:
    """Spool archived bytes with bounded memory and check their content address."""
    import re

    if re.fullmatch(r"[0-9a-f]{64}", digest) is None:
        raise ValueError("Expected a lowercase hexadecimal SHA-256 digest")
    spool = SpooledTemporaryFile(max_size=1024 * 1024, mode="w+b")  # noqa: SIM115
    checksum = sha256()
    try:
        response = client.get_object(Bucket=bucket, Key=raw_key(digest))
        with response["Body"] as stream:
            while chunk := stream.read(1024 * 1024):
                checksum.update(chunk)
                spool.write(chunk)
        if checksum.hexdigest() != digest:
            raise ValueError(f"Archived object does not match SHA-256: {digest}")
        spool.seek(0)
        return cast(BinaryIO, spool)
    except BaseException:
        spool.close()
        raise
