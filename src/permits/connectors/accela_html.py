"""Read Accela HTML, preserve form state and validate raw record rows."""

import re
from collections import Counter
from collections.abc import Callable
from datetime import date, datetime
from html.parser import HTMLParser
from typing import BinaryIO
from urllib.parse import urljoin, urlsplit

from permits.connectors.window import TruncatedCount, Window
from permits.core.html import PageEvidence
from permits.core.models import Params
from permits.fetch.errors import ShapeError
from permits.fetch.fetcher import Fetcher
from permits.fetch.validators import validate_access


class Page(HTMLParser):
    """Retain WebForms state and visible navigation without executing scripts."""

    def __init__(self, text: str):
        super().__init__()
        self.fields: Params = {}
        self.links: list[tuple[str, str]] = []
        self.action = ""
        self.form_fields: Params | None = None
        self.form_action = ""
        self.form_has_password = False
        self.form_has_record_action = False
        self.has_export_frame = False
        self.export_frame_src: str | None = None
        self.grid_depth = 0
        self.grid_rows: list[list[str]] = []
        self.grid_row: list[str] = []
        self.grid_cell: str | None = None
        self.select: str | None = None
        self.spans: dict[str, str] = {}
        self.span: str | None = None
        self.anchor: str | None = None
        self.label = ""
        self.feed(text)
        for href in re.findall(r"\['URL','([^']*/Cap/CapHome\.aspx[^']*)'\]", text):
            self.links.append((href, "module"))
        evidence = PageEvidence()
        evidence.feed(text)
        self.rows = self.grid_rows or evidence.table_rows
        self.text = " ".join(evidence.text)
        self.headings = evidence.headings
        self.javascript_required = bool(
            re.search(
                r"enable javascript|javascript is required|requires javascript",
                self.text,
                re.IGNORECASE,
            )
        )

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = {key: value or "" for key, value in attrs}
        if tag == "form":
            self.form_fields = {}
            self.form_action = attributes.get("action", "")
            self.form_has_password = False
            self.form_has_record_action = False
        fields = self.fields if self.form_fields is None else self.form_fields
        if tag == "iframe" and attributes.get("id") == "iframeExport":
            if self.has_export_frame:
                raise ShapeError("Accela returned duplicate export frames")
            self.has_export_frame = True
            self.form_has_record_action = True
            self.export_frame_src = attributes.get("src") or None
        if tag == "table" and (
            self.grid_depth or attributes.get("id", "").endswith("gdvPermitList")
        ):
            self.grid_depth += 1
        if self.grid_depth == 1 and tag == "tr":
            self.grid_row = []
        if self.grid_depth == 1 and tag in {"th", "td"}:
            self.grid_cell = ""
        if tag == "span" and attributes.get("id"):
            self.span = attributes["id"]
            self.spans[self.span] = ""
        if tag == "select":
            self.select = attributes.get("name")
        if (
            tag == "option"
            and self.select
            and ("selected" in attributes or self.select not in fields)
        ):
            fields[self.select] = attributes.get("value", "")
        if tag == "input" and attributes.get("type", "").strip().lower() == "password":
            self.form_has_password = True
            return
        if tag == "input" and attributes.get("name"):
            if attributes.get("type", "").lower() in {
                "submit",
                "button",
                "image",
                "reset",
            }:
                return
            if (
                attributes.get("type", "").lower() in {"checkbox", "radio"}
                and "checked" not in attributes
            ):
                return
            fields[attributes["name"]] = attributes.get("value", "")
        if tag == "a":
            self.anchor = attributes.get("href", "")
            self.label = ""

    def handle_data(self, data: str) -> None:
        if self.span is not None:
            self.spans[self.span] += data
        if self.anchor is not None:
            self.label += data
        if self.grid_depth == 1 and self.grid_cell is not None:
            self.grid_cell += data

    def handle_endtag(self, tag: str) -> None:
        if tag == "form" and self.form_fields is not None:
            # A page can contain a separate staff sign-in form.
            if (
                "__VIEWSTATE" in self.form_fields
                and (not self.form_has_password or self.form_has_record_action)
            ) or any(name.endswith("txtGSStartDate") for name in self.form_fields):
                self.fields, self.action = self.form_fields, self.form_action
            self.form_fields = None
        if self.grid_depth == 1 and tag in {"td", "th"} and self.grid_cell is not None:
            self.grid_row.append(" ".join(self.grid_cell.split()))
            self.grid_cell = None
        if self.grid_depth == 1 and tag == "tr" and self.grid_row:
            self.grid_rows.append(self.grid_row)
        if tag == "table" and self.grid_depth:
            self.grid_depth -= 1
        if tag == "span":
            self.span = None
        if tag == "select":
            self.select = None
        if tag == "a" and self.anchor is not None:
            if "postback" in self.anchor.lower() and self.label.strip(" >").lower() in {
                "search",
                "date",
                "next",
                "download results",
                "export csv",
                "download csv",
            }:
                self.form_has_record_action = True
            self.links.append((self.anchor, self.label.strip()))
            self.anchor = None


def _url(base: str, href: str) -> str:
    result = urljoin(base, href)
    parsed = urlsplit(result)
    if (
        parsed.scheme not in {"http", "https"}
        or parsed.scheme != urlsplit(base).scheme
        or parsed.username is not None
        or parsed.netloc != urlsplit(base).netloc
    ):
        raise ShapeError("Accela navigation left the portal host")
    return result


def _page(
    fetch: Fetcher,
    url: str,
    check: Callable[[Page], object],
    data: Params | None = None,
    *,
    render_shell: bool = False,
) -> Page:
    page: Page
    needs_browser = False

    def validate(body: BinaryIO, *, allow_shell: bool = False) -> None:
        nonlocal page, needs_browser
        try:
            text = body.read().decode("utf-8-sig")
        except UnicodeError as error:
            raise ShapeError("Accela returned invalid UTF-8 HTML") from error
        if "<html" not in text.lower():
            raise ShapeError("Accela returned no HTML document")
        page = Page(text)
        try:
            check(page)
        except ShapeError:
            if not allow_shell or not page.javascript_required:
                raise
            validate_access(body, content_type="text/html")
            needs_browser = True

    def document(body: BinaryIO) -> None:
        validate(body, allow_shell=render_shell)

    if data is None:
        fetch.get(url, validate=document, expected_content_type="text/html")
        if needs_browser:
            fetch.browser(url, validate=validate, validate_document=document)
    else:
        fetch.post(url, data=data, validate=validate, expected_content_type="text/html")
    return page


def _control(page: Page, suffix: str) -> str:
    matches = [name for name in page.fields if name.lower().endswith(suffix.lower())]
    if len(matches) != 1:
        raise ShapeError(f"Accela requires one {suffix} search control")
    return matches[0]


def _search_controls(page: Page) -> tuple[str, str, str]:
    start = _control(page, "txtGSStartDate")
    end = _control(page, "txtGSEndDate")
    targets = [
        href
        for href, label in page.links
        if label.lower() == "search" and "PostBack" in href
    ]
    if len(targets) != 1:
        raise ShapeError("Accela search postback was not uniquely identified")
    return start, end, targets[0]


def _search_page(fetch: Fetcher, url: str) -> Page:
    return _page(fetch, url, _search_controls, render_shell=True)


def _date(value: str) -> date:
    for pattern in ("%m/%d/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(value.strip(), pattern).date()
        except ValueError:
            pass
    raise ShapeError(f"Accela returned an invalid record date: {value!r}")


def _rows(
    headers: list[str], rows: list[list[str]], window: Window, seen: set[str]
) -> Counter[str]:
    normalized = [re.sub(r"\s+", " ", header).strip().lower() for header in headers]
    aliases = (
        ("record number", "permit number", "record #"),
        ("date", "issued date", "issue date"),
    )
    indices = []
    for choices in aliases:
        matches = [i for i, name in enumerate(normalized) if name in choices]
        if len(matches) != 1:
            raise ShapeError("Accela results lack unique record-number/date columns")
        indices.append(matches[0])
    months: Counter[str] = Counter()
    for row in rows:
        if len(row) != len(headers):
            raise ShapeError("Accela result row width changed")
        identifier = row[indices[0]].strip()
        issued = _date(row[indices[1]])
        if not identifier or identifier in seen:
            raise ShapeError("Accela returned an empty or duplicate record number")
        if not window.start <= issued <= window.end:
            raise ShapeError("Accela returned a record outside the requested window")
        seen.add(identifier)
        months[issued.isoformat()[:7]] += 1
    return months


def _total(page: Page) -> int | TruncatedCount:
    labels = re.findall(
        r"(?:Showing\s+\d+\s*-\s*\d+\s+of\s+|Total(?: records)?\s*:\s*)([\d,]+)(\+?)(?=\s|$)",
        page.text,
        re.IGNORECASE,
    )
    labels.extend(
        re.findall(
            r"([\d,]+)(\+?)\s+Record results matching your search results",
            page.text,
            re.IGNORECASE,
        )
    )
    counts = {(int(number.replace(",", "")), bool(plus)) for number, plus in labels}
    empty = bool(
        re.search(
            r"\b(?:no records found|your search returned no results)\b",
            page.text,
            re.IGNORECASE,
        )
    )
    if not counts and empty:
        total, truncated = 0, False
    elif len(counts) == 1:
        total, truncated = counts.pop()
    else:
        if page.spans.get("ctl00_PlaceHolderMain_lblPermitNumber"):
            raise ShapeError("Accela search returned a singleton detail redirect")
        raise ShapeError("Accela result count is absent or contradictory")
    if total == 0:
        if truncated:
            raise ShapeError("Accela truncated count has no positive lower bound")
        if any("capdetail.aspx" in href.lower() for href, _ in page.links):
            raise ShapeError("Accela empty-result message contradicts visible records")
        if any(
            any(
                cell.lower() in {"record number", "permit number", "record #"}
                for cell in row
            )
            for row in page.rows
        ):
            _, records = _grid(page)
            if records:
                raise ShapeError("Accela zero count contradicts record rows")
    elif empty:
        raise ShapeError("Accela empty-result message contradicts its count")
    return TruncatedCount(total) if truncated else total


def _grid(page: Page) -> tuple[list[str], list[list[str]]]:
    indices = [
        i
        for i, row in enumerate(page.rows)
        if any(
            cell.lower() in {"record number", "permit number", "record #"}
            for cell in row
        )
    ]
    if len(indices) != 1:
        raise ShapeError("Accela record grid is absent or ambiguous")
    index = indices[0]
    headers = page.rows[index]
    records = []
    for row in page.rows[index + 1 :]:
        if len(row) != len(headers):
            break
        records.append(row)
    return headers, records
