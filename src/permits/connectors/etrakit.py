"""Public eTRAKiT permit searches, daily exports and their item tasks."""

import re
from datetime import timedelta
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

from permits.connectors.etrakit_items import detail_task, run_item
from permits.connectors.etrakit_portal import Portal, read_page, search_url
from permits.connectors.listing import http_url
from permits.connectors.window import Window, run_window, split_window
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
from permits.fetch.errors import BlockedError, ShapeError
from permits.fetch.fetcher import Fetcher

platform = "etrakit"
version = "2026.12.7.1"


def _issuer(page: BeautifulSoup) -> str | None:
    notice = page.select_one("#lblDisclaimerFooter")
    if notice:
        text = " ".join(notice.stripped_strings)
        match = re.search(
            r"(?:^|[.]\s+)(?:The\s+)?([^.]+?)\s+makes every effort\b",
            text,
            re.IGNORECASE,
        )
        if match:
            return " ".join(match[1].split()).split(",")[0].strip()
    return publisher_heading(
        [h.get_text(" ", strip=True) for h in page.select("title,h1")]
    )


def _entry(page: BeautifulSoup, final_url: str) -> None:
    if urlsplit(final_url).path.lower().endswith(
        "/search/permit.aspx"
    ) and page.select_one("select[name$=ddSearchBy]"):
        return
    link = page.select_one("a#hlPermitSearch[href]")
    if link is None:
        raise ShapeError("eTRAKiT has no public permit search")
    try:
        target = urlsplit(http_url(urljoin(final_url, str(link["href"]))))
    except ValueError as error:
        raise ShapeError("Invalid eTRAKiT permit-search link") from error
    if target[:2] != urlsplit(final_url)[:2] or not target.path.lower().endswith(
        "/search/permit.aspx"
    ):
        raise ShapeError(
            "eTRAKiT search link does not lead to this portal's permit search"
        )


def _permit_types(page: BeautifulSoup) -> str:
    grid = page.select_one('table[id$="rgSearchRslts_ctl00"]')
    if grid is None:
        return ""
    headers = [h.get_text(" ", strip=True).casefold() for h in grid.select("thead th")]
    if headers.count("permit type") != 1:
        return ""
    column = headers.index("permit type")
    types = set()
    for row in grid.select("tr.rgRow,tr.rgAltRow"):
        cells = row.find_all("td", recursive=False)
        if len(cells) != len(headers):
            raise ShapeError("eTRAKiT permit grid row differs from its headers")
        types.add(cells[column].get_text(" ", strip=True))
    return " ".join(sorted(types))


def probe(url: str, fetch: Fetcher) -> ProbeResult:
    config: Params = {"url": url}
    issuer = None
    try:
        with fetch.form_session():
            page, final = read_page(fetch, http_url(url), _entry)
            issuer = _issuer(page)
            if not urlsplit(final).path.lower().endswith("/search/permit.aspx"):
                link = page.select_one("a#hlPermitSearch[href]")
                assert link is not None
                page, final = read_page(
                    fetch, urljoin(final, str(link["href"])), _entry
                )
                issuer = _issuer(page) or issuer
            canonical = search_url(page, final)
            config = {
                "url": canonical,
                "search_url": canonical,
                "date_field": "Permit_Main.ISSUED",
            }
            portal = Portal(canonical)
            sample_day = load_settings().backfill_as_of
            portal.search(
                fetch, sample_day, initial=page if final == canonical else None
            )
            assert portal.page is not None
            types = _permit_types(portal.page)
            if types:
                config["permit_type_evidence"] = types
            return ProbeResult(
                True,
                platform,
                config,
                "public",
                issuer,
                None,
                None,
                f"Anonymous issue-date search verified on {sample_day}. A reviewed history start is required.",
            )
    except BlockedError as error:
        return ProbeResult(
            False,
            platform,
            config,
            error.access,
            issuer,
            None,
            None,
            str(error),
            blocked_reason=error.outcome_note,
        )
    except ShapeError as error:
        return ProbeResult(
            False, platform, config, "public", issuer, None, None, str(error)
        )


def plan(source: Source) -> list[TaskSpec]:
    if source.date_from is None:
        raise ShapeError("eTRAKiT requires a reviewed date_from")
    if source.config.get("date_field") != "Permit_Main.ISSUED":
        raise ShapeError("eTRAKiT has no verified issue-date search")
    cutoff = load_settings().backfill_as_of
    end = min(source.date_to or cutoff, cutoff)
    days = (
        source.date_from + timedelta(days=i)
        for i in range((end - source.date_from).days + 1)
    )
    return [
        TaskSpec(
            "window",
            {"from": day.isoformat(), "to": day.isoformat()},
            scope="item",
            host=source.host,
        )
        for day in days
    ]


def run(task: Task, fetch: Fetcher) -> Result:
    if task.kind in {"detail", "file"}:
        return run_item(task, fetch)
    if (
        task.kind != "window"
        or task.source.config.get("date_field") != "Permit_Main.ISSUED"
    ):
        raise ShapeError("eTRAKiT requires a verified issue-date window")
    url = task.source.config.get("search_url")
    if not isinstance(url, str) or urlsplit(http_url(url)).hostname != task.host:
        raise ShapeError("eTRAKiT window host differs from its verified permit search")
    try:
        window = Window.from_params(task.params)
    except (TypeError, ValueError) as error:
        raise ShapeError(f"Invalid eTRAKiT window: {error}") from error
    if window.end > load_settings().backfill_as_of:
        raise ShapeError("eTRAKiT window exceeds BACKFILL_AS_OF")
    if window.start != window.end:
        return split_window(
            task, window, None, "eTRAKiT accepts one issue date per search"
        )
    with fetch.form_session():
        portal = Portal(url)
        result = run_window(task, fetch, portal)
        if result.outcome == Outcome.DONE:
            result.next_tasks.extend(
                detail_task(task, number, window.start) for number in portal.permits
            )
        return result
