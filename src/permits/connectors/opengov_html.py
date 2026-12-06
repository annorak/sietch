"""Parse public HTML controls and record tables for OpenGov portals."""

import re
from dataclasses import dataclass, field
from datetime import date, datetime
from html.parser import HTMLParser
from urllib.parse import parse_qs, unquote, urljoin, urlsplit

from permits.fetch.errors import ShapeError

_RECORD_ID = re.compile(
    r"(?:permit|record|application|case)\s*(?:number|no\.?|id|#)|^#(?:\s|$)",
    re.IGNORECASE,
)
_ISSUE_DATE = re.compile(r"(?:issue|issued)\s*date|date\s*issued", re.IGNORECASE)
_MODULE_TEXT = re.compile(
    r"permit|building|construction|planning|license|inspection|code case",
    re.IGNORECASE,
)
_TOTALS = (
    re.compile(r"showing\s+[\d,]+\s*[-–]\s*[\d,]+\s+of\s+([\d,]+)", re.IGNORECASE),
    re.compile(r"\b([\d,]+)\s+(?:public\s+)?records?\b", re.IGNORECASE),
    re.compile(r"\b([\d,]+)\s+results?\b", re.IGNORECASE),
)
_UNSAFE_TOTAL = re.compile(
    r"(?:-\s*[\d,]+\s+(?:public\s+)?records?|\b(?:about|approximately|at least|over|more than)\s+[\d,]+|[\d,]+\s*\+)",
    re.IGNORECASE,
)


@dataclass
class Form:
    action: str
    method: str
    fields: dict[str, str] = field(default_factory=dict)
    input_types: dict[str, str] = field(default_factory=dict)
    selects: dict[str, list[dict[str, str]]] = field(default_factory=dict)


@dataclass
class Page:
    text: list[str]
    headings: list[str]
    tables: list[list[list[str]]]
    links: list[tuple[str, str, str]]
    forms: list[Form]


class _Parser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.text: list[str] = []
        self.headings: list[str] = []
        self.tables: list[list[list[str]]] = []
        self.links: list[tuple[str, str, str]] = []
        self.forms: list[Form] = []
        self.hidden = False
        self.heading: str | None = None
        self.cell: list[str] | None = None
        self.row: list[str] | None = None
        self.table: list[list[str]] | None = None
        self.form: Form | None = None
        self.select: str | None = None
        self.option: dict[str, str] | None = None
        self.link: dict[str, str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        if tag in {"script", "style"}:
            self.hidden = True
        if tag in {"title", "h1"}:
            self.heading = ""
        if tag == "form":
            self.form = Form(
                values.get("action") or "", (values.get("method") or "get").lower()
            )
        if tag == "input" and self.form:
            name, kind = (
                values.get("name"),
                (values.get("type") or "text").strip().lower(),
            )
            if name:
                self.form.input_types[name] = kind
                if kind not in {
                    "submit",
                    "button",
                    "image",
                    "checkbox",
                    "radio",
                    "file",
                    "password",
                }:
                    self.form.fields[name] = values.get("value") or ""
                elif kind in {"checkbox", "radio"} and "checked" in values:
                    self.form.fields[name] = values.get("value") or "on"
        if tag == "select" and self.form and (select := values.get("name")):
            self.select = select
            self.form.fields[self.select] = ""
            self.form.selects[self.select] = []
        if tag == "option" and self.select:
            self.option = {
                "value": values.get("value") or "",
                "label": "",
                "selected": "1" if "selected" in values else "",
            }
        if tag == "table":
            self.table = []
        if tag == "tr" and self.table is not None:
            self.row = []
        if tag in {"td", "th"} and self.row is not None:
            self.cell = []
        if tag == "a":
            self.link = {
                "href": values.get("href") or "",
                "label": "",
                "rel": values.get("rel") or values.get("aria-label") or "",
            }

    def handle_data(self, data: str) -> None:
        if self.hidden:
            return
        self.text.append(data)
        if self.heading is not None:
            self.heading += data
        if self.cell is not None:
            self.cell.append(data)
        if self.link is not None:
            self.link["label"] += data
        if self.option is not None:
            self.option["label"] += data

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style"}:
            self.hidden = False
        if tag in {"title", "h1"} and self.heading is not None:
            value = " ".join(self.heading.split())
            if value and value not in self.headings:
                self.headings.append(value)
            self.heading = None
        if tag in {"td", "th"} and self.cell is not None and self.row is not None:
            self.row.append(" ".join("".join(self.cell).split()))
            self.cell = None
        if tag == "tr" and self.row is not None and self.table is not None:
            if self.row:
                self.table.append(self.row)
            self.row = None
        if tag == "table" and self.table is not None:
            if self.table:
                self.tables.append(self.table)
            self.table = None
        if tag == "a" and self.link is not None:
            self.links.append(
                (
                    self.link["href"],
                    " ".join(self.link["label"].split()),
                    self.link["rel"],
                )
            )
            self.link = None
        if tag == "option" and self.option is not None and self.form and self.select:
            option = {
                key: " ".join(value.split()) for key, value in self.option.items()
            }
            self.form.selects[self.select].append(option)
            if option["selected"] or len(self.form.selects[self.select]) == 1:
                self.form.fields[self.select] = option["value"]
            self.option = None
        if tag == "select":
            self.select = None
        if tag == "form" and self.form is not None:
            self.forms.append(self.form)
            self.form = None


def parse(body: str) -> Page:
    parser = _Parser()
    parser.feed(body)
    return Page(parser.text, parser.headings, parser.tables, parser.links, parser.forms)


def record_table(page: Page) -> tuple[list[str], list[list[str]]]:
    for table in page.tables:
        if not table:
            continue
        headers = table[0]
        ids = [i for i, name in enumerate(headers) if _RECORD_ID.search(name.strip())]
        dates = [
            i for i, name in enumerate(headers) if _ISSUE_DATE.search(name.strip())
        ]
        if len(ids) == len(dates) == 1 and ids[0] != dates[0]:
            return headers, table[1:]
    raise ShapeError("OpenGov page has no table with a record ID and issue date")


def total(page: Page, row_count: int) -> int:
    text = " ".join(" ".join(page.text).split())
    if _UNSAFE_TOTAL.search(text):
        raise ShapeError("OpenGov page reports an inexact or invalid total")
    counts = {
        int(value.replace(",", ""))
        for pattern in _TOTALS
        for value in pattern.findall(text)
    }
    if re.search(r"\bno (?:records|results)\b", text, re.IGNORECASE):
        counts.add(0)
    if len(counts) != 1:
        raise ShapeError("OpenGov count is missing or contradictory")
    count = counts.pop()
    if row_count > count:
        raise ShapeError("OpenGov displayed rows exceed its reported total")
    return count


def record_columns(headers: list[str]) -> tuple[list[int], list[int]]:
    ids = [i for i, name in enumerate(headers) if _RECORD_ID.search(name.strip())]
    dates = [i for i, name in enumerate(headers) if _ISSUE_DATE.search(name.strip())]
    if len(ids) != 1 or len(dates) != 1 or ids[0] == dates[0]:
        raise ShapeError("OpenGov results need one record ID and issue date column")
    return ids, dates


def date_fields(form: Form) -> tuple[str, str]:
    names = [name for name, kind in form.input_types.items() if kind == "date"]
    starts = [
        name
        for name in names
        if re.search(
            r"(?:from|start).{0,16}date|date.{0,16}(?:from|start)", name, re.IGNORECASE
        )
    ]
    ends = [
        name
        for name in names
        if re.search(
            r"(?:to|end).{0,16}date|date.{0,16}(?:to|end)", name, re.IGNORECASE
        )
    ]
    if len(starts) != 1 or len(ends) != 1:
        raise ShapeError(
            "OpenGov page must expose one native start and end date control"
        )
    return starts[0], ends[0]


def modules(page: Page, entry_url: str, form: Form) -> dict[str, dict[str, str]]:
    found: dict[str, dict[str, str]] = {}
    for name, options in form.selects.items():
        if "module" not in name.lower():
            continue
        for option in options:
            value, label = option["value"], option["label"] or option["value"]
            if value:
                found[label] = {"field": name, "value": value}
    if found:
        return found
    for href, label, _ in page.links:
        url = urljoin(entry_url, href)
        if (
            not label
            or not parse_qs(urlsplit(url).query).get("module")
            or not same_origin(url, entry_url)
        ):
            continue
        found[label] = {"url": url}
    if found:
        return found
    title = page.headings[0] if page.headings else ""
    if title and _MODULE_TEXT.search(title):
        return {title: {}}
    return {}


def same_origin(url: str, expected: str) -> bool:
    actual, origin = urlsplit(url), urlsplit(expected)
    path = unquote(actual.path)
    return (
        actual.scheme in {"http", "https"}
        and actual.hostname is not None
        and actual.username is None
        and actual.password is None
        and (actual.scheme, actual.netloc) == (origin.scheme, origin.netloc)
        and "\\" not in path
        and ".." not in path.split("/")
    )


def issue_date(value: str) -> date:
    try:
        return datetime.fromisoformat(value.strip()).date()
    except ValueError:
        try:
            return datetime.strptime(value.strip(), "%m/%d/%Y").date()
        except ValueError as error:
            raise ShapeError("OpenGov record has an invalid issue date") from error


def validate_rows(
    rows: list[list[str]], headers: list[str], start: date, end: date
) -> None:
    ids, dates = record_columns(headers)
    record_ids: list[str] = []
    for row in rows:
        if len(row) != len(headers):
            raise ShapeError("OpenGov record width differs from the column count")
        value = row[ids[0]].strip()
        if not value:
            raise ShapeError("OpenGov record has an empty ID")
        issued = issue_date(row[dates[0]])
        if not start <= issued <= end:
            raise ShapeError("OpenGov issue date falls outside the requested window")
        record_ids.append(value)
    if len(record_ids) != len(set(record_ids)):
        raise ShapeError("OpenGov page contains duplicate record IDs")
