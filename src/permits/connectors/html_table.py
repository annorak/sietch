"""Archive public permit tables with bounded selector-driven pagination."""

import re
from typing import BinaryIO

from bs4 import BeautifulSoup
from pydantic import Field, field_validator

from permits.connectors.listing import CssSelector, PaginatedListingConfig, next_page
from permits.core.config import load_settings
from permits.core.html import publisher_heading
from permits.core.models import (
    Fetched,
    Outcome,
    ProbeResult,
    Result,
    Source,
    Task,
    TaskSpec,
)
from permits.fetch.errors import ShapeError
from permits.fetch.fetcher import Fetcher

platform = "html_table"
version = "2"


class HtmlTableConfig(PaginatedListingConfig):
    """Reviewed selectors for one public table and its pagination chain."""

    table_selector: CssSelector = "table"
    next_selector: CssSelector | None = 'a[rel~="next"]'
    required_headers: list[str] = Field(default_factory=list)
    empty_selector: CssSelector | None = None

    @field_validator("required_headers")
    @classmethod
    def check_required_headers(cls, headers: list[str]) -> list[str]:
        normalized = [" ".join(header.casefold().split()) for header in headers]
        if not all(normalized) or len(set(normalized)) != len(normalized):
            raise ValueError("Required headers must be nonempty and unique")
        return headers


def _table(
    body: BinaryIO, config: HtmlTableConfig
) -> tuple[BeautifulSoup, list[str], int]:
    body.seek(0)
    soup = BeautifulSoup(body.read(), "html.parser")
    tables = soup.select(config.table_selector)
    if len(tables) != 1 or tables[0].name != "table":
        raise ShapeError("Expected exactly one permit table matching table_selector")
    table = tables[0]
    if table.find("table") is not None:
        raise ShapeError("Nested tables are not supported")
    rows = [row for row in table.find_all("tr") if row.find_parent("tfoot") is None]
    header_rows = [row for row in rows if row.find("th") is not None]
    if len(header_rows) != 1:
        raise ShapeError("Expected one table header row")
    headers = [cell.get_text(" ", strip=True) for cell in header_rows[0].find_all("th")]
    normalized = [" ".join(header.casefold().split()) for header in headers]
    if not headers or len(set(normalized)) != len(headers) or not all(normalized):
        raise ShapeError("Expected nonempty unique table headers")
    required = [
        " ".join(header.casefold().split()) for header in config.required_headers
    ]
    if required:
        if not set(required) <= set(normalized):
            raise ShapeError("Missing configured permit table headers")
    elif not any(re.search(r"\bpermit\b", header) for header in normalized):
        raise ShapeError("No permit header; configure reviewed required_headers")
    count = 0
    for row in rows:
        if row is header_rows[0]:
            continue
        cells = row.find_all("td", recursive=False)
        if len(cells) != len(headers) or not any(
            cell.get_text(strip=True) for cell in cells
        ):
            raise ShapeError("Malformed or ambiguous permit data row")
        if any(
            cell.get("colspan", "1") != "1" or cell.get("rowspan", "1") != "1"
            for cell in cells
        ):
            raise ShapeError("Spanning table cells cannot be counted as permits")
        count += 1
    if not count and (
        config.empty_selector is None or not soup.select(config.empty_selector)
    ):
        raise ShapeError("Empty table lacks a configured explicit empty-state marker")
    return soup, headers, count


def _read(
    url: str, config: HtmlTableConfig, fetch: Fetcher
) -> tuple[Fetched, tuple[BeautifulSoup, list[str], int]]:
    parsed: list[tuple[BeautifulSoup, list[str], int]] = []
    page = fetch.get(
        url,
        expected_content_type=("text/html", "application/xhtml+xml"),
        validate=lambda body: parsed.append(_table(body, config)),
    )
    config.page_url(page.final_url)
    return page, parsed[0]


def probe_configured(config: HtmlTableConfig, fetch: Fetcher) -> ProbeResult:
    """Probe reviewed selectors; row count describes only the first page."""
    page, (soup, headers, count) = _read(config.url, config, fetch)
    next_page(soup, config.next_selector, page.final_url)
    issuer = publisher_heading(
        [
            heading.get_text(" ", strip=True)
            for heading in soup.find_all(["h1", "title"])
        ]
    )
    normalized = config.model_dump(mode="json")
    normalized["url"] = page.final_url
    normalized["required_headers"] = config.required_headers or headers
    return ProbeResult(
        ok=True,
        platform=platform,
        config=normalized,
        access="public",
        issuer_hint=issuer,
        earliest_date=None,
        reported_total=None,
        notes=f"Public table with {count} first-page rows. Review pagination, publisher, and date coverage.",
    )


def probe(url: str, fetch: Fetcher) -> ProbeResult:
    """Recognize one public table with a permit header using default selectors."""
    return probe_configured(HtmlTableConfig(url=url), fetch)


def plan(source: Source) -> list[TaskSpec]:
    """Plan the first page; later URLs come only from validated next links."""
    config = HtmlTableConfig.from_source(source)
    if source.date_from and source.date_from > load_settings().backfill_as_of:
        return []
    return [config.first_page()]


def run(task: Task, fetch: Fetcher) -> Result:
    """Save one page and hand off one finite, nonrepeating continuation."""
    config = HtmlTableConfig.from_source(task.source)
    if task.source.date_from and task.source.date_from > load_settings().backfill_as_of:
        raise ShapeError("Table source starts after BACKFILL_AS_OF")
    url, visited = config.page_request(task)
    page, (soup, headers, count) = _read(url, config, fetch)
    if task.params.get("headers", headers) != headers:
        raise ShapeError("Table headers changed during pagination")
    children = config.continuation(
        task, soup, page.final_url, visited, page_state={"headers": [*headers]}
    )
    if task.expected_count is not None and count != task.expected_count:
        raise ShapeError(f"Expected {task.expected_count} table rows, received {count}")
    return Result(
        Outcome.DONE,
        next_tasks=children,
        saved_count=count,
        expected_count=task.expected_count,
    )
