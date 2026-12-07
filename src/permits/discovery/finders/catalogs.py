"""Search one public catalog page per discovery task."""

import json
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import BinaryIO, cast
from urllib.parse import urlsplit

from permits.core.discovery import evidence_urls
from permits.core.models import (
    BuiltinFinder,
    Json,
    Outcome,
    Params,
    ProbeResult,
    Source,
    Task,
    TaskSpec,
)
from permits.discovery.finders import Finder, FinderBatch, Record
from permits.discovery.finders.matching import IssuerIdentity, IssuerIndex, public_url
from permits.fetch.errors import BlockedError, ShapeError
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
class _ParsedRecords:
    records: list[Record]
    failures: list[Params] = field(default_factory=list)


def _collect_rows(
    rows: list[Json], parse: Callable[[Json], _ParsedRecords]
) -> _ParsedRecords:
    collected = _ParsedRecords([])
    for index, raw in enumerate(rows):
        try:
            parsed = parse(raw)
        except ShapeError as error:
            collected.failures.append({"row_index": index, "reason": str(error)})
        else:
            for record in parsed.records:
                if public_url(record.url):
                    collected.records.append(record)
                else:
                    collected.failures.append(
                        {
                            "row_index": index,
                            "reason": "Catalog record URL is invalid or nonpublic",
                        }
                    )
            collected.failures.extend(
                {"row_index": index, **failure} for failure in parsed.failures
            )
    return collected


@dataclass
class Page:
    records: list[Record]
    cursor: str | int | None
    total: int | None = None
    capped: bool = False
    failures: list[Params] = field(default_factory=list)


class CatalogFinder(Finder):
    platform: str
    host: str
    endpoint: str
    version = "3"
    content_type = "application/json"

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

        response = fetch.get(
            self.endpoint,
            params=self.request_params(params),
            validate=validate,
            expected_content_type=self.content_type,
        )
        locations = evidence_urls(response.final_url)
        for record in page.records:
            record.evidence = {"catalog": self.endpoint}
            record.evidence_urls = locations
        return page

    def probe(self, url: str, fetch: Fetcher) -> ProbeResult:
        try:
            page = self._fetch(fetch, {})
        except BlockedError as error:
            return ProbeResult(
                False, self.platform, {}, "login_required", None, None, None, str(error)
            )
        if page.failures:
            raise ShapeError("Catalog probe contains malformed records")
        return ProbeResult(True, self.platform, {}, "public", None, None, page.total)

    def extract(self, task: Task, fetch: Fetcher) -> FinderBatch:
        if task.kind == "catalog_page_failure":
            failures = array_value(task.params.get("failures"))
            if not failures:
                raise ShapeError("Catalog failure task requires row failures")
            return FinderBatch(
                [],
                outcome=Outcome.BROKEN,
                note="Catalog page contains malformed records; review its retained response",
                report={"status": "incomplete", "failures": failures},
            )
        if task.kind not in {"catalog_search", "issuer_search"}:
            raise ShapeError(f"Unsupported catalog task: {task.kind}")
        if task.kind == "issuer_search" and "issuer_id" not in task.params:
            raise ShapeError("issuer_search requires issuer_id")
        page = self._fetch(fetch, task.params)
        batch = FinderBatch(list(page.records))
        if page.failures:
            row_failures: list[Json] = list(page.failures)
            batch.report = {"status": "incomplete", "failures": row_failures}
            batch.next_tasks.append(
                TaskSpec(
                    "catalog_page_failure",
                    {"catalog_task_id": task.task_id, "failures": row_failures},
                    lane="discovery",
                    scope="item",
                    host=self.host,
                )
            )
        if page.capped:
            if task.kind == "catalog_search" and self.index.issuers:
                batch.next_tasks.extend(
                    TaskSpec(
                        "issuer_search",
                        {"issuer_id": issuer_id},
                        lane="discovery",
                        scope="item",
                        host=self.host,
                    )
                    for issuer_id in self.index.issuers
                )
            else:
                batch.outcome = Outcome.BROKEN
                batch.note = "Catalog search reached its result cap; narrow this issuer query or review manually"
            return batch
        if page.cursor is None:
            return batch
        count = integer_value(task.params.get("page", 0)) + 1
        if count >= MAX_PAGES:
            batch.outcome = Outcome.BROKEN
            batch.note = "Catalog pagination safety limit reached; narrow the query"
            return batch
        batch.next_tasks.append(
            TaskSpec(
                task.kind,
                {**task.params, "cursor": page.cursor, "page": count},
                lane="discovery",
                host=self.host,
                scope="item",
            )
        )
        return batch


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
        parsed = _collect_rows(rows, self._record)
        cursor = offset + len(rows)
        if not rows and offset < total:
            raise ShapeError("Socrata returned an empty page before resultSetSize")
        return Page(
            parsed.records,
            cursor if cursor < total else None,
            total,
            total >= SEARCH_WINDOW,
            failures=parsed.failures,
        )

    def _record(self, raw: Json) -> _ParsedRecords:
        row = object_value(raw)
        resource = object_value(row.get("resource"))
        if string_value(resource.get("type")) != "dataset":
            return _ParsedRecords([])
        metadata = object_value(row.get("metadata"))
        title = string_value(resource.get("name"))
        domain = string_value(metadata.get("domain"))
        identifier = string_value(resource.get("id"))
        if not re.fullmatch(r"[a-z0-9]{4}-[a-z0-9]{4}", identifier):
            raise ShapeError("Socrata dataset ID is invalid")
        if not re.fullmatch(r"[a-zA-Z0-9.-]+", domain):
            raise ShapeError("Socrata publisher domain is invalid")
        return _ParsedRecords(
            [
                Record(
                    f"https://{domain}/api/views/{identifier}",
                    title,
                    f"{title} {optional_text(resource.get('description'))}",
                    "socrata",
                    domains=[f"https://{domain}"],
                    config={"domain": domain, "dataset_id": identifier},
                )
            ]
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
        parsed = _collect_rows(rows, self._record)
        return Page(
            parsed.records,
            next_start if next_start != -1 else None,
            total,
            total >= SEARCH_WINDOW,
            failures=parsed.failures,
        )

    def _record(self, raw: Json) -> _ParsedRecords:
        row = object_value(raw)
        if string_value(row.get("type")) not in {"Feature Service", "Map Service"}:
            return _ParsedRecords([])
        title = string_value(row.get("title"))
        identifier = string_value(row.get("id"))
        url = string_value(row.get("url"))
        text = f"{title} {optional_text(row.get('description'))} {optional_text(row.get('accessInformation'))}"
        return _ParsedRecords(
            [Record(url, title, text, "arcgis", config={"item_id": identifier})]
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
        parsed = _collect_rows(rows, self._record)
        next_start = start + len(rows)
        if not rows and total is not None and start <= total:
            raise ShapeError("Hub returned an empty page before numberMatched")
        has_more = next_start <= total if total is not None else len(rows) == PAGE_SIZE
        capped = (
            total >= SEARCH_WINDOW if total is not None else next_start > SEARCH_WINDOW
        )
        return Page(
            parsed.records,
            next_start if has_more else None,
            total,
            capped,
            failures=parsed.failures,
        )

    def _record(self, raw: Json) -> _ParsedRecords:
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
        return _ParsedRecords([Record(url, title, text, platform)])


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
        parsed = _collect_rows(rows, self._record)
        return Page(parsed.records, cursor, failures=parsed.failures)

    def _record(self, raw: Json) -> _ParsedRecords:
        row = object_value(raw)
        title = string_value(row.get("title"))
        dcat = object_value(row["dcat"]) if "dcat" in row else {}
        publisher = optional_text(row.get("publisher"))
        text = f"{title} {optional_text(row.get('description'))} {publisher}"
        records = []
        failures: list[Params] = []
        url = row.get("landingPage") or dcat.get("landingPage")
        if url:
            try:
                target = string_value(url)
                if not public_url(target):
                    raise ShapeError("Data.gov landing URL is invalid or nonpublic")
                records.append(Record(target, title, text, None))
            except ShapeError as error:
                failures.append({"field": "landingPage", "reason": str(error)})
        if not records and row.get("slug"):
            try:
                slug = string_value(row["slug"])
                if not re.fullmatch(r"[a-zA-Z0-9_-]+", slug):
                    raise ShapeError("Data.gov dataset slug is invalid")
                records.append(
                    Record(
                        f"https://catalog.data.gov/dataset/{slug}", title, text, None
                    )
                )
            except ShapeError as error:
                failures.append({"field": "slug", "reason": str(error)})

        def distribution(raw: Json) -> _ParsedRecords:
            resource = object_value(raw)
            target = string_value(
                resource.get("accessURL") or resource.get("downloadURL")
            )
            if not public_url(target):
                raise ShapeError("Data.gov distribution URL is invalid or nonpublic")
            path = urlsplit(target).path
            guess = (
                "arcgis" if re.search(r"/(?:Feature|Map)Server(?:/|$)", path) else None
            )
            return _ParsedRecords([Record(target, title, text, guess)])

        try:
            distributions = array_value(dcat.get("distribution", []))
        except ShapeError as error:
            failures.append({"field": "distribution", "reason": str(error)})
        else:
            parsed = _collect_rows(distributions, distribution)
            records.extend(parsed.records)
            failures.extend(
                {
                    "distribution_index": failure["row_index"],
                    "reason": failure["reason"],
                }
                for failure in parsed.failures
            )
        if not records and not failures:
            raise ShapeError("Data.gov dataset has no published URLs")
        return _ParsedRecords(records, failures)


def catalog_finders(
    issuers: Sequence[IssuerIdentity] | IssuerIndex, permit_types: Sequence[str]
) -> tuple[SocrataCatalog, ArcGISOnline, ArcGISHub, DataGov]:
    index = issuers if isinstance(issuers, IssuerIndex) else IssuerIndex(issuers)
    return (
        SocrataCatalog(index, permit_types),
        ArcGISOnline(index, permit_types),
        ArcGISHub(index, permit_types),
        DataGov(index, permit_types),
    )
