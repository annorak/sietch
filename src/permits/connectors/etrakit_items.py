"""Read eTRAKiT permit details and independently archive their published files."""

from datetime import date, datetime
from typing import BinaryIO
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

from bs4 import BeautifulSoup

from permits.core.config import load_settings
from permits.core.models import Outcome, Result, Task, TaskSpec
from permits.fetch.errors import ShapeError
from permits.fetch.fetcher import Fetcher
from permits.fetch.validators import ValidateAtUrl, validate_bulk_file


def _bound_url(search: str, target: str, permit: str, *, file: bool) -> str:
    base, parsed = urlsplit(search), urlsplit(urljoin(search, target))
    suffix = "/search/permit.aspx"
    if not base.path.lower().endswith(suffix):
        raise ShapeError("eTRAKiT item requires the verified permit search URL")
    path = base.path[: -len(suffix)] + ("/viewattachment.aspx" if file else suffix)
    raw = parse_qs(parsed.query, keep_blank_values=True)
    query = {key.lower(): values for key, values in raw.items()}
    required = {"activityno", "group", "key"} if file else {"activityno"}
    if (
        parsed.scheme not in {"http", "https"}
        or parsed[:2] != base[:2]
        or parsed.username is not None
        or parsed.fragment
        or parsed.path.lower() != path.lower()
        or set(query) != required
        or len(raw) != len(query)
        or query.get("activityno") != [permit]
        or any(len(values) != 1 or not values[0] for values in query.values())
        or file
        and query.get("group") != ["PERMIT"]
    ):
        raise ShapeError("eTRAKiT item URL is not a read-only link for this permit")
    return parsed.geturl()


def detail_url(search_url: str, permit_number: str) -> str:
    """Address the exported permit through eTRAKiT's native ActivityNo route."""
    parsed = urlsplit(search_url)
    target = parsed._replace(
        query=urlencode({"ActivityNo": permit_number}), fragment=""
    ).geturl()
    return _bound_url(search_url, target, permit_number, file=False)


def detail_task(parent: Task, permit: str, issued: date) -> TaskSpec:
    search = parent.source.config["search_url"]
    if not isinstance(search, str) or not permit.strip():
        raise ShapeError("eTRAKiT detail requires a search URL and permit number")
    if issued > load_settings().backfill_as_of:
        raise ShapeError("eTRAKiT detail issue date exceeds BACKFILL_AS_OF")
    return TaskSpec(
        "detail",
        {
            "url": detail_url(search, permit),
            "permit_number": permit,
            "issued": issued.isoformat(),
        },
        scope="item",
        host=parent.host,
        lane=parent.lane,
        priority=parent.priority,
    )


def parse_detail(
    body: BinaryIO, final_url: str, search_url: str, permit: str, issued: date
) -> list[tuple[str, str]]:
    """Bind detail identity/date and retain every advertised attachment as work."""
    _bound_url(search_url, final_url, permit, file=False)
    page = BeautifulSoup(body.read(), "html.parser")
    numbers, panels = (
        page.select("#cplMain_lblPermitNo"),
        page.select("#cplMain_UpdatePanelDetail"),
    )
    if (
        len(numbers) != 1
        or numbers[0].get_text(strip=True) != permit
        or len(panels) != 1
    ):
        raise ShapeError("eTRAKiT detail identity or detail panel differs")
    dates = panels[0].select('[id$="lblPermitIssuedDate"]')
    try:
        recorded = (
            datetime.strptime(dates[0].get_text(strip=True), "%m/%d/%Y").date()
            if len(dates) == 1
            else None
        )
    except ValueError as error:
        raise ShapeError("eTRAKiT detail issue date is invalid") from error
    if recorded != issued:
        raise ShapeError("eTRAKiT detail issue date differs from exported record")
    sections = [
        fieldset
        for fieldset in panels[0].select("fieldset")
        if any(
            span.get_text(strip=True) == "Attachments:"
            for span in fieldset.select("span")
        )
    ]
    if not sections:
        fieldsets = panels[0].select("fieldset")
        empty = fieldsets[-1] if fieldsets else None
        if (
            empty is not None
            and not empty.get_text(strip=True)
            and not empty.select("a")
            and len(empty.select("table")) == 1
            and len(empty.select("tr")) == len(empty.select("td")) == 2
            and len(empty.select("span")) == 1
        ):
            return []
    if len(sections) != 1:
        raise ShapeError("eTRAKiT detail has no verified attachment inventory")
    links = []
    for anchor in sections[0].select("a"):
        href = anchor.get("href")
        if not isinstance(href, str):
            raise ShapeError("eTRAKiT attachment is missing its published URL")
        link = _bound_url(search_url, urljoin(final_url, href), permit, file=True)
        name, _, extension = anchor.get_text(strip=True).rpartition(".")
        links.append((link, extension.lower() if name else ""))
    if len({url for url, _ in links}) != len(links):
        raise ShapeError("eTRAKiT attachment section repeats a download link")
    return links


def run_item(task: Task, fetch: Fetcher) -> Result:
    """Item outcomes never contribute permit-row or month counts."""
    search = task.source.config["search_url"]
    target, permit = task.params.get("url"), task.params.get("permit_number")
    if (
        not isinstance(search, str)
        or not isinstance(target, str)
        or not isinstance(permit, str)
        or not permit.strip()
    ):
        raise ShapeError("eTRAKiT item requires URL and permit identity")
    if task.kind not in {"detail", "file"}:
        raise ShapeError("eTRAKiT item kind must be detail or file")
    url = _bound_url(search, target, permit, file=task.kind == "file")
    value = task.params.get("file_format" if task.kind == "file" else "issued")
    if not isinstance(value, str):
        raise ShapeError("eTRAKiT item requires file format or ISO issue date")
    file_validator = validate_bulk_file(value) if task.kind == "file" else None
    try:
        issued = date.fromisoformat(value) if task.kind == "detail" else None
    except ValueError as error:
        raise ShapeError("eTRAKiT detail task issue date is invalid") from error
    if issued is not None and issued > load_settings().backfill_as_of:
        raise ShapeError("eTRAKiT detail issue date exceeds BACKFILL_AS_OF")
    children: list[TaskSpec] = []

    def validate(body: BinaryIO, final_url: str) -> None:
        _bound_url(search, final_url, permit, file=task.kind == "file")
        if {k.lower(): v for k, v in parse_qs(urlsplit(final_url).query).items()} != {
            k.lower(): v for k, v in parse_qs(urlsplit(url).query).items()
        }:
            raise ShapeError("eTRAKiT redirect changed its record or attachment key")
        if file_validator is not None:
            file_validator(body)
            return
        assert issued is not None
        children.extend(
            TaskSpec(
                "file",
                {"url": link, "permit_number": permit, "file_format": extension},
                scope="item",
                host=task.host,
                lane=task.lane,
                priority=task.priority,
            )
            for link, extension in parse_detail(body, final_url, search, permit, issued)
        )

    fetch.get(
        url,
        validate=ValidateAtUrl(validate),
        expected_content_type="text/html" if task.kind == "detail" else None,
    )
    return Result(Outcome.DONE, next_tasks=children)
