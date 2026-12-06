"""Search one public catalog page per discovery task."""

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import BinaryIO, cast
from urllib.parse import urlsplit

from permits.core.models import (
    BuiltinFinder,
    Candidate,
    Json,
    Outcome,
    Params,
    ProbeResult,
    Result,
    Source,
    Task,
    TaskSpec,
)
from permits.discovery.finders.matching import (
    IssuerIdentity,
    IssuerIndex,
    evidenced_types,
    public_url,
)
from permits.fetch.errors import (
    BlockedError,
    GoneError,
    PlainForbiddenError,
    ShapeError,
    TemporaryError,
)
from permits.fetch.fetcher import Fetcher

PAGE_SIZE = 100
MAX_PAGES = 1000
SEARCH_WINDOW = 10_000


def object_value(value: Json) -> Params:
    if not isinstance(value, dict):
        raise ShapeError("Catalog expected a JSON object")
    return value


def array_value(value: Json) -> list[Json]:
    if not isinstance(value, list):
        raise ShapeError("Catalog expected a JSON array")
    return value


def string_value(value: Json) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ShapeError("Catalog expected a nonempty string")
    return value


def integer_value(value: Json) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ShapeError("Catalog expected a nonnegative integer")
    return value


def optional_text(value: Json) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ShapeError("Catalog expected text metadata")
    return value


@dataclass
class Record:
    url: str
    title: str
    text: str
    platform: str | None
    domains: list[str] = field(default_factory=list)
    config: Params = field(default_factory=dict)


@dataclass
class Page:
    records: list[Record]
    cursor: str | int | None
    total: int | None = None
    capped: bool = False


class CatalogFinder:
    platform: str
    host: str
    endpoint: str
    version = "2"
    content_type = "application/json"

    def __init__(
        self,
        issuers: Sequence[IssuerIdentity] | IssuerIndex,
        permit_types: Sequence[str],
    ) -> None:
        self.index = (
            issuers if isinstance(issuers, IssuerIndex) else IssuerIndex(issuers)
        )
        self.permit_types = tuple(permit_types)

    def plan(self, source: Source) -> list[TaskSpec]:
        return [
            TaskSpec(
                "catalog_search", {}, lane="discovery", host=self.host, scope="item"
            )
        ]

    def request_params(self, params: Params) -> Params:
        query = params.get("q", "permits")
        if "issuer_id" in params:
            identifier = string_value(params["issuer_id"])
            issuer = self.index.issuers.get(identifier)
            if issuer is None:
                raise ShapeError(f"Unknown issuer: {identifier}")
            query = f"{issuer.name} {issuer.state_code or ''} permits".strip()
        return {"q": string_value(query)}

    def parse(self, document: Params, params: Params) -> Page:
        raise NotImplementedError

    def _read(self, body: BinaryIO, params: Params) -> Page:
        try:
            document = object_value(cast(Json, json.load(body)))
        except (ValueError, UnicodeError) as error:
            raise ShapeError("Catalog response is not valid JSON") from error
        if "error" in document or "errors" in document:
            raise ShapeError("Catalog returned an API error document")
        return self.parse(document, params)

    def _fetch(self, fetch: Fetcher, params: Params) -> Page:
        page: Page

        def validate(body: BinaryIO) -> None:
            nonlocal page
            page = self._read(body, params)

        fetch.get(
            self.endpoint,
            params=self.request_params(params),
            validate=validate,
            expected_content_type=self.content_type,
        )
        return page

    def probe(self, url: str, fetch: Fetcher) -> ProbeResult:
        try:
            page = self._fetch(fetch, {})
        except BlockedError as error:
            return ProbeResult(
                False, self.platform, {}, "login_required", None, None, None, str(error)
            )
        return ProbeResult(True, self.platform, {}, "public", None, None, page.total)

    def run(self, task: Task, fetch: Fetcher) -> Result:
        if task.kind not in {"catalog_search", "issuer_search"}:
            return Result(Outcome.BROKEN, note=f"Unsupported catalog task: {task.kind}")
        try:
            if task.kind == "issuer_search" and "issuer_id" not in task.params:
                raise ShapeError("issuer_search requires issuer_id")
            page = self._fetch(fetch, task.params)
            candidates = self._candidates(page.records)
            if task.kind == "issuer_search":
                candidates = [
                    c
                    for c in candidates
                    if c.issuer_id in {None, task.params["issuer_id"]}
                ]
            if page.capped:
                if task.kind == "catalog_search" and self.index.issuers:
                    return Result(
                        Outcome.DONE,
                        candidates=candidates,
                        next_tasks=[
                            TaskSpec(
                                "issuer_search",
                                {"issuer_id": issuer_id},
                                lane="discovery",
                                scope="item",
                                host=self.host,
                            )
                            for issuer_id in self.index.issuers
                        ],
                    )
                return Result(
                    Outcome.BROKEN,
                    candidates=candidates,
                    note="Catalog search reached its result cap; narrow this issuer query or review manually",
                )
            if page.cursor is None:
                return Result(Outcome.DONE, candidates=candidates)
            count = integer_value(task.params.get("page", 0)) + 1
            if count >= MAX_PAGES:
                return Result(
                    Outcome.BROKEN,
                    candidates=candidates,
                    note="Catalog pagination safety limit reached; narrow the query",
                )
            params = {**task.params, "cursor": page.cursor, "page": count}
            return Result(
                Outcome.DONE,
                candidates=candidates,
                next_tasks=[
                    TaskSpec(
                        task.kind,
                        params,
                        lane="discovery",
                        host=self.host,
                        scope="item",
                    )
                ],
            )
        except BlockedError as error:
            return Result(Outcome.BLOCKED, note=str(error))
        except TemporaryError as error:
            return Result(
                Outcome.RETRY,
                note=str(error),
                retry_after_s=error.retry_after_s,
                plain_403=isinstance(error, PlainForbiddenError),
            )
        except GoneError as error:
            return Result(Outcome.GONE, note=str(error))
        except ShapeError as error:
            return Result(Outcome.BROKEN, note=str(error))

    def _candidates(self, records: list[Record]) -> list[Candidate]:
        candidates = []
        for record in records:
            if not public_url(record.url):
                continue
            issuer, matched_by = self.index.match(
                record.text, [record.url, *record.domains]
            )
            types = evidenced_types(record.text, self.permit_types)
            candidates.append(
                Candidate(
                    url=record.url,
                    finder=self.platform,
                    issuer_id=issuer.issuer_id if issuer else None,
                    platform_guess=record.platform,
                    confidence=0.9
                    if matched_by == "domain"
                    else 0.7
                    if issuer
                    else None,
                    config={
                        **record.config,
                        "discovery_evidence": {
                            "catalog": self.endpoint,
                            "title": record.title,
                            "matched_by": matched_by,
                        },
                    },
                    cells=[(issuer.issuer_id, code) for code in types]
                    if issuer
                    else [],
                )
            )
        return candidates


class SocrataCatalog(CatalogFinder):
    platform = BuiltinFinder.SOCRATA.value
    host = "api.us.socrata.com"
    endpoint = "https://api.us.socrata.com/api/catalog/v1"

    def request_params(self, params: Params) -> Params:
        return {
            **super().request_params(params),
            "limit": PAGE_SIZE,
            "offset": integer_value(params.get("cursor", 0)),
            "order": "dataset_id",
        }

    def parse(self, document: Params, params: Params) -> Page:
        rows = array_value(document.get("results"))
        total = integer_value(document.get("resultSetSize"))
        offset = integer_value(params.get("cursor", 0))
        records = []
        for raw in rows:
            row = object_value(raw)
            resource = object_value(row.get("resource"))
            if resource.get("type") != "dataset":
                continue
            metadata = object_value(row.get("metadata"))
            title = string_value(resource.get("name"))
            domain = string_value(metadata.get("domain"))
            identifier = string_value(resource.get("id"))
            if not re.fullmatch(r"[a-z0-9]{4}-[a-z0-9]{4}", identifier):
                raise ShapeError("Socrata dataset ID is invalid")
            if not re.fullmatch(r"[a-zA-Z0-9.-]+", domain):
                raise ShapeError("Socrata publisher domain is invalid")
            url = f"https://{domain}/api/views/{identifier}"
            records.append(
                Record(
                    url,
                    title,
                    f"{title} {optional_text(resource.get('description'))}",
                    "socrata",
                    domains=[f"https://{domain}"],
                    config={"domain": domain, "dataset_id": identifier},
                )
            )
        cursor = offset + len(rows)
        if not rows and offset < total:
            raise ShapeError("Socrata returned an empty page before resultSetSize")
        return Page(
            records, cursor if cursor < total else None, total, total >= SEARCH_WINDOW
        )


class ArcGISOnline(CatalogFinder):
    platform = BuiltinFinder.ARCGIS_ONLINE.value
    host = "www.arcgis.com"
    endpoint = "https://www.arcgis.com/sharing/rest/search"

    def request_params(self, params: Params) -> Params:
        query = string_value(super().request_params(params)["q"])
        return {
            "q": f'({query}) AND access:public AND (type:"Feature Service" OR type:"Map Service")',
            "f": "json",
            "num": PAGE_SIZE,
            "start": integer_value(params.get("cursor", 1)),
            "sortField": "id",
            "sortOrder": "asc",
        }

    def parse(self, document: Params, params: Params) -> Page:
        rows = array_value(document.get("results"))
        total = integer_value(document.get("total"))
        next_start = document.get("nextStart")
        if type(next_start) is not int:
            raise ShapeError("ArcGIS response requires nextStart")
        start = integer_value(params.get("cursor", 1))
        if next_start != -1 and (next_start <= start or not rows):
            raise ShapeError("ArcGIS pagination did not advance")
        if total < SEARCH_WINDOW and next_start == -1 and start - 1 + len(rows) < total:
            raise ShapeError("ArcGIS ended pagination before the reported total")
        records = []
        for raw in rows:
            row = object_value(raw)
            if row.get("type") not in {"Feature Service", "Map Service"}:
                continue
            title = string_value(row.get("title"))
            identifier = string_value(row.get("id"))
            url = optional_text(row.get("url"))
            if not url:
                continue
            text = f"{title} {optional_text(row.get('description'))} {optional_text(row.get('accessInformation'))}"
            records.append(
                Record(url, title, text, "arcgis", config={"item_id": identifier})
            )
        return Page(
            records,
            next_start if next_start != -1 else None,
            total,
            total >= SEARCH_WINDOW,
        )


class ArcGISHub(CatalogFinder):
    platform = BuiltinFinder.ARCGIS_HUB.value
    host = "hub.arcgis.com"
    endpoint = "https://hub.arcgis.com/api/search/v1/collections/dataset/items"
    content_type = "application/geo+json"

    def request_params(self, params: Params) -> Params:
        return {
            **super().request_params(params),
            "limit": PAGE_SIZE,
            "startindex": integer_value(params.get("cursor", 1)),
            "filter": "access='public'",
        }

    def parse(self, document: Params, params: Params) -> Page:
        if document.get("type") != "FeatureCollection":
            raise ShapeError("Hub response requires a FeatureCollection")
        rows = array_value(document.get("features"))
        if integer_value(document.get("numberReturned")) != len(rows):
            raise ShapeError("Hub numberReturned does not match its features")
        total = (
            integer_value(document["numberMatched"])
            if "numberMatched" in document
            else None
        )
        start = integer_value(params.get("cursor", 1))
        records = []
        for raw in rows:
            feature = object_value(raw)
            properties = object_value(feature.get("properties"))
            title = string_value(properties.get("title"))
            url = optional_text(properties.get("url"))
            platform = (
                "arcgis" if re.search(r"/(?:Feature|Map)Server(?:/|$)", url) else None
            )
            if not url:
                identifier = string_value(properties.get("id"))
                if not re.fullmatch(r"[a-fA-F0-9]{32}", identifier):
                    raise ShapeError("Hub item ID is invalid")
                url = f"https://www.arcgis.com/home/item.html?id={identifier}"
            text = f"{title} {optional_text(properties.get('description'))} {optional_text(properties.get('accessInformation'))}"
            records.append(Record(url, title, text, platform))
        next_start = start + len(rows)
        if not rows and total is not None and start <= total:
            raise ShapeError("Hub returned an empty page before numberMatched")
        has_more = next_start <= total if total is not None else len(rows) == PAGE_SIZE
        capped = (
            total >= SEARCH_WINDOW if total is not None else next_start > SEARCH_WINDOW
        )
        return Page(records, next_start if has_more else None, total, capped)


class DataGov(CatalogFinder):
    platform = BuiltinFinder.DATA_GOV.value
    host = "api.gsa.gov"
    endpoint = "https://api.gsa.gov/technology/datagov/v4/search"

    def request_params(self, params: Params) -> Params:
        request = {**super().request_params(params), "per_page": PAGE_SIZE}
        if "cursor" in params:
            request["after"] = string_value(params["cursor"])
        return request

    def parse(self, document: Params, params: Params) -> Page:
        rows = array_value(document.get("results"))
        cursor = document.get("after")
        if cursor is not None:
            cursor = string_value(cursor)
            if cursor == params.get("cursor") or not rows:
                raise ShapeError("Data.gov pagination did not advance")
        records = []
        for raw in rows:
            row = object_value(raw)
            title = string_value(row.get("title"))
            dcat = object_value(row["dcat"]) if "dcat" in row else {}
            publisher = optional_text(row.get("publisher"))
            text = f"{title} {optional_text(row.get('description'))} {publisher}"
            url = row.get("landingPage") or dcat.get("landingPage")
            if url:
                records.append(Record(string_value(url), title, text, None))
            elif row.get("slug"):
                slug = string_value(row["slug"])
                if not re.fullmatch(r"[a-zA-Z0-9_-]+", slug):
                    raise ShapeError("Data.gov dataset slug is invalid")
                records.append(
                    Record(
                        f"https://catalog.data.gov/dataset/{slug}", title, text, None
                    )
                )
            for distribution in array_value(dcat.get("distribution", [])):
                resource = object_value(distribution)
                url = resource.get("accessURL") or resource.get("downloadURL")
                if url:
                    target = string_value(url)
                    guess = (
                        "arcgis"
                        if re.search(
                            r"/(?:Feature|Map)Server(?:/|$)", urlsplit(target).path
                        )
                        else None
                    )
                    records.append(Record(target, title, text, guess))
        return Page(records, cursor)


def catalog_finders(
    issuers: Sequence[IssuerIdentity], permit_types: Sequence[str]
) -> tuple[SocrataCatalog, ArcGISOnline, ArcGISHub, DataGov]:
    index = IssuerIndex(issuers)
    return (
        SocrataCatalog(index, permit_types),
        ArcGISOnline(index, permit_types),
        ArcGISHub(index, permit_types),
        DataGov(index, permit_types),
    )
