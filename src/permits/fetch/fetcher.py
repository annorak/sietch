"""Task-scoped access to validated, saved responses."""

import asyncio
import json
import re
import socket
import time
from collections.abc import Iterator
from concurrent.futures import CancelledError
from contextlib import AsyncExitStack, ExitStack, aclosing, contextmanager
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from math import ceil
from tempfile import SpooledTemporaryFile
from threading import Event
from typing import BinaryIO, Protocol, cast
from uuid import uuid4

import httpx
from prometheus_client import Counter, Histogram

from permits.core.config import load_settings
from permits.core.models import Fetched, FetchRecord, Params, Task
from permits.db.hosts import Hosts
from permits.fetch._body import ACCEPT_ENCODING, decoded_chunks
from permits.fetch.errors import (
    BlockedError,
    GoneError,
    RateLimitedError,
    ShapeError,
    TemporaryError,
)
from permits.fetch.validators import (
    Validator,
    check_content_type,
    validate_access,
    validate_bulk_file,
    validate_pdf,
)
from permits.storage.raw import RawStore
from permits.storage.staging import FileValidators, Staging

_MAX_REDIRECTS = 5
_TRANSPORT_RETRIES = 2
_DOWNLOAD_SECONDS = 30 * 60
_SPOOL_BYTES = 1024 * 1024

_REQUEST_SECONDS = Histogram(
    "permits_fetch_request_seconds",
    "Network request latency including response body reads",
    ["method"],
)
_STAGED_BYTES = Counter(
    "permits_fetch_staged_bytes",
    "Validated response bytes uploaded and staged",
)


class Fetcher(Protocol):
    """Use the global host budget and return only after upload and staging succeed."""

    def download_file(self, url: str, *, file_format: str) -> None:
        """Save a whole file, revalidating previously archived bytes when possible."""
        raise NotImplementedError

    def get(
        self,
        url: str,
        *,
        params: Params | None = None,
        validate: Validator | None = None,
        expected_content_type: str | tuple[str, ...] | None = None,
    ) -> Fetched:
        """GET a resource with standard access checks and any supplied body validator."""
        raise NotImplementedError

    def post(
        self,
        url: str,
        *,
        data: Params,
        validate: Validator | None = None,
        expected_content_type: str | tuple[str, ...] | None = None,
    ) -> Fetched:
        """POST platform parameters and save the validated response."""
        raise NotImplementedError

    def browser(self, url: str, *, validate: Validator | None = None) -> Fetched:
        """Fetch a browser-lane resource under the same request and persistence rules."""
        raise NotImplementedError


def _form_params(params: Params) -> httpx.QueryParams:
    fields: list[tuple[str, str | int | float | bool | None]] = []
    for name, value in params.items():
        for item in value if isinstance(value, list) else [value]:
            if isinstance(item, (dict, list)):
                item = json.dumps(item, separators=(",", ":"), allow_nan=False)
            fields.append((name, item))
    return httpx.QueryParams(fields)


def _retry_after(header: str | None) -> int | None:
    if header is None:
        return None
    try:
        if header.isascii() and header.isdecimal():
            return int(header)
        requested = parsedate_to_datetime(header)
        if requested.tzinfo is None:
            requested = requested.replace(tzinfo=UTC)
        return max(0, ceil((requested - datetime.now(UTC)).total_seconds()))
    except (TypeError, ValueError, OverflowError):
        return None


def _classify(response: httpx.Response) -> None:
    status = response.status_code
    if response.is_success:
        return
    message = f"HTTP {status} from {response.url.host}"
    if status in (401, 403):
        raise BlockedError(message)
    if status in (404, 410):
        raise GoneError(message)
    if status in (429, 503):
        raise RateLimitedError(
            message, _retry_after(response.headers.get("Retry-After"))
        )
    if response.is_server_error:
        raise TemporaryError(message)
    raise ShapeError(message)


def _set_file_conditions(request: httpx.Request, previous: FileValidators) -> None:
    # HTTPX carries headers across redirects. The stored validators identify one URL.
    request.headers.pop("If-None-Match", None)
    request.headers.pop("If-Modified-Since", None)
    if str(request.url) != previous.final_url:
        return
    if previous.etag and re.fullmatch(r'(?:W/)?"[!#-~]*"', previous.etag):
        request.headers["If-None-Match"] = previous.etag
    if previous.last_modified and previous.last_modified.isascii():
        try:
            modified = parsedate_to_datetime(previous.last_modified)
        except (ValueError, TypeError, OverflowError):
            return
        if modified.tzinfo and modified <= datetime.now(UTC):
            request.headers["If-Modified-Since"] = previous.last_modified


def _dead_domain(error: httpx.TransportError) -> bool:
    cause: BaseException | None = error
    seen: set[int] = set()
    while cause is not None and id(cause) not in seen:
        if isinstance(cause, socket.gaierror):
            return cause.errno in (socket.EAI_NONAME, socket.EAI_NODATA)
        seen.add(id(cause))
        cause = cause.__cause__ or cause.__context__
    return False


def _check_lease(lease_lost: Event | None) -> None:
    if lease_lost is not None and lease_lost.is_set():
        raise CancelledError("Task lease lost")


def _check_deadline(deadline: float, lease_lost: Event | None) -> None:
    _check_lease(lease_lost)
    if time.monotonic() >= deadline:
        raise TemporaryError("Download exceeded the 30-minute limit")


def _validate_body(
    response: httpx.Response,
    body: BinaryIO,
    validate: Validator | None,
    expected_content_type: str | tuple[str, ...] | None,
) -> None:
    if response.status_code == 206 or "Content-Range" in response.headers:
        raise TemporaryError("Received a partial response to a full request")
    length = response.headers.get("Content-Length")
    if (
        length is not None
        and response.headers.get("Content-Encoding", "identity").lower() == "identity"
        and (
            not length.isascii()
            or not length.isdecimal()
            or body.seek(0, 2) != int(length)
        )
    ):
        raise TemporaryError("Content-Length differs from received bytes")
    content_type = response.headers.get("Content-Type")
    media_type = (content_type or "").partition(";")[0].strip().lower()
    body.seek(0)
    validate_access(body, content_type=content_type)
    if expected_content_type is not None:
        check_content_type(content_type, expected_content_type)
    if media_type == "application/pdf" and validate is not validate_pdf:
        body.seek(0)
        validate_pdf(body)
    if validate is not None:
        body.seek(0)
        validate(body)
    body.seek(0)


class _HttpFetcher(Fetcher):
    def __init__(
        self,
        task: Task,
        version: str,
        hosts: Hosts,
        raw: RawStore,
        staging: Staging,
        scope: ExitStack,
        lease_lost: Event | None,
    ) -> None:
        self._task = task
        self._version = version
        self._hosts = hosts
        self._raw = raw
        self._staging = staging
        self._scope = scope
        self._lease_lost = lease_lost
        self._runner = scope.enter_context(asyncio.Runner())
        settings = load_settings()
        self._data_gov_api_key = settings.data_gov_api_key
        self._client = httpx.AsyncClient(
            headers={
                "User-Agent": settings.user_agent,
                "Accept-Encoding": ACCEPT_ENCODING,
            },
            timeout=httpx.Timeout(60, connect=10),
        )
        scope.callback(lambda: self._runner.run(self._client.aclose()))

    def download_file(self, url: str, *, file_format: str) -> None:
        previous = self._staging.file_validators(
            self._task.source_id, url, file_format, self._version
        )
        request = self._client.build_request("GET", url)
        self._fetch(
            request,
            url,
            None,
            validate_bulk_file(file_format),
            None,
            file_format=file_format,
            previous=previous,
        )

    def get(
        self,
        url: str,
        *,
        params: Params | None = None,
        validate: Validator | None = None,
        expected_content_type: str | tuple[str, ...] | None = None,
    ) -> Fetched:
        target = httpx.URL(url)
        if params:
            target = target.copy_merge_params(_form_params(params))
        request = self._client.build_request("GET", target)
        result = self._fetch(request, url, params, validate, expected_content_type)
        assert result is not None
        return result

    def post(
        self,
        url: str,
        *,
        data: Params,
        validate: Validator | None = None,
        expected_content_type: str | tuple[str, ...] | None = None,
    ) -> Fetched:
        request = self._client.build_request(
            "POST",
            url,
            content=str(_form_params(data)),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        result = self._fetch(request, url, data, validate, expected_content_type)
        assert result is not None
        return result

    def browser(self, url: str, *, validate: Validator | None = None) -> Fetched:
        raise NotImplementedError("Browser-lane fetching is not implemented")

    def _fetch(
        self,
        request: httpx.Request,
        url: str,
        params: Params | None,
        validate: Validator | None,
        expected_content_type: str | tuple[str, ...] | None,
        *,
        file_format: str | None = None,
        previous: FileValidators | None = None,
    ) -> Fetched | None:
        with ExitStack() as pending:
            spool = pending.enter_context(
                SpooledTemporaryFile(max_size=_SPOOL_BYTES, mode="w+b")
            )
            body = cast(BinaryIO, spool)
            try:
                response = self._download(
                    request,
                    body,
                    validate,
                    expected_content_type,
                    file_format is not None,
                    previous,
                )
            finally:
                self._client.cookies.clear()
            _check_lease(self._lease_lost)
            if response.status_code == 304:
                self._hosts.record_response(response.url.host, succeeded=True)
                return None
            content_type = response.headers.get("Content-Type")
            fetched_at = datetime.now(UTC)
            stored = self._raw.put(body, content_type=content_type)
            fetch_id = uuid4()
            final_url = str(response.url)
            headers = dict(response.headers)
            record = FetchRecord(
                fetch_id=fetch_id,
                origin="crawler",
                task_id=self._task.task_id,
                task_kind=self._task.kind,
                task_params=self._task.params,
                source_id=self._task.source_id,
                issuer_id=self._task.source.issuer_id,
                request_id=None,
                url=url,
                final_url=final_url,
                method=request.method,
                request_params=params,
                status_code=response.status_code,
                response_headers=headers,
                content_type=content_type,
                bytes=stored.size,
                sha256=stored.sha256,
                s3_key=stored.s3_key,
                fetched_at=fetched_at,
                connector=self._task.source.platform,
                connector_version=self._version,
                operator=None,
                note=None,
                batch_id=None,
            )
            if file_format is not None:
                self._staging.insert(record, file_format=file_format)
            else:
                self._staging.insert(record)
            _STAGED_BYTES.inc(stored.size)
            self._hosts.record_response(response.url.host, succeeded=True)
            if file_format is not None:
                return None
            body.seek(0)
            self._scope.callback(pending.pop_all().close)
            return Fetched(
                fetch_id=fetch_id,
                final_url=final_url,
                status_code=response.status_code,
                headers=headers,
                body=body,
                sha256=stored.sha256,
                s3_key=stored.s3_key,
            )

    def _download(
        self,
        request: httpx.Request,
        body: BinaryIO,
        validate: Validator | None,
        expected_content_type: str | tuple[str, ...] | None,
        whole_file: bool,
        previous: FileValidators | None,
    ) -> httpx.Response:
        deadline = time.monotonic() + _DOWNLOAD_SECONDS
        retries = redirects = 0
        while True:
            _check_lease(self._lease_lost)
            host = request.url.host
            if request.url.scheme not in ("http", "https") or not host:
                raise ShapeError("Expected an absolute HTTP or HTTPS URL")
            if request.url.userinfo:
                raise BlockedError("Public fetches cannot use URL credentials")
            if previous is not None:
                _set_file_conditions(request, previous)
            if self._task.source.platform == "finder-data-gov":
                # HTTPX copies custom headers to redirect requests. Scope the key per hop.
                request.headers.pop("X-Api-Key", None)
                if (
                    request.method == "GET"
                    and request.url.scheme == "https"
                    and host == "api.gsa.gov"
                    and request.url.port in (None, 443)
                    and request.url.path == "/technology/datagov/v4/search"
                ):
                    if not self._data_gov_api_key:
                        raise BlockedError(
                            "Set DATA_GOV_API_KEY to search the Data.gov catalog"
                        )
                    request.headers["X-Api-Key"] = (
                        self._data_gov_api_key.get_secret_value()
                    )
            try:
                response = self._runner.run(self._receive(request, body, deadline))
                if response.next_request is None:
                    if response.status_code == 304:
                        sent = request.headers.get("If-None-Match")
                        received = response.headers.get("ETag")
                        if (
                            sent
                            and received
                            and sent.removeprefix("W/") != received.removeprefix("W/")
                        ):
                            raise TemporaryError(
                                "304 ETag differs from the saved representation"
                            )
                        return response
                    if whole_file and response.status_code != 200:
                        raise TemporaryError("Expected a complete file response")
                    _validate_body(response, body, validate, expected_content_type)
                    return response
                if redirects == _MAX_REDIRECTS:
                    raise ShapeError("Exceeded the five-redirect limit")
                request = response.next_request
                redirects += 1
                self._hosts.record_response(host, succeeded=True)
            except httpx.TransportError as exc:
                self._hosts.record_response(host, succeeded=False)
                if _dead_domain(exc):
                    raise GoneError(f"Domain does not resolve: {host}") from exc
                if retries == _TRANSPORT_RETRIES:
                    raise TemporaryError(
                        f"Transport retries exhausted fetching from {host}"
                    ) from exc
                retries += 1
                body.seek(0)
                body.truncate()
            except (httpx.DecodingError, httpx.InvalidURL) as exc:
                self._hosts.record_response(host, succeeded=False)
                raise TemporaryError(f"Invalid HTTP response from {host}") from exc
            except (TemporaryError, BlockedError, GoneError, ShapeError):
                self._hosts.record_response(host, succeeded=False)
                raise

    async def _receive(
        self, request: httpx.Request, body: BinaryIO, deadline: float
    ) -> httpx.Response:
        timeout = asyncio.timeout(deadline - time.monotonic())
        try:
            async with timeout, AsyncExitStack() as receiving:
                with self._hosts.send_slot(request.url.host) as wait:
                    if wait >= deadline - time.monotonic():
                        raise TemporaryError(
                            "Download exceeded the 30-minute limit waiting for a host slot"
                        )
                    if wait > 0:
                        if self._lease_lost is None:
                            await asyncio.sleep(wait)
                        else:
                            await asyncio.to_thread(self._lease_lost.wait, wait)
                    _check_deadline(deadline, self._lease_lost)
                    receiving.enter_context(
                        _REQUEST_SECONDS.labels(request.method).time()
                    )
                    response = await self._client.send(request, stream=True)
                    await receiving.enter_async_context(aclosing(response))
                if response.next_request is None:
                    if response.status_code == 304 and (
                        "If-None-Match" in request.headers
                        or "If-Modified-Since" in request.headers
                    ):
                        return response
                    _classify(response)
                    async for chunk in decoded_chunks(
                        response, lambda: _check_deadline(deadline, self._lease_lost)
                    ):
                        body.write(chunk)
                _check_deadline(deadline, self._lease_lost)
                return response
        except TimeoutError as exc:
            if not timeout.expired():
                raise
            raise TemporaryError("Download exceeded the 30-minute limit") from exc


@contextmanager
def open_fetcher(
    task: Task,
    connector_version: str,
    hosts: Hosts,
    raw: RawStore,
    staging: Staging,
    *,
    lease_lost: Event | None = None,
) -> Iterator[Fetcher]:
    """Bind task provenance and close response streams when the task scope exits."""
    with ExitStack() as scope:
        yield _HttpFetcher(
            task, connector_version, hosts, raw, staging, scope, lease_lost
        )
