"""Task-scoped access to validated, saved responses."""

import asyncio
import json
import re
import socket
import time
from collections.abc import AsyncIterator, Callable, Iterator
from concurrent.futures import CancelledError
from contextlib import (
    AbstractContextManager,
    AsyncExitStack,
    ExitStack,
    aclosing,
    asynccontextmanager,
    contextmanager,
)
from datetime import UTC, datetime
from decimal import Decimal
from email.utils import parsedate_to_datetime
from hashlib import sha256
from io import BytesIO
from math import ceil
from tempfile import SpooledTemporaryFile
from threading import Event
from typing import Any, BinaryIO, Protocol, cast
from uuid import uuid4

import httpx
from botocore.exceptions import ClientError
from prometheus_client import Counter, Histogram

from permits.core.config import load_settings
from permits.core.discovery import is_public_discovery_host
from permits.core.models import (
    BuiltinFinder,
    EphemeralResponse,
    Fetched,
    FetchRecord,
    Params,
    ProviderRequest,
    Task,
)
from permits.db.hosts import Hosts
from permits.fetch._body import ACCEPT_ENCODING, decoded_chunks, read_prefix
from permits.fetch.errors import (
    BlockedError,
    BrowserRequired,
    GoneError,
    PlainForbiddenError,
    RateLimitedError,
    ShapeError,
    TemporaryError,
)
from permits.fetch.policy import FetchPolicy, policy_for_platform
from permits.fetch.public_network import PinnedNetworkBackend
from permits.fetch.robots import ROBOTS_BYTES, RobotsGate
from permits.fetch.validators import (
    ContentValidator,
    ValidateHtml,
    ValidateNotFound,
    Validator,
    check_challenge_header,
    validate_access,
    validate_bulk_file,
    validate_content,
)
from permits.storage.raw import RawStore, raw_key
from permits.storage.staging import FileValidators, Staging

_MAX_REDIRECTS = 5
_TRANSPORT_RETRIES = 2
_DOWNLOAD_SECONDS = 30 * 60
_PERSIST_SECONDS = 5 * 60
_THROUGHPUT_WINDOW_SECONDS = 60
_MIN_BYTES_PER_SECOND = 1024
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
_HTTP_REQUESTS = Counter(
    "permits_http_requests",
    "Outbound HTTP exchanges by destination host and transport/HTTP result",
    ["host", "result"],
)


BROWSER_INTERNAL_GET_NOTE = "Browser hydration GET resource"


class Fetcher(Protocol):
    """Use the global host budget and return only after upload and staging succeed."""

    def with_policy(self, policy: FetchPolicy) -> AbstractContextManager[None]:
        """Apply the identified platform's policy for the duration of a probe."""
        ...

    def provider_scope(self, request: ProviderRequest) -> AbstractContextManager[None]:
        """Cache exact provider requests and reserve the maximum price per send."""
        ...

    def get_ephemeral(
        self,
        url: str,
        *,
        params: Params,
        validate: ContentValidator,
        expected_content_type: str,
    ) -> EphemeralResponse:
        """Validate a provider response without retaining its bytes or raw identity."""
        ...

    def download_file(self, url: str, *, file_format: str) -> None:
        """Save a whole file, revalidating previously archived bytes when possible."""
        raise NotImplementedError

    def get(
        self,
        url: str,
        *,
        params: Params | None = None,
        headers: dict[str, str] | None = None,
        validate: ContentValidator | None = None,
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

    def form_session(self) -> AbstractContextManager[None]:
        """Keep anonymous form state for one portal interaction."""
        ...

    def post_json(
        self,
        url: str,
        *,
        data: Params,
        headers: dict[str, str] | None = None,
        validate: Validator | None = None,
        expected_content_type: str | tuple[str, ...] | None = "application/json",
    ) -> Fetched:
        """Submit a public search as JSON and retain its request for replay."""
        ...

    def browser(
        self,
        url: str,
        *,
        validate: Validator | None = None,
        validate_document: Validator | None = None,
    ) -> Fetched:
        """Fetch a browser-lane resource under the same request and persistence rules."""
        raise NotImplementedError


PUBLIC_SEARCH_HEADERS = {
    "tenantid",
    "tenantname",
    "tyler-tenancy",
    "tyler-tenanturl",
    "tyler-tenant-culture",
}


def public_search_headers(headers: dict[str, str] | None) -> dict[str, str]:
    public = {name.lower(): value for name, value in (headers or {}).items()}
    if not public.keys() <= PUBLIC_SEARCH_HEADERS:
        raise ShapeError("Unsupported public portal search header")
    return public


def json_params(data: Params, headers: dict[str, str]) -> Params:
    return {"json": data, "headers": {key: value for key, value in headers.items()}}


def get_params(params: Params | None, headers: dict[str, str]) -> Params | None:
    if not headers:
        return params
    return {"query": params, "headers": {key: value for key, value in headers.items()}}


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


def _rate_limited(response: httpx.Response) -> RateLimitedError:
    return RateLimitedError(
        f"HTTP {response.status_code} from {response.url.host}",
        _retry_after(response.headers.get("Retry-After")),
    )


def _classify(response: httpx.Response, body: BinaryIO) -> None:
    status = response.status_code
    if response.is_success:
        return
    message = f"HTTP {status} from {response.url.host}"
    if status == 401:
        raise BlockedError(message)
    if status in {403, 503}:
        validate_access(
            body, content_type=response.headers.get("Content-Type"), status=status
        )
    if status == 403:
        raise PlainForbiddenError(message)
    if status in (404, 410):
        raise GoneError(message, status)
    if status in (429, 503):
        raise _rate_limited(response)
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
        raise TemporaryError("Task or download deadline exceeded")


def _body_progress(
    response: httpx.Response, deadline: float, lease_lost: Event | None
) -> Callable[[], None]:
    window_start = time.monotonic()
    window_bytes = 0

    def check_progress() -> None:
        nonlocal window_start, window_bytes
        _check_deadline(deadline, lease_lost)
        now = time.monotonic()
        elapsed = now - window_start
        if elapsed >= _THROUGHPUT_WINDOW_SECONDS:
            received = response.num_bytes_downloaded
            if received - window_bytes < _MIN_BYTES_PER_SECOND * elapsed:
                raise TemporaryError("Download throughput below 1024 bytes/second")
            window_start, window_bytes = now, received

    return check_progress


def _ensure_public_address_backend(client: httpx.AsyncClient) -> None:
    transport = cast(Any, client._transport)
    pool = getattr(transport, "_pool", None)
    backend = getattr(pool, "_network_backend", None)
    if pool is None or backend is None:
        raise RuntimeError("Website discovery requires HTTPX's direct transport")
    if not isinstance(backend, PinnedNetworkBackend):
        pool._network_backend = PinnedNetworkBackend(backend)


def _validate_length(response: httpx.Response, body: BinaryIO) -> None:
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


def _validate_body(
    response: httpx.Response,
    body: BinaryIO,
    validate: ContentValidator | None,
    expected_content_type: str | tuple[str, ...] | None,
) -> None:
    if response.status_code == 206 or "Content-Range" in response.headers:
        raise TemporaryError("Received a partial response to a full request")
    _validate_length(response, body)
    validate_content(
        body,
        final_url=str(response.url),
        content_type=response.headers.get("Content-Type"),
        validate=validate,
        expected_content_type=expected_content_type,
        status=response.status_code,
    )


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
        reserve_send: Callable[[], None] | None,
        reserve_priced_send: Callable[[Decimal], None] | None = None,
    ) -> None:
        self._form_session = False
        self._form_page: httpx.URL | None = None
        self._policy = policy_for_platform(task.source.platform)
        self._task = task
        self._version = version
        self._hosts = hosts
        self._raw = raw
        self._staging = staging
        self._scope = scope
        self._lease_lost = lease_lost
        self._reserve_send = reserve_send
        self._reserve_priced_send = reserve_priced_send
        self._provider_request: ProviderRequest | None = None
        self._claim_deadline: float | None = None
        self._download_deadline: float | None = None
        if task.claim_deadline is not None:
            remaining = (task.claim_deadline - datetime.now(UTC)).total_seconds()
            self._claim_deadline = time.monotonic() + remaining
            self._download_deadline = self._claim_deadline - min(
                _PERSIST_SECONDS, max(0, remaining) / 10
            )
        self._runner = scope.enter_context(asyncio.Runner())
        settings = load_settings()
        self._robots = RobotsGate(hosts, settings.user_agent, self._read_robots)
        self._data_gov_api_key = settings.data_gov_api_key
        self._archive_cache_days = (
            settings.common_crawl_cache_days
            if task.source.platform == BuiltinFinder.COMMON_CRAWL
            else 0
        )
        self._client = httpx.AsyncClient(
            headers={
                "User-Agent": settings.user_agent,
                "Accept-Encoding": ACCEPT_ENCODING,
            },
            timeout=httpx.Timeout(60, connect=10),
        )
        scope.callback(lambda: self._runner.run(self._client.aclose()))

    @contextmanager
    def provider_scope(self, request: ProviderRequest) -> Iterator[None]:
        if not request.max_dollars.is_finite() or request.max_dollars < 0:
            raise ValueError("Provider price bound must be finite and nonnegative")
        if request.cache_days < 0:
            raise ValueError("Provider cache freshness must be nonnegative")
        previous = self._provider_request
        self._provider_request = request
        try:
            yield
        finally:
            self._provider_request = previous

    @contextmanager
    def with_policy(self, policy: FetchPolicy) -> Iterator[None]:
        previous = self._policy
        self._policy = policy
        try:
            yield
        finally:
            self._policy = previous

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
        headers: dict[str, str] | None = None,
        validate: ContentValidator | None = None,
        expected_content_type: str | tuple[str, ...] | None = None,
    ) -> Fetched:
        target = httpx.URL(url)
        if params:
            target = target.copy_merge_params(_form_params(params))
        public = public_search_headers(headers)
        request = self._client.build_request("GET", target, headers=public)
        cache_key = None
        if self._provider_request is not None:
            cache_key = self._provider_cache_key(request, validate)
            if cache_key is not None:
                assert validate is not None
                cached = self._cached_get(cache_key, validate, expected_content_type)
                if cached is not None:
                    return cached
        if (
            self._provider_request is None
            and self._archive_cache_days
            and validate is not None
            and self._policy == "published_data"
            and target.host == "index.commoncrawl.org"
        ):
            identity = (
                self._version,
                self._policy,
                str(request.url),
                sorted(request.headers.multi_items()),
            )
            cache_key = sha256(json.dumps(identity).encode()).hexdigest()
            cached = self._cached_get(cache_key, validate, expected_content_type)
            if cached is not None:
                return cached
        result = self._fetch(
            request,
            url,
            get_params(params, public),
            validate,
            expected_content_type,
            cache_key=cache_key,
        )
        assert isinstance(result, Fetched)
        return result

    def get_ephemeral(
        self,
        url: str,
        *,
        params: Params,
        validate: ContentValidator,
        expected_content_type: str,
    ) -> EphemeralResponse:
        if self._provider_request is None or self._provider_request.storage_rights:
            raise ValueError("Ephemeral GET requires a provider without storage rights")
        target = httpx.URL(url).copy_merge_params(_form_params(params))
        request = self._client.build_request("GET", target)
        result = self._fetch(request, url, params, validate, expected_content_type)
        assert isinstance(result, EphemeralResponse)
        return result

    def _provider_cache_key(
        self, request: httpx.Request, validate: ContentValidator | None
    ) -> str | None:
        scope = self._provider_request
        if (
            scope is None
            or not scope.storage_rights
            or not scope.cache_days
            or validate is None
        ):
            return None
        identity = (
            scope.provider,
            scope.account_scope,
            scope.policy_version,
            scope.classifier_version,
            self._policy,
            self._version,
            request.method,
            str(request.url),
            sorted(request.headers.multi_items()),
            sha256(request.content).hexdigest(),
        )
        return sha256(json.dumps(identity).encode()).hexdigest()

    def _cached_get(
        self,
        key: str,
        validate: ContentValidator,
        expected_content_type: str | tuple[str, ...] | None,
    ) -> Fetched | None:
        self._check_active()
        days = (
            self._provider_request.cache_days
            if self._provider_request
            else self._archive_cache_days
        )
        row = self._staging.cached_get(key, days)
        if row is None or not 200 <= row.status_code < 300:
            return None
        try:
            contents = self._raw.read(row.sha256)
        except ClientError as error:
            if error.response["Error"]["Code"] in {"NoSuchKey", "NotFound", "404"}:
                return None
            raise
        except ValueError as error:
            raise ShapeError(
                f"Corrupt immutable archive object at {raw_key(row.sha256)}"
            ) from error
        with ExitStack() as pending:
            body = pending.enter_context(BytesIO(contents))
            try:
                check_challenge_header(row.headers.get("cf-mitigated"))
                validate_content(
                    body,
                    final_url=row.final_url,
                    content_type=row.headers.get("content-type"),
                    validate=validate,
                    expected_content_type=expected_content_type,
                    status=row.status_code,
                )
            except (ShapeError, TemporaryError, BlockedError):
                return None
            self._check_active()
            self._staging.record_cache_use(self._task.task_id, row)
            self._scope.callback(pending.pop_all().close)
            return Fetched(
                fetch_id=row.fetch_id,
                final_url=row.final_url,
                status_code=row.status_code,
                headers=row.headers,
                body=body,
                sha256=row.sha256,
                s3_key=raw_key(row.sha256),
            )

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
        page = self._form_page
        if self._form_session and page is not None:
            if (page.scheme, page.netloc) != (request.url.scheme, request.url.netloc):
                raise ShapeError("Public form action changed origin")
            request.headers.update(
                {
                    "Referer": str(page),
                    "Origin": f"{page.scheme}://{page.netloc.decode()}",
                }
            )
        result = self._fetch(request, url, data, validate, expected_content_type)
        assert isinstance(result, Fetched)
        return result

    @contextmanager
    def form_session(self) -> Iterator[None]:
        self._form_session = True
        try:
            yield
        finally:
            self._form_session = False
            self._form_page = None
            self._client.cookies.clear()

    def post_json(
        self,
        url: str,
        *,
        data: Params,
        headers: dict[str, str] | None = None,
        validate: Validator | None = None,
        expected_content_type: str | tuple[str, ...] | None = "application/json",
    ) -> Fetched:
        public = public_search_headers(headers)
        request = self._client.build_request("POST", url, json=data, headers=public)
        cache_key = self._provider_cache_key(request, validate)
        if cache_key is not None:
            assert validate is not None
            cached = self._cached_get(cache_key, validate, expected_content_type)
            if cached is not None:
                return cached
        result = self._fetch(
            request,
            url,
            json_params(data, public),
            validate,
            expected_content_type,
            cache_key=cache_key,
        )
        assert isinstance(result, Fetched)
        return result

    def browser(
        self,
        url: str,
        *,
        validate: Validator | None = None,
        validate_document: Validator | None = None,
    ) -> Fetched:
        from permits.fetch.browser import render_page, validate_fragment

        if self._task.lane != "browser":
            raise BrowserRequired(
                "Public portal requires JavaScript to render its search controls"
            )
        document = self._fetch(
            self._client.build_request("GET", url),
            url,
            None,
            validate_document,
            "text/html",
            browser_resource=True,
        )
        assert isinstance(document, Fetched)

        async def get_resource(resource_url: str, resource_type: str) -> Fetched:
            request = self._client.build_request("GET", resource_url)
            validator: ContentValidator | None = None
            if resource_type in {"xhr", "fetch"}:
                validator = ValidateHtml(validate_fragment)
            elif resource_type == "document":
                validator = validate_document
            resource = await self._async_fetch(
                request, resource_url, None, validator, None, browser_resource=True
            )
            assert isinstance(resource, Fetched)
            return resource

        try:
            snapshot = self._runner.run(
                render_page(document, self._client.headers["User-Agent"], get_resource)
            )
        finally:
            if self._form_session:
                self._form_page = httpx.URL(document.final_url)
        body = self._scope.enter_context(BytesIO(snapshot))
        request = httpx.Request("BROWSER", document.final_url)
        response = httpx.Response(
            200, headers={"Content-Type": "text/html; charset=utf-8"}, request=request
        )
        _validate_body(response, body, validate, "text/html")
        self._check_active()
        saved = self._store_response(body, request.method, url, None, response, None)
        assert isinstance(saved, Fetched)
        return saved

    def _fetch(
        self,
        request: httpx.Request,
        url: str,
        params: Params | None,
        validate: ContentValidator | None,
        expected_content_type: str | tuple[str, ...] | None,
        *,
        file_format: str | None = None,
        previous: FileValidators | None = None,
        browser_resource: bool = False,
        cache_key: str | None = None,
    ) -> Fetched | EphemeralResponse | None:
        return self._runner.run(
            self._async_fetch(
                request,
                url,
                params,
                validate,
                expected_content_type,
                file_format=file_format,
                previous=previous,
                browser_resource=browser_resource,
                cache_key=cache_key,
            )
        )

    async def _async_fetch(
        self,
        request: httpx.Request,
        url: str,
        params: Params | None,
        validate: ContentValidator | None,
        expected_content_type: str | tuple[str, ...] | None,
        *,
        file_format: str | None = None,
        previous: FileValidators | None = None,
        browser_resource: bool = False,
        cache_key: str | None = None,
    ) -> Fetched | EphemeralResponse | None:
        with ExitStack() as pending:
            spool = pending.enter_context(
                SpooledTemporaryFile(max_size=_SPOOL_BYTES, mode="w+b")
            )
            body = cast(BinaryIO, spool)
            try:
                response = await self._download(
                    request,
                    body,
                    validate,
                    expected_content_type,
                    file_format is not None,
                    previous,
                )
                if self._form_session:
                    self._form_page = response.url
            finally:
                if not self._form_session:
                    self._client.cookies.clear()
            self._check_active()
            if response.status_code == 304:
                self._hosts.record_response(response.url.host, succeeded=True)
                return None
            result = self._store_response(
                body,
                request.method,
                url,
                params,
                response,
                file_format,
                browser_resource=browser_resource,
                cache_key=cache_key,
            )
            self._hosts.record_response(response.url.host, succeeded=True)
            if result is not None:
                self._scope.callback(pending.pop_all().close)
            return result

    def _store_response(
        self,
        body: BinaryIO,
        method: str,
        url: str,
        params: Params | None,
        response: httpx.Response,
        file_format: str | None,
        *,
        browser_resource: bool = False,
        cache_key: str | None = None,
    ) -> Fetched | EphemeralResponse | None:
        content_type = response.headers.get("Content-Type")
        if (
            self._provider_request is not None
            and not self._provider_request.storage_rights
        ):
            body.seek(0)
            return EphemeralResponse(body=body)
        fetched_at = datetime.now(UTC)
        stored = self._raw.put(
            body, content_type=content_type, check_active=self._check_active
        )
        fetch_id = uuid4()
        final_url = str(response.url)
        headers = {
            key: value for key, value in response.headers.items() if key != "set-cookie"
        }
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
            method=method,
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
            note=BROWSER_INTERNAL_GET_NOTE
            if browser_resource and method == "GET"
            else "Rendered DOM snapshot"
            if method == "BROWSER"
            else None,
            batch_id=None,
        )
        self._check_active()
        if file_format is not None:
            self._staging.insert(record, file_format=file_format)
        elif cache_key is not None and response.is_success:
            self._staging.insert(record, cache_key=cache_key)
        else:
            self._staging.insert(record)
        _STAGED_BYTES.inc(stored.size)
        if file_format is not None:
            return None
        body.seek(0)
        return Fetched(
            fetch_id=fetch_id,
            final_url=final_url,
            status_code=response.status_code,
            headers=headers,
            body=body,
            sha256=stored.sha256,
            s3_key=stored.s3_key,
        )

    async def _robots_body(
        self, url: httpx.URL, response: httpx.Response, deadline: float
    ) -> bytes:
        prefix, complete = await read_prefix(
            response, ROBOTS_BYTES, _body_progress(response, deadline, self._lease_lost)
        )
        if response.status_code == 206 or "Content-Range" in response.headers:
            span = re.fullmatch(
                r"bytes 0-([0-9]+)/([0-9]+|\*)",
                response.headers.get("Content-Range", ""),
            )
            if response.status_code != 206 or span is None:
                raise TemporaryError(
                    "robots.txt response is missing the start of the file"
                )
            try:
                received = int(span[1]) + 1
                total = int(span[2]) if span[2] != "*" else None
            except ValueError as error:
                raise TemporaryError("Invalid robots.txt byte range") from error
            if total is not None and received > total:
                raise TemporaryError("Invalid robots.txt byte range")
            whole_file = received == total
            if not whole_file and len(prefix) < ROBOTS_BYTES:
                raise TemporaryError("Incomplete robots.txt prefix")
            if (
                complete
                and response.headers.get("Content-Encoding", "identity").lower()
                == "identity"
                and received != len(prefix)
            ):
                raise TemporaryError("Incomplete robots.txt byte range")
            complete = complete and whole_file

        if complete:
            with BytesIO(prefix) as body:
                _validate_length(response, body)
                _check_lease(self._lease_lost)
                body.seek(0)
                self._store_response(body, "GET", str(url), None, response, None)
        media_type = (
            response.headers.get("Content-Type", "").partition(";")[0].strip().lower()
        )
        if media_type in ("text/html", "application/xhtml+xml"):
            return b""
        if complete:
            return prefix
        # A cut through an Allow path must not grant a broader prefix.
        last_line_end = max(prefix.rfind(b"\r"), prefix.rfind(b"\n"))
        return prefix[: last_line_end + 1]

    async def _read_robots(self, url: httpx.URL) -> bytes:
        deadline = time.monotonic() + _DOWNLOAD_SECONDS
        if self._download_deadline is not None:
            deadline = min(deadline, self._download_deadline)
        async with httpx.AsyncClient(
            headers=self._client.headers, timeout=self._client.timeout
        ) as client:
            request = client.build_request("GET", url)
            for _ in range(_MAX_REDIRECTS + 1):
                host = request.url.host
                if (
                    request.url.scheme not in ("http", "https")
                    or not host
                    or request.url.userinfo
                ):
                    raise TemporaryError(f"Unsafe robots.txt redirect from {url.host}")
                try:
                    async with self._exchange(client, request, deadline) as response:
                        status = response.status_code
                        if status == 429 or not 200 <= status < 500:
                            raise TemporaryError(
                                f"HTTP {response.status_code} from {host}",
                                _retry_after(response.headers.get("Retry-After")),
                            )
                        policy = (
                            await self._robots_body(url, response, deadline)
                            if response.is_success
                            else b""
                        )
                except (httpx.RequestError, httpx.InvalidURL, ShapeError) as error:
                    self._hosts.record_response(host, succeeded=False)
                    raise TemporaryError(
                        f"Failed to read robots.txt from {host}"
                    ) from error
                except TemporaryError:
                    self._hosts.record_response(host, succeeded=False)
                    raise
                self._hosts.record_response(host, succeeded=True)
                if response.next_request is None:
                    return policy
                request = response.next_request
        return b""

    async def _download(
        self,
        request: httpx.Request,
        body: BinaryIO,
        validate: ContentValidator | None,
        expected_content_type: str | tuple[str, ...] | None,
        whole_file: bool,
        previous: FileValidators | None,
    ) -> httpx.Response:
        deadline = (
            self._download_deadline
            if self._download_deadline is not None
            else time.monotonic() + _DOWNLOAD_SECONDS
        )
        retries = redirects = 0
        while True:
            self._check_active()
            host = request.url.host
            if request.url.scheme not in ("http", "https") or not host:
                raise ShapeError("Expected an absolute HTTP or HTTPS URL")
            if request.url.userinfo:
                raise BlockedError("Public fetches cannot use URL credentials")
            if self._policy == "crawl":
                await self._robots.check(request.url)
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
                if self._provider_request is not None:
                    scope = self._provider_request
                    target = request.url.copy_with(query=None, fragment=None)
                    if str(target) != scope.endpoint:
                        raise BlockedError("Provider API changed its approved endpoint")
                    request.headers.update(scope.secret_headers)
                response = await self._receive(
                    request,
                    body,
                    deadline,
                    allow_not_found=request.method == "GET"
                    and isinstance(validate, ValidateNotFound),
                )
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
                following = response.next_request
                if (
                    following.url.netloc != request.url.netloc
                    or following.url.scheme != request.url.scheme
                ):
                    for key in ("origin", "referer", *PUBLIC_SEARCH_HEADERS):
                        following.headers.pop(key, None)
                    if (
                        self._form_session or self._policy == "crawl"
                    ) and following.method not in {"GET", "HEAD"}:
                        raise ShapeError(
                            "Public form post redirected to another origin"
                        )
                request = following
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
        self,
        request: httpx.Request,
        body: BinaryIO,
        deadline: float,
        *,
        allow_not_found: bool = False,
    ) -> httpx.Response:
        async with self._exchange(self._client, request, deadline) as response:
            check_progress = _body_progress(response, deadline, self._lease_lost)

            check_challenge_header(response.headers.get("cf-mitigated"))
            if response.next_request is None:
                if response.status_code == 304 and (
                    "If-None-Match" in request.headers
                    or "If-Modified-Since" in request.headers
                ):
                    return response
                permitted_404 = allow_not_found and response.status_code == 404
                if (
                    response.is_success
                    or response.status_code in {403, 503}
                    or permitted_404
                ):
                    try:
                        async for chunk in decoded_chunks(
                            response,
                            check_progress,
                        ):
                            body.write(chunk)
                    except (httpx.RequestError, ShapeError, TemporaryError) as error:
                        if response.status_code == 403:
                            raise PlainForbiddenError(
                                f"HTTP 403 from {response.url.host}"
                            ) from error
                        if response.status_code == 503:
                            raise _rate_limited(response) from error
                        raise
                if not permitted_404:
                    _classify(response, body)
            return response

    @asynccontextmanager
    async def _exchange(
        self, client: httpx.AsyncClient, request: httpx.Request, deadline: float
    ) -> AsyncIterator[httpx.Response]:
        website = self._task.source.platform in {
            "finder-website-crawl",
            "finder-search-llm",
        }
        if website and not is_public_discovery_host(request.url.host):
            raise BlockedError(
                f"Website discovery refuses nonpublic destination host {request.url.host}",
                "blocked",
            )
        timeout = asyncio.timeout(deadline - time.monotonic())
        sent = False
        result = "failure"
        try:
            async with timeout, AsyncExitStack() as receiving:
                if website:
                    transport = cast(Any, client)._transport_for_url(request.url)
                    if transport is not client._transport:
                        raise BlockedError(
                            "Website discovery cannot pin destinations through the selected transport",
                            "blocked",
                        )
                    _ensure_public_address_backend(client)
                with self._hosts.send_slot(request.url.host) as wait:
                    if wait >= deadline - time.monotonic():
                        raise TemporaryError(
                            "Task or download deadline exceeded waiting for a host slot"
                        )
                    if wait > 0:
                        if self._lease_lost is None:
                            await asyncio.sleep(wait)
                        else:
                            await asyncio.to_thread(self._lease_lost.wait, wait)
                    _check_deadline(deadline, self._lease_lost)
                    if self._provider_request is not None:
                        if self._reserve_priced_send is None:
                            raise BlockedError(
                                "Provider sends require a priced budget reservation"
                            )
                        self._reserve_priced_send(self._provider_request.max_dollars)
                        _check_deadline(deadline, self._lease_lost)
                    elif self._reserve_send is not None:
                        self._reserve_send()
                        _check_deadline(deadline, self._lease_lost)
                    receiving.enter_context(
                        _REQUEST_SECONDS.labels(request.method).time()
                    )
                    if self._provider_request is not None:
                        self._archive_provider_request(request)
                    sent = True
                    response = await client.send(request, stream=True)
                    await receiving.enter_async_context(aclosing(response))
                yield response
                _check_deadline(deadline, self._lease_lost)
                result = "success"
        except TimeoutError as exc:
            if not timeout.expired():
                raise
            raise TemporaryError("Task or download deadline exceeded") from exc
        finally:
            if sent:
                _HTTP_REQUESTS.labels(request.url.host, result).inc()

    def _archive_provider_request(self, request: httpx.Request) -> None:
        """Retain our own request bytes, excluding credentials and response data."""
        scope = self._provider_request
        assert scope is not None
        document = {
            "provider": scope.provider,
            "method": request.method,
            "url": str(request.url),
            "policy_version": scope.policy_version,
            "classifier_version": scope.classifier_version,
            "headers": {
                key: value
                for key, value in request.headers.items()
                if key
                in {
                    "accept",
                    "accept-encoding",
                    "user-agent",
                    "content-type",
                    "anthropic-version",
                }
            },
            "body": request.content.decode("utf-8"),
        }
        contents = json.dumps(document, ensure_ascii=False, sort_keys=True).encode()
        with BytesIO(contents) as body:
            stored = self._raw.put(
                body, content_type="application/json", check_active=self._check_active
            )
        record = FetchRecord(
            fetch_id=uuid4(),
            origin="crawler",
            task_id=self._task.task_id,
            task_kind=self._task.kind,
            task_params=self._task.params,
            source_id=self._task.source_id,
            issuer_id=self._task.source.issuer_id,
            request_id=None,
            url=str(request.url.copy_with(query=None)),
            final_url=None,
            method="REQUEST",
            request_params=None,
            status_code=None,
            response_headers=None,
            content_type="application/json",
            bytes=stored.size,
            sha256=stored.sha256,
            s3_key=stored.s3_key,
            fetched_at=datetime.now(UTC),
            connector=self._task.source.platform,
            connector_version=self._version,
            operator=None,
            note="Sanitized provider API request",
            batch_id=None,
        )
        self._check_active()
        self._staging.insert(record)
        _STAGED_BYTES.inc(stored.size)

    def _check_active(self) -> None:
        if self._claim_deadline is None:
            _check_lease(self._lease_lost)
        else:
            _check_deadline(self._claim_deadline, self._lease_lost)


@contextmanager
def open_fetcher(
    task: Task,
    connector_version: str,
    hosts: Hosts,
    raw: RawStore,
    staging: Staging,
    *,
    lease_lost: Event | None = None,
    reserve_send: Callable[[], None] | None = None,
    reserve_priced_send: Callable[[Decimal], None] | None = None,
) -> Iterator[Fetcher]:
    """Bind task provenance and close response streams when the task scope exits."""
    with ExitStack() as scope:
        yield _HttpFetcher(
            task,
            connector_version,
            hosts,
            raw,
            staging,
            scope,
            lease_lost,
            reserve_send,
            reserve_priced_send,
        )
