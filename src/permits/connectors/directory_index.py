"""Scoped traversal of public Apache and nginx directory indexes."""

import re
from collections import Counter
from typing import BinaryIO
from urllib.parse import unquote, urljoin, urlsplit

from bs4 import BeautifulSoup
from pydantic import Field, field_validator

from permits.connectors.listing import ListingConfig, document_base, http_url
from permits.core.config import load_settings
from permits.core.html import publisher_heading
from permits.core.models import Outcome, ProbeResult, Result, Source, Task, TaskSpec
from permits.fetch.errors import ShapeError
from permits.fetch.fetcher import Fetcher
from permits.fetch.validators import (
    ValidateAtUrl,
    Validator,
    validate_bulk_file,
    validate_pdf,
)

platform = "directory_index"
version = "4"
task_budgets = {"file": 6 * 60 * 60}
_FORMATS = {"pdf", "csv", "xls", "xlsx", "zip"}


def _url(value: str) -> str:
    parsed = urlsplit(value)
    _ = parsed.port
    path = unquote(parsed.path)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.query
        or parsed.fragment
        or any(char.isspace() for char in value)
        or "\\" in path
        or any(part in {".", ".."} for part in path.split("/"))
        or unquote(path) != path
    ):
        raise ValueError(
            "Expected an absolute HTTP directory URL without queries or traversal"
        )
    return value


class DirectoryIndexConfig(ListingConfig):
    """Source configuration for a bounded public directory tree."""

    publisher_page: str | None = None
    filename_pattern: str = r"(?i)\.(?:pdf|csv|xls|xlsx|zip)$"
    max_depth: int = Field(default=3, ge=0, le=20, strict=True)

    @field_validator("url")
    @classmethod
    def check_url(cls, value: str) -> str:
        value = _url(value)
        if not urlsplit(value).path.endswith("/"):
            raise ValueError("Directory URL must end in a slash")
        return value

    @field_validator("publisher_page")
    @classmethod
    def check_publisher_page(cls, value: str | None) -> str | None:
        return http_url(value) if value is not None else None

    @field_validator("filename_pattern")
    @classmethod
    def check_pattern(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Filename pattern must be a nonempty regular expression")
        try:
            re.compile(value)
        except re.error as error:
            raise ValueError("Invalid filename regular expression") from error
        return value


def _index(body: BinaryIO) -> BeautifulSoup:
    soup = BeautifulSoup(body.read(), "html.parser")
    if not any(
        heading.get_text(" ", strip=True).lower().startswith("index of /")
        for heading in soup.select("title, h1")
    ) or not soup.select("pre, table, ul"):
        raise ShapeError("Expected an Apache/nginx directory index heading and listing")
    return soup


def _relative(root: str, target: str) -> str:
    try:
        _url(target)
    except ValueError as error:
        raise ShapeError("Invalid directory task URL") from error
    base, child = urlsplit(root), urlsplit(target)
    if (base.scheme, base.netloc) != (child.scheme, child.netloc):
        raise ShapeError("Directory URL escaped the configured origin")
    base_path, child_path = unquote(base.path), unquote(child.path)
    if not child_path.startswith(base_path):
        raise ShapeError("Directory URL escaped the configured tree")
    return child_path[len(base_path) :]


def _children(
    soup: BeautifulSoup, url: str, config: DirectoryIndexConfig
) -> tuple[list[TaskSpec], dict[str, int]]:
    children: dict[str, TaskSpec] = {}
    exclusions: Counter[str] = Counter()
    parent_path = unquote(urlsplit(url).path)
    base = document_base(soup, url)
    for anchor in soup.select("pre a[href], table a[href], ul a[href]"):
        href = str(anchor["href"])
        try:
            target = urljoin(base, href)
            relative = _relative(config.url, target)
        except (ValueError, ShapeError):
            exclusions["excluded_links_outside_tree_or_invalid_url"] += 1
            continue
        path = unquote(urlsplit(target).path)
        # Only immediate children can be owned by this directory task.
        tail = path[len(parent_path) :] if path.startswith(parent_path) else ""
        if not tail or "/" in tail.rstrip("/"):
            exclusions["excluded_links_nonchild"] += 1
            continue
        is_directory = path.endswith("/")
        if is_directory:
            if len(relative.rstrip("/").split("/")) > config.max_depth:
                exclusions["excluded_links_depth"] += 1
                continue
        elif not re.search(config.filename_pattern, tail):
            exclusions["excluded_links_filename_pattern"] += 1
            continue
        if path in children:
            exclusions["excluded_links_duplicate"] += 1
            continue
        children[path] = TaskSpec(
            kind="directory" if is_directory else "file",
            scope="item",
            params={"url": target},
            host=urlsplit(target).hostname,
        )
    return list(children.values()), dict(exclusions)


def _fetch_index(url: str, fetch: Fetcher) -> BeautifulSoup:
    parsed: list[BeautifulSoup] = []

    def validate(body: BinaryIO) -> None:
        parsed.append(_index(body))

    page = fetch.get(url, validate=validate, expected_content_type="text/html")
    if page.final_url != url:
        raise ShapeError(
            "Directory index redirected; configure its final URL after review"
        )
    return parsed[0]


def _validate_archive(body: BinaryIO) -> None:
    prefix = body.read(8192).lstrip()
    if (
        not prefix
        or re.search(
            rb"(?i)<!doctype\s+html|<(?:html|head|body|title|form|script|div|h1|error)\b",
            prefix,
        )
        or re.match(
            rb"(?i)(?:error\b|not found\b|access denied\b|forbidden\b|permission denied\b)",
            prefix,
        )
        or (
            prefix.startswith(b"{")
            and re.search(rb'"(?:error|errors)"\s*:|"success"\s*:\s*false', prefix)
        )
    ):
        raise ShapeError("Expected a nonempty archive file, not an HTML/error response")


def probe(url: str, fetch: Fetcher) -> ProbeResult:
    """Recognize an index without inventing record counts or date coverage."""
    try:
        config = DirectoryIndexConfig(url=url)
    except ValueError as error:
        raise ShapeError(f"Invalid directory URL: {error}") from error
    return probe_configured(config, fetch)


def _fetch_publisher(page_url: str, directory: str, fetch: Fetcher) -> str:
    issuer: str

    def validate(body: BinaryIO, final_url: str) -> None:
        nonlocal issuer
        soup = BeautifulSoup(body.read(), "html.parser")
        heading = publisher_heading(
            [item.get_text(" ", strip=True) for item in soup.select("title, h1, h2")]
        )
        if heading is None:
            raise ShapeError(
                "Publisher page lacks an independently observed issuer heading"
            )
        base = document_base(soup, final_url)
        for anchor in soup.select("a[href]"):
            try:
                if http_url(urljoin(base, str(anchor["href"]))) == directory:
                    issuer = heading
                    return
            except ValueError:
                continue
        raise ShapeError(
            "Publisher page must link directly to the configured directory"
        )

    fetch.get(
        page_url, expected_content_type="text/html", validate=ValidateAtUrl(validate)
    )
    return issuer


def probe_configured(config: DirectoryIndexConfig, fetch: Fetcher) -> ProbeResult:
    """Require publisher evidence from the index or a page linking directly to it."""
    url = config.url
    soup = _fetch_index(url, fetch)
    children, _ = _children(soup, url, config)
    issuer = publisher_heading(
        [
            item.get_text(" ", strip=True)
            for item in soup.select("title, h1, h2")
            if not item.get_text(" ", strip=True).lower().startswith("index of ")
        ]
    )
    if issuer is None and config.publisher_page is not None:
        issuer = _fetch_publisher(config.publisher_page, url, fetch)
    return ProbeResult(
        ok=bool(children),
        platform=platform,
        config=config.model_dump(mode="json"),
        access="public",
        issuer_hint=issuer,
        earliest_date=None,
        reported_total=None,
        notes=(
            "Public directory index. Review publisher, filename pattern and date coverage."
            if children
            else "Directory index has no in-scope file or reachable subdirectory evidence."
        ),
    )


def plan(source: Source) -> list[TaskSpec]:
    """Start at the configured root; archive files are indivisible snapshots."""
    config = DirectoryIndexConfig.from_source(source)
    if source.date_from and source.date_from > load_settings().backfill_as_of:
        return []
    return [
        TaskSpec(
            kind="directory",
            params={"url": config.url},
            host=urlsplit(config.url).hostname,
        )
    ]


def run(task: Task, fetch: Fetcher) -> Result:
    """Partition a listing into disjoint children or archive one validated file."""
    config = DirectoryIndexConfig.from_source(task.source)
    if task.source.date_from and task.source.date_from > load_settings().backfill_as_of:
        raise ShapeError("Directory source starts after BACKFILL_AS_OF")
    url = task.params.get("url")
    if not isinstance(url, str):
        raise ShapeError("Directory task requires a URL")
    relative = _relative(config.url, url)
    if task.kind == "file":
        filename = unquote(urlsplit(url).path).rsplit("/", 1)[-1]
        file_format = filename.rsplit(".", 1)[-1].lower()
        if not filename or not re.search(config.filename_pattern, filename):
            raise ShapeError("File does not match the configured filename pattern")
        if len(relative.split("/")) - 1 > config.max_depth:
            raise ShapeError("File exceeds directory depth limit")
        validator: Validator = _validate_archive
        if file_format == "pdf":
            validator = validate_pdf
        elif file_format in _FORMATS:
            validator = validate_bulk_file(file_format)
        page = fetch.get(url, validate=validator)
        if page.final_url != url:
            raise ShapeError("File redirected; review the directory source")
        return Result(Outcome.DONE)
    if task.kind != "directory" or not urlsplit(url).path.endswith("/"):
        raise ShapeError("Expected a directory or file task")
    if relative and len(relative.rstrip("/").split("/")) > config.max_depth:
        raise ShapeError("Directory task exceeds depth limit")
    children, exclusions = _children(_fetch_index(url, fetch), url, config)
    if not children:
        return Result(Outcome.DONE, reconciliation=exclusions)
    return Result(
        Outcome.SPLIT,
        next_tasks=children,
        reconciliation=exclusions,
        note=f"Partitioned listing into {len(children)} immediate file and directory tasks",
    )
