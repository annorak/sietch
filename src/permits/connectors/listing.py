"""Configuration and pagination shared by public HTML listings."""

from typing import Annotated, Self, cast
from urllib.parse import urljoin, urlsplit, urlunsplit

import soupsieve
from bs4 import BeautifulSoup
from pydantic import AfterValidator, BaseModel, ConfigDict, Field

from permits.core.html import publisher_heading
from permits.core.models import Params, Source, Task, TaskSpec
from permits.fetch.errors import ShapeError


def listing_publisher(soup: BeautifulSoup) -> str | None:
    heading = publisher_heading(
        [h.get_text(" ", strip=True) for h in soup.select("title,h1")]
    )
    if heading:
        return heading
    site = soup.select_one('head meta[name="publisher" i][content]') or soup.select_one(
        'head meta[property="og:site_name"][content]'
    )
    return site.get_attribute_list("content")[0] if site else None


def http_url(value: str) -> str:
    """Validate a fetch target and discard the fragment, which is never sent."""
    url = urlsplit(value)
    if (
        url.scheme not in {"http", "https"}
        or not url.hostname
        or url.username is not None
        or "\\" in value
        or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value)
    ):
        raise ValueError("Expected an absolute HTTP or HTTPS URL without credentials")
    host = f"[{url.hostname}]" if ":" in url.hostname else url.hostname
    if url.port is not None and url.port != (443 if url.scheme == "https" else 80):
        host = f"{host}:{url.port}"
    return urlunsplit((url.scheme, host, url.path or "/", url.query, ""))


def _css_selector(value: str) -> str:
    try:
        soupsieve.compile(value)
    except (soupsieve.SelectorSyntaxError, NotImplementedError) as error:
        raise ValueError(f"Invalid CSS selector {value!r}: {error}") from error
    return value


CssSelector = Annotated[str, AfterValidator(_css_selector)]


class ListingConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    url: Annotated[str, AfterValidator(http_url)]
    tier2: Params | None = Field(default=None, exclude_if=lambda value: value is None)

    @classmethod
    def from_source(cls, source: Source) -> Self:
        # Verification saves these observations alongside the connector settings.
        evidence = {
            "base_url",
            "coverage_text",
            "final_url",
            "issuer_match_score",
            "observed_issuer",
            "permit_type_evidence",
        }
        config = {k: v for k, v in source.config.items() if k not in evidence}
        try:
            return cls.model_validate(config)
        except ValueError as error:
            raise ShapeError(
                f"Invalid {source.platform} source config: {error}"
            ) from error


def document_base(soup: BeautifulSoup, page_url: str) -> str:
    base = soup.select_one("base[href]")
    if base is None:
        return page_url
    try:
        return http_url(urljoin(page_url, str(base["href"])))
    except ValueError as error:
        raise ShapeError("Invalid HTML base URL") from error


def next_page(soup: BeautifulSoup, selector: str | None, page_url: str) -> str | None:
    if selector is None:
        return None
    targets = set()
    base = document_base(soup, page_url)
    try:
        current = urlsplit(http_url(page_url))
        for anchor in soup.select(selector):
            href = anchor.get("href")
            if anchor.name != "a" or not isinstance(href, str) or not href.strip():
                raise ShapeError("Next-page selector must match a link with an href")
            target = http_url(urljoin(base, href.strip()))
            linked = urlsplit(target)
            if (linked.scheme, linked.netloc) != (current.scheme, current.netloc):
                raise ShapeError("Next-page link leaves the listing origin")
            if linked == current:
                raise ShapeError("Next-page link points to the current page")
            targets.add(target)
    except ValueError as error:
        raise ShapeError(f"Invalid pagination URL: {error}") from error
    if len(targets) > 1:
        raise ShapeError("Next-page selector matched more than one destination")
    return next(iter(targets), None)


class PaginatedListingConfig(ListingConfig):
    next_selector: CssSelector | None = None
    max_pages: int = Field(default=100, ge=1, le=10000)

    def first_page(self) -> TaskSpec:
        return TaskSpec(
            kind="page",
            params={"url": self.url, "visited": []},
            host=urlsplit(self.url).hostname,
        )

    def page_url(self, url: str) -> str:
        try:
            canonical = http_url(url)
        except ValueError as error:
            raise ShapeError("Invalid listing page URL") from error
        if urlsplit(canonical)[:2] != urlsplit(self.url)[:2]:
            raise ShapeError("Listing page leaves the configured origin")
        return canonical

    def page_request(self, task: Task) -> tuple[str, list[str]]:
        url, visited = task.params.get("url"), task.params.get("visited")
        if (
            task.kind != "page"
            or not isinstance(url, str)
            or not isinstance(visited, list)
        ):
            raise ShapeError("Expected a page task with a URL and visited URL history")
        if not all(isinstance(item, str) for item in visited):
            raise ShapeError("Invalid listing pagination history")
        url = self.page_url(url)
        if url in visited or len(visited) >= self.max_pages:
            raise ShapeError("Listing pagination repeats a URL or exceeds max_pages")
        return url, cast(list[str], visited)

    def continuation(
        self,
        task: Task,
        soup: BeautifulSoup,
        final_url: str,
        visited: list[str],
        *,
        page_state: Params | None = None,
    ) -> list[TaskSpec]:
        # Each entry is the final URL of one fetched page, including after redirects.
        current = self.page_url(final_url)
        if current in visited:
            raise ShapeError("Listing pagination redirects to a visited page")
        following = next_page(soup, self.next_selector, current)
        if following is None:
            return []
        if (
            following == task.params["url"]
            or following in visited
            or len(visited) + 1 >= self.max_pages
        ):
            raise ShapeError("Listing pagination repeats a URL or exceeds max_pages")
        params: Params = {"url": following, "visited": [*visited, current]}
        if page_state:
            params.update(page_state)
        return [
            TaskSpec(
                kind="page",
                params=params,
                scope="item",
                lane=task.lane,
                host=urlsplit(following).hostname,
                priority=task.priority,
            )
        ]
