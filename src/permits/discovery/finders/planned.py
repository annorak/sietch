"""F5 searches publication routes and conservatively classifies record leads."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import BinaryIO, Literal, Protocol, cast
from urllib.parse import urlsplit

from bs4 import BeautifulSoup
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from permits.core.discovery import FinderBudgetExceeded, is_public_discovery_host
from permits.core.models import (
    Fetched,
    Json,
    Outcome,
    Params,
    ProbeResult,
    ProviderRequest,
    Source,
    Task,
    TaskSpec,
)
from permits.discovery.finders import Finder, FinderBatch, Record
from permits.discovery.finders.matching import IssuerIdentity, IssuerIndex, public_url
from permits.fetch.errors import BlockedError, GoneError, ShapeError, TemporaryError
from permits.fetch.fetcher import Fetcher

PROMPT_VERSION = "permit-source-v1"
MAX_RESULTS = 20
MAX_PAGE_BYTES = 2 * 1024 * 1024


def _validate_page(body: BinaryIO) -> None:
    if len(body.read(MAX_PAGE_BYTES + 1)) > MAX_PAGE_BYTES:
        raise ShapeError("F5 lead page exceeds the two MiB limit")


class Classification(BaseModel):
    """The complete classifier output. Unknown issuer identity is explicit."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    is_permit_source: bool
    issuer_match: bool | None
    platform: (
        Literal[
            "accela",
            "arcgis",
            "bulk_file",
            "ckan",
            "directory_index",
            "energov",
            "html_table",
            "opengov",
            "pdf_listing",
            "socrata",
        ]
        | None
    )
    confidence: float = Field(ge=0, le=1, allow_inf_nan=False)
    reason: str = Field(min_length=1, max_length=2_000)


@dataclass(frozen=True)
class SearchHit:
    url: str
    title: str
    snippet: str


@dataclass(frozen=True)
class SearchResponse:
    hits: Sequence[SearchHit]
    fetched: Fetched | None
    request_evidence: Params


@dataclass(frozen=True)
class ClassificationResponse:
    value: Params
    fetched: Fetched


class SearchProvider(Protocol):
    host: str
    request: ProviderRequest

    def search(self, query: str, fetch: Fetcher) -> SearchResponse: ...


class LLMClassifier(Protocol):
    model: str
    prompt_version: str
    request: ProviderRequest

    def classify(
        self, query: str, hit: SearchHit, fetch: Fetcher
    ) -> ClassificationResponse: ...


class SearchLlmFinder(Finder):
    platform = "finder-search-llm"
    version = "1"
    host = "localhost"

    def __init__(
        self,
        issuers: Sequence[IssuerIdentity] | IssuerIndex = (),
        permit_types: Sequence[str] = (),
        search: SearchProvider | None = None,
        classifier: LLMClassifier | None = None,
        *,
        active_cells: Mapping[str, Sequence[str]] | None = None,
    ) -> None:
        super().__init__(issuers, permit_types)
        self.search = search
        self.classifier = classifier
        self.active_cells = active_cells
        if search is not None:
            self.host = search.host

    def probe(self, url: str, fetch: Fetcher) -> ProbeResult:
        raise ValueError("Search discovery is a finder, not a permit portal")

    def plan(self, source: Source) -> list[TaskSpec]:
        cells = (
            self.active_cells
            if self.active_cells is not None
            else {identifier: self.permit_types for identifier in self.index.issuers}
        )
        return [
            TaskSpec(
                "issuer_search",
                {"issuer_id": identifier, "permit_type": code},
                lane="discovery",
                scope="item",
                host=self.host,
            )
            for identifier, codes in cells.items()
            for code in codes
        ]

    def extract(self, task: Task, fetch: Fetcher) -> FinderBatch:
        identifier = task.params.get("issuer_id")
        code = task.params.get("permit_type")
        if (
            task.kind != "issuer_search"
            or not isinstance(identifier, str)
            or not isinstance(code, str)
        ):
            raise ShapeError("F5 requires issuer_search, issuer_id and permit_type")
        if identifier not in self.index.issuers or code not in self.permit_types:
            raise ShapeError("F5 references an unknown issuer or permit type")
        if self.search is None or self.classifier is None:
            raise BlockedError(
                "F5 search and classifier providers are not configured; search remains incomplete"
            )
        issuer = self.index.issuers[identifier]
        query = f"{issuer.name} {issuer.state_code or ''} {code.replace('_', ' ')} permit records"
        with fetch.provider_scope(self.search.request):
            response = self.search.search(query, fetch)
        if len(response.hits) > MAX_RESULTS:
            raise ShapeError("F5 provider exceeded the bounded search result count")
        counts = {
            "observed": len(response.hits),
            "nonpublic_url": 0,
            "duplicate_url": 0,
            "not_permit_source": 0,
            "issuer_mismatch": 0,
        }
        records = []
        seen = set()
        observations: list[Json] = []
        failures: list[Json] = []
        outcome = Outcome.DONE
        note = ""
        for hit in response.hits:
            if not public_url(hit.url) or not is_public_discovery_host(
                urlsplit(hit.url).hostname or ""
            ):
                counts["nonpublic_url"] += 1
                continue
            if hit.url in seen:
                counts["duplicate_url"] += 1
                continue
            seen.add(hit.url)
            try:
                with fetch.with_policy("crawl"):
                    page = fetch.get(
                        hit.url,
                        validate=_validate_page,
                        expected_content_type=(
                            "text/html",
                            "application/xhtml+xml",
                            "text/plain",
                            "text/csv",
                            "application/json",
                        ),
                    )
                page.body.seek(0)
                page_html = page.body.read(16_000).decode("utf-8", errors="replace")
                parser = BeautifulSoup(page_html, "html.parser")
                for hidden in parser(["script", "style"]):
                    hidden.decompose()
                text = parser.get_text(" ", strip=True)
                independent_hit = SearchHit(hit.url, "", text[:8_000])
                with fetch.provider_scope(self.classifier.request):
                    classified = self.classifier.classify(query, independent_hit, fetch)
            except FinderBudgetExceeded as error:
                failures.append({"url": hit.url, "reason": str(error)})
                outcome, note = Outcome.CAPPED, str(error)
                break
            except (BlockedError, GoneError, ShapeError, TemporaryError) as error:
                failures.append({"url": hit.url, "reason": str(error)})
                continue
            try:
                value = Classification.model_validate(classified.value)
            except ValidationError:
                failures.append(
                    {
                        "url": hit.url,
                        "reason": "F5 classifier violated the fixed response schema",
                        "classifier_fetch_id": str(classified.fetched.fetch_id),
                    }
                )
                continue
            evidence: Params = {
                "classifier_fetch_id": str(classified.fetched.fetch_id),
                "classifier_sha256": classified.fetched.sha256,
                "query": query,
                "cited_result_urls": [hit.url],
                "model": self.classifier.model,
                "prompt_version": self.classifier.prompt_version,
                "classification": value.model_dump(mode="json"),
                "page_fetch_id": str(page.fetch_id),
                "page_sha256": page.sha256,
                "search_request": response.request_evidence,
            }
            if response.fetched is not None:
                evidence.update(
                    search_fetch_id=str(response.fetched.fetch_id),
                    search_sha256=response.fetched.sha256,
                )
            observations.append({"url": hit.url, **evidence})
            if not value.is_permit_source and value.confidence >= 0.8:
                counts["not_permit_source"] += 1
                continue
            if value.issuer_match is False and value.confidence >= 0.8:
                counts["issuer_mismatch"] += 1
                continue
            candidate = self._candidate(
                Record(
                    url=hit.url,
                    title="",
                    text=text,
                    platform=value.platform,
                    evidence=evidence,
                    evidence_urls=[hit.url],
                    confidence=value.confidence,
                )
            )
            if candidate.issuer_id not in {None, identifier}:
                counts["issuer_mismatch"] += 1
                continue
            needs_review = (
                not value.is_permit_source
                or value.issuer_match is not True
                or candidate.issuer_id is None
                or candidate.confidence is None
                or candidate.confidence < 0.8
                or (identifier, code) not in candidate.cells
            )
            records.append(
                replace(
                    candidate,
                    status="needs_review" if needs_review else "new",
                    cells=[
                        cell for cell in candidate.cells if cell == (identifier, code)
                    ],
                )
            )
        report: Params = {
            "search_request": response.request_evidence,
            "query": query,
            "counts": cast(Json, counts),
            "classifications": observations,
            "failures": failures,
        }
        if response.fetched is not None:
            report.update(
                search_fetch_id=str(response.fetched.fetch_id),
                search_sha256=response.fetched.sha256,
            )
        return FinderBatch(
            records,
            report=report,
            outcome=Outcome.RETRY if failures and outcome == Outcome.DONE else outcome,
            note=note or ("F5 lead checks remain incomplete" if failures else ""),
        )
