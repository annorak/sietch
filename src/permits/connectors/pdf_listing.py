"""Archive PDF reports linked from a configured public HTML listing."""

from typing import BinaryIO, cast
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup
from pydantic import Field

from permits.connectors.listing import (
    CssSelector,
    PaginatedListingConfig,
    document_base,
    http_url,
    next_page,
)
from permits.core.config import load_settings
from permits.core.html import publisher_heading
from permits.core.models import (
    Outcome,
    Params,
    ProbeResult,
    Result,
    Source,
    Task,
    TaskSpec,
)
from permits.fetch.errors import ShapeError
from permits.fetch.fetcher import Fetcher
from permits.fetch.validators import validate_pdf

platform = "pdf_listing"
version = "3"
task_budgets = {"file": 6 * 60 * 60}


class PdfListingConfig(PaginatedListingConfig):
    """A reviewed listing URL and its report selection rules."""

    link_selector: CssSelector | None = None
    keyword: str | None = Field(default=None, min_length=1)


def _links(soup: BeautifulSoup, config: PdfListingConfig, page_url: str) -> list[str]:
    """Select and validate hrefs once, preserving relative paths for redirects."""
    base = document_base(soup, page_url)
    urls: dict[str, None] = {}
    for link in soup.select(config.link_selector or "a[href]"):
        href = link.get("href")
        if link.name != "a" or not isinstance(href, str) or not href.strip():
            raise ShapeError("PDF selector must select anchors with download URLs")
        if (
            config.keyword
            and config.keyword.casefold()
            not in (link.get_text(" ", strip=True) + " " + href).casefold()
        ):
            continue
        try:
            if config.link_selector is None and not urlsplit(
                href
            ).path.lower().endswith(".pdf"):
                continue
            http_url(urljoin(base, href))
        except ValueError as error:
            raise ShapeError("PDF listing has an invalid download URL") from error
        urls[href] = None
    if not urls:
        raise ShapeError("PDF listing has no matching report links")
    return list(urls)


def _listing(
    config: PdfListingConfig, fetch: Fetcher, url: str
) -> tuple[BeautifulSoup, list[str], str]:
    soup: BeautifulSoup
    links: list[str]

    def validate(body: BinaryIO) -> None:
        nonlocal soup, links
        soup = BeautifulSoup(body.read(), "html.parser")
        if soup.find("html") is None:
            raise ShapeError("Expected a PDF listing HTML document")
        # Validate selection before the response enters raw storage.
        links = _links(soup, config, url)

    page = fetch.get(
        url,
        validate=validate,
        expected_content_type=("text/html", "application/xhtml+xml"),
    )
    final_url = config.page_url(page.final_url)
    base = document_base(soup, final_url)
    urls = list(dict.fromkeys(http_url(urljoin(base, href)) for href in links))
    return soup, urls, final_url


def _probe(config: PdfListingConfig, fetch: Fetcher, *, reviewed: bool) -> ProbeResult:
    soup, urls, final_url = _listing(config, fetch, config.url)
    if reviewed:
        next_page(soup, config.next_selector, final_url)
        fetch.get(urls[0], validate=validate_pdf)
    issuer = publisher_heading(
        [heading.get_text(" ", strip=True) for heading in soup.select("title, h1")]
    )
    return ProbeResult(
        ok=reviewed,
        platform=platform,
        config=cast(
            Params, config.model_copy(update={"url": final_url}).model_dump(mode="json")
        ),
        access="public",
        issuer_hint=issuer,
        earliest_date=None,
        reported_total=None,
        notes=(
            "Listing and one PDF validated; report dates and permit counts require review."
            if reviewed
            else "PDF links found; reviewed selection, publisher and coverage evidence are required."
        ),
    )


def probe(url: str, fetch: Fetcher) -> ProbeResult:
    """Identify a candidate listing without claiming reviewed record access."""
    return _probe(PdfListingConfig(url=url, keyword="permit"), fetch, reviewed=False)


def probe_configured(config: PdfListingConfig, fetch: Fetcher) -> ProbeResult:
    """Validate a reviewed declaration, including a selected report's signature."""
    return _probe(config, fetch, reviewed=True)


def plan(source: Source) -> list[TaskSpec]:
    """Queue the listing; issue dates inside reports remain unknown."""
    config = PdfListingConfig.from_source(source)
    if source.date_from and source.date_from > load_settings().backfill_as_of:
        return []
    return [config.first_page()]


def run(task: Task, fetch: Fetcher) -> Result:
    """Save one page or PDF and return durable child work to the worker."""
    config = PdfListingConfig.from_source(task.source)
    if task.source.date_from and task.source.date_from > load_settings().backfill_as_of:
        raise ShapeError("PDF source starts after BACKFILL_AS_OF")
    if task.kind == "file":
        value = task.params.get("url")
        if not isinstance(value, str):
            raise ShapeError("PDF task requires a URL")
        try:
            url = http_url(value)
        except ValueError as error:
            raise ShapeError("Invalid PDF task URL") from error
        fetch.get(url, validate=validate_pdf)
        return Result(Outcome.DONE)
    url, visited = config.page_request(task)
    soup, urls, final_url = _listing(config, fetch, url)
    children = [
        TaskSpec(
            kind="file",
            scope="item",
            params={"url": item},
            host=urlsplit(item).hostname,
            priority=task.priority,
        )
        for item in urls
    ]
    children.extend(config.continuation(task, soup, final_url, visited))
    return Result(
        Outcome.DONE,
        next_tasks=children,
        note=f"Listing saved; queued {len(urls)} PDF reports",
    )
