"""Find archived URLs inside a reviewed public permit publication."""

import json
import re
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime
from typing import BinaryIO, cast
from urllib.parse import parse_qs, unquote, urlsplit

from permits.core.models import (
    Fetched,
    Json,
    Outcome,
    Params,
    ProbeResult,
    Task,
    TaskSpec,
)
from permits.core.source_registry import RegistryEntry
from permits.discovery.finders import FinderBatch
from permits.discovery.finders.matching import public_url
from permits.discovery.finders.publications import PublicPermitIndex
from permits.fetch.errors import GoneError, ShapeError
from permits.fetch.fetcher import Fetcher
from permits.fetch.validators import ValidateNotFound

MAX_PAGES = 1_000
COLLECTION_ID = re.compile(r"CC-MAIN-\d{4}(?:-(?:\d{2}|\d{4}))?")
CDX_CONTENT_TYPES = ("application/json", "application/x-ndjson", "text/x-ndjson")
DOCUMENT_TYPES = {
    ".pdf": {"application/pdf"},
    ".csv": {"text/csv", "application/csv"},
    ".xls": {"application/vnd.ms-excel"},
    ".xlsx": {"application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"},
    ".zip": {"application/zip", "application/x-zip-compressed"},
}
EXACT_URL_PLATFORMS = frozenset(
    {
        "iworq",
        "citizenserve",
        "mygovernmentonline",
        "bsaonline",
    }
)


def _integer(value: object, minimum: int = 0) -> int:
    if type(value) is not int or value < minimum:
        raise ShapeError("Common Crawl expected a nonnegative integer")
    return value


def _document(body: BinaryIO) -> Json:
    try:
        return cast(Json, json.load(body))
    except (ValueError, UnicodeError) as error:
        raise ShapeError("Common Crawl response is not valid JSON") from error


def _collections(body: BinaryIO) -> list[str]:
    document = _document(body)
    if not isinstance(document, list) or len(document) < 2:
        raise ShapeError("Common Crawl expected at least two crawl collections")
    identifiers = []
    for row in document:
        if not isinstance(row, dict):
            raise ShapeError("Common Crawl collection must be an object")
        identifier = row.get("id")
        if not isinstance(identifier, str) or not COLLECTION_ID.fullmatch(identifier):
            raise ShapeError("Common Crawl returned an invalid collection ID")
        if row.get("cdx-api") != f"https://index.commoncrawl.org/{identifier}-index":
            raise ShapeError("Common Crawl returned an unexpected collection endpoint")
        identifiers.append(identifier)
    if len(set(identifiers)) != len(identifiers):
        raise ShapeError("Common Crawl repeated a collection ID")
    return sorted(identifiers, reverse=True)[:2]


def _pages(body: BinaryIO) -> int:
    document = _document(body)
    if not isinstance(document, dict):
        raise ShapeError("Common Crawl page count must be an object")
    if "error" in document or "message" in document:
        raise ShapeError("Common Crawl returned an API error document")
    pages = _integer(document.get("pages"))
    blocks = _integer(document.get("blocks"))
    if pages == 0 and blocks != 0:
        raise ShapeError("Common Crawl returned an inconsistent empty page count")
    if _integer(document.get("pageSize"), 1) != 1:
        raise ShapeError("Common Crawl changed the requested page size")
    return pages


def _captures(body: BinaryIO) -> list[Params]:
    rows = []
    try:
        for line in body:
            row = json.loads(line)
            if not isinstance(row, dict):
                raise ShapeError("Common Crawl capture must be an object")
            if not isinstance(row.get("url"), str) or not row["url"]:
                raise ShapeError("Common Crawl capture is missing its URL")
            timestamp = row.get("timestamp")
            if not isinstance(timestamp, str) or not re.fullmatch(r"\d{14}", timestamp):
                raise ShapeError("Common Crawl capture has an invalid timestamp")
            datetime.strptime(timestamp, "%Y%m%d%H%M%S")
            status = row.get("status")
            if not isinstance(status, str) or not re.fullmatch(r"[1-5]\d{2}|-", status):
                raise ShapeError("Common Crawl capture has an invalid HTTP status")
            rows.append(row)
    except (ValueError, UnicodeError) as error:
        raise ShapeError("Common Crawl returned malformed capture JSON") from error
    if not rows:
        raise ShapeError("Common Crawl returned an empty capture page")
    return rows


def _get[T](
    fetch: Fetcher,
    url: str,
    params: Params | None,
    parse: Callable[[BinaryIO], T],
    content_type: str | tuple[str, ...],
    *,
    empty: T | None = None,
) -> tuple[Fetched, T]:
    document: T

    def validate(body: BinaryIO, status: int, final_url: str) -> None:
        nonlocal document
        if status == 404 and empty is not None:
            assert params is not None
            expected = f"No Captures found for: {params['url']}"
            error = _document(body)
            final = urlsplit(final_url)
            if (
                error not in ({"error": expected}, {"message": expected})
                or final._replace(query="", fragment="").geturl() != url
                or parse_qs(final.query, keep_blank_values=True)
                != {key: [str(value)] for key, value in params.items()}
            ):
                raise ShapeError(
                    "Common Crawl 404 does not confirm no captures for this request"
                )
            document = empty
        else:
            document = parse(body)

    response = fetch.get(
        url,
        params=params,
        validate=ValidateNotFound(validate)
        if empty is not None
        else lambda body: validate(body, 200, url),
        expected_content_type=content_type,
    )
    return response, document


def _within_publication(url: str, publication: str) -> bool:
    if not public_url(url) or any(character.isspace() for character in url):
        return False
    try:
        observed, reviewed = urlsplit(url), urlsplit(publication)
        path = unquote(observed.path)
        prefix = unquote(reviewed.path).rstrip("/")
        return (
            observed.hostname == reviewed.hostname
            and observed.port == reviewed.port
            and "\\" not in path
            and not {".", ".."}.intersection(path.split("/"))
            and (not reviewed.query or observed.query == reviewed.query)
            and (path == prefix or path.startswith(prefix + "/"))
        )
    except ValueError:
        return False


def _permit_publication(url: str, mime: str) -> bool:
    parsed = urlsplit(url)
    path = unquote(parsed.path).lower()
    if parsed.query or re.search(
        r"(?:^|[/_.-])(?:login|logon|signin|signout|logout|auth|oauth|account|admin|"
        r"assets|static|scripts|styles|images|fonts|help|about|contact)(?:$|[/_.-])",
        path,
    ):
        return False
    if not re.search(r"permit|building|licen[cs]e|certificate.of.occupancy", path):
        return False
    suffix = "." + path.rsplit("/", 1)[-1].rsplit(".", 1)[-1]
    if suffix in DOCUMENT_TYPES:
        return mime in DOCUMENT_TYPES[suffix]
    return mime in {"text/html", "application/xhtml+xml"} and (
        "." not in path.rsplit("/", 1)[-1]
        or suffix in {".html", ".htm", ".aspx", ".asp", ".jsp", ".php"}
    )


class ArchiveFinder(PublicPermitIndex):
    platform = "finder-common-crawl"
    host = "index.commoncrawl.org"
    endpoint = "https://index.commoncrawl.org/collinfo.json"
    version = "3"
    platforms = frozenset(
        {
            "accela",
            "arcgis",
            "bulk_file",
            "ckan",
            "directory_index",
            "energov",
            "etrakit",
            "html_table",
            "opengov",
            "pdf_listing",
            "socrata",
            *EXACT_URL_PLATFORMS,
        }
    )

    def probe(self, url: str, fetch: Fetcher) -> ProbeResult:
        _get(fetch, self.endpoint, None, _collections, "application/json")
        return ProbeResult(True, self.platform, {}, "public", None, None, None)

    def _next(self, task: Task, **params: str | int) -> TaskSpec:
        return TaskSpec(
            "index_publication",
            {**task.params, **params},
            lane="discovery",
            host=self.host,
            scope="item",
        )

    def lookup(self, entry: RegistryEntry, task: Task, fetch: Fetcher) -> FinderBatch:
        collection = task.params.get("collection")
        if collection is None:
            try:
                response, identifiers = _get(
                    fetch, self.endpoint, None, _collections, "application/json"
                )
            except GoneError as error:
                return self._missing(error)
            return FinderBatch(
                [],
                next_tasks=[
                    self._next(task, collection=value) for value in identifiers
                ],
                report={
                    "collections": cast(Json, identifiers),
                    "fetch_id": str(response.fetch_id),
                },
            )
        if not isinstance(collection, str) or not COLLECTION_ID.fullmatch(collection):
            raise ShapeError("Invalid Common Crawl continuation collection")
        endpoint = f"https://{self.host}/{collection}-index"
        publication_url = entry.url.split("#", 1)[0]
        exact_url = entry.platform in EXACT_URL_PLATFORMS
        reviewed_capture_url = publication_url if exact_url else entry.url
        query: Params = {
            "url": publication_url,
            "matchType": "exact" if exact_url else "prefix",
            "output": "json",
            "pageSize": 1,
        }
        pages = task.params.get("pages")
        if pages is None:
            return self._count(task, fetch, endpoint, query)
        pages = _integer(pages, 1)
        page = _integer(task.params.get("page"))
        if page >= pages or page >= MAX_PAGES:
            raise ShapeError("Invalid Common Crawl continuation page")
        try:
            response, rows = _get(
                fetch,
                endpoint,
                {**query, "page": page},
                _captures,
                CDX_CONTENT_TYPES,
                empty=list[Params](),
            )
        except GoneError as error:
            return self._missing(error)
        counts = {
            "observed": 0,
            "non_success_capture": 0,
            "outside_publication": 0,
            "not_permit_publication": 0,
            "duplicate_url": 0,
        }
        observed: dict[str, list[Params]] = {}
        for row in rows:
            counts["observed"] += 1
            if row["status"] != "200":
                counts["non_success_capture"] += 1
                continue
            url = cast(str, row["url"])
            if (exact_url and url != reviewed_capture_url) or not _within_publication(
                url, entry.url
            ):
                counts["outside_publication"] += 1
                continue
            mime = row.get("mime-detected", row.get("mime", ""))
            if url != reviewed_capture_url and (
                not isinstance(mime, str) or not _permit_publication(url, mime)
            ):
                counts["not_permit_publication"] += 1
                continue
            captures = observed.setdefault(url, [])
            counts["duplicate_url"] += bool(captures)
            captures.append(row)
        candidates = []
        for url, captures in observed.items():
            evidence: Params = {
                "collection": collection,
                "capture": {
                    key: captures[0][key]
                    for key in ("url", "timestamp", "status", "mime")
                    if key in captures[0]
                },
                "capture_count": len(captures),
                "fetch_id": str(response.fetch_id),
                "sha256": response.sha256,
            }
            if entry.platform == "accela":
                evidence["agency_code"] = (
                    urlsplit(entry.url).path.strip("/").split("/")[0]
                )
            candidate = self.observation(
                entry,
                evidence,
                [response.final_url, url],
                url=entry.url if exact_url else url,
            )
            if url != reviewed_capture_url:
                candidate = replace(
                    candidate,
                    config={
                        "discovery_evidence": candidate.config["discovery_evidence"]
                    },
                    cells=[],
                    platform_guess=None,
                    confidence=None,
                )
            candidates.append(candidate)
        batch = FinderBatch(
            list(candidates),
            report={
                "collection": collection,
                "page": page,
                "counts": cast(Json, counts),
                "fetch_id": str(response.fetch_id),
                "status_code": response.status_code,
            },
        )
        if response.status_code == 404:
            batch.outcome = Outcome.BROKEN
            batch.note = "Common Crawl no-captures response contradicts page count; archive search remains incomplete"
        elif page + 1 < min(pages, MAX_PAGES):
            batch.next_tasks = [self._next(task, page=page + 1)]
        elif pages > MAX_PAGES:
            batch.outcome = Outcome.CAPPED
            batch.note = "Common Crawl page safety limit reached; archive search remains incomplete"
        return batch

    def _count(
        self, task: Task, fetch: Fetcher, endpoint: str, query: Params
    ) -> FinderBatch:
        try:
            response, pages = _get(
                fetch,
                endpoint,
                {**query, "showNumPages": "true"},
                _pages,
                CDX_CONTENT_TYPES,
                empty=0,
            )
        except GoneError as error:
            return self._missing(error)
        return FinderBatch(
            [],
            next_tasks=[self._next(task, pages=pages, page=0)] if pages else [],
            report={
                "pages": pages,
                "fetch_id": str(response.fetch_id),
                "status_code": response.status_code,
            },
        )

    def _missing(self, error: GoneError) -> FinderBatch:
        return FinderBatch(
            [],
            outcome=Outcome.BROKEN,
            note=f"Common Crawl index lookup failed: {error}; a missing response cannot prove no captures",
        )
