"""Observed anonymous eTRAKiT WebForms searches and native CSV exports."""

import csv
import io
import re
from collections.abc import Callable
from datetime import date, datetime
from typing import BinaryIO
from urllib.parse import urljoin, urlsplit, urlunsplit

from bs4 import BeautifulSoup

from permits.connectors.window import TruncatedCount, Window
from permits.core.models import Params
from permits.fetch.errors import BlockedError, ShapeError
from permits.fetch.fetcher import Fetcher
from permits.fetch.validators import ValidateAtUrl


def _url(base: str, href: str) -> str:
    target = urljoin(base, href)
    parsed, origin = urlsplit(target), urlsplit(base)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or (parsed.scheme, parsed.netloc.casefold())
        != (origin.scheme, origin.netloc.casefold())
    ):
        raise ShapeError("eTRAKiT navigation left the public portal origin")
    return target


def _guard(page: BeautifulSoup) -> None:
    if (
        page.html is None
        or page.title is None
        or page.title.get_text(strip=True).casefold() != "etrakit"
    ):
        raise ShapeError("eTRAKiT response has no public portal title")
    if page.select_one('input[name="ctl00$cplMain$txtPublicPassword"]') is not None:
        raise BlockedError("eTRAKiT permit search requires an account login")
    panel = page.select_one("#cplMain_UpdatePanelreCAPTCHA")
    if (
        panel is not None
        and panel.select_one(
            '.g-recaptcha, .h-captcha, .cf-turnstile, iframe[src*="recaptcha"], iframe[src*="hcaptcha"], textarea[name="g-recaptcha-response"]'
        )
        is not None
    ):
        raise BlockedError("eTRAKiT permit search requires CAPTCHA", access="captcha")


def _document(body: BinaryIO) -> BeautifulSoup:
    try:
        page = BeautifulSoup(body.read().decode("utf-8-sig"), "html.parser")
    except UnicodeError as error:
        raise ShapeError("eTRAKiT returned invalid UTF-8 HTML") from error
    _guard(page)
    return page


def read_page(
    fetch: Fetcher, url: str, check: Callable[[BeautifulSoup, str], object]
) -> tuple[BeautifulSoup, str]:
    page: BeautifulSoup

    def validate(body: BinaryIO, address: str) -> None:
        nonlocal page
        _url(url, address)
        page = _document(body)
        check(page, address)

    fetched = fetch.get(
        url, validate=ValidateAtUrl(validate), expected_content_type="text/html"
    )
    return page, fetched.final_url


def _form(page: BeautifulSoup) -> tuple[str, Params]:
    forms = page.select("form")
    if len(forms) != 1:
        raise ShapeError("eTRAKiT needs one public WebForms form")
    form = forms[0]
    values: Params = {}
    for element in form.select("input[name]"):
        kind = str(element.get("type", "text")).casefold()
        if kind == "hidden" or (
            kind == "text" and element["name"] == "ctl00$cplMain$txtSearchString"
        ):
            name = str(element["name"])
            if name in values:
                raise ShapeError("eTRAKiT returned duplicate form controls")
            values[name] = str(element.get("value", ""))
    for element in form.select("select[name]"):
        if str(element["name"]) not in {
            "ctl00$cplMain$ddSearchBy",
            "ctl00$cplMain$ddSearchOper",
        }:
            continue
        selected = element.select("option[selected]") or element.select("option")[:1]
        if len(selected) != 1:
            raise ShapeError("eTRAKiT select lacks one current value")
        values[str(element["name"])] = str(selected[0].get("value", ""))
    if not values.get("__VIEWSTATE"):
        raise ShapeError("eTRAKiT WebForms state is missing")
    return str(form.get("action", "")), values


def _action(page: BeautifulSoup, button: str, values: Params) -> tuple[str, Params]:
    _guard(page)
    controls = page.select(f'input[name="{button}"]')
    if len(controls) != 1:
        raise ShapeError("eTRAKiT public action is absent or ambiguous")
    match = re.fullmatch(
        r"javascript:__doPostBack\('([^']*)','([^']*)'\);?",
        str(controls[0].get("onclick", "")),
    )
    if match is None or match[1] != button:
        raise ShapeError("eTRAKiT action uses an unsupported script")
    action, fields = _form(page)
    fields.update(values)
    fields.update({"__EVENTTARGET": match[1], "__EVENTARGUMENT": match[2]})
    return action, fields


def search_url(page: BeautifulSoup, address: str) -> str:
    _guard(page)
    action, _ = _form(page)
    target = _url(address, action or address)
    if not urlsplit(target).path.casefold().endswith("/search/permit.aspx"):
        raise ShapeError("eTRAKiT form action is not the public permit search")
    fields = page.select(
        'select[name="ctl00$cplMain$ddSearchBy"] option[value="Permit_Main.ISSUED"]'
    )
    if len(fields) != 1 or fields[0].get_text(" ", strip=True).upper() not in {
        "ISSUED",
        "ISSUED DATE",
        "ISSUE DATE",
        "DATE ISSUED",
    }:
        raise ShapeError("eTRAKiT does not advertise its issue-date criterion")
    if (
        len(
            page.select(
                'select[name="ctl00$cplMain$ddSearchOper"] option[value="EQUALS"]'
            )
        )
        != 1
        or len(page.select('input[name="ctl00$cplMain$txtSearchString"]')) != 1
    ):
        raise ShapeError("eTRAKiT issue-date equality controls are missing")
    _action(page, "ctl00$cplMain$btnSearch", {})
    _action(page, "ctl00$cplMain$btnExportToExcel", {})
    parsed = urlsplit(target)
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))


def _count(page: BeautifulSoup) -> int | TruncatedCount:
    labels = page.select("#cplMain_lblMoreResults")
    if len(labels) > 1:
        raise ShapeError("eTRAKiT has duplicate result-count labels")
    text = labels[0].get_text(" ", strip=True) if labels else ""
    counts = {
        (int(a.replace(",", "")), int(b.replace(",", "")))
        for a, b in re.findall(
            r"Your search returned\s+([\d,]+)\s+of\s+([\d,]+)\s+total records",
            text,
            re.IGNORECASE,
        )
    }
    counts.update(
        (int(n.replace(",", "")), int(n.replace(",", "")))
        for n in re.findall(
            r"Your search returned\s+([\d,]+)\s+total record\(s\)", text, re.IGNORECASE
        )
    )
    empty = page.select_one("#cplMain_lblNoSearchRslts")
    rows = page.select("tr.rgRow, tr.rgAltRow")
    if (
        not counts
        and empty is not None
        and empty.get_text(" ", strip=True)
        == "There were no results to match your search."
        and not rows
    ):
        return 0
    if len(counts) != 1:
        raise ShapeError("eTRAKiT has no unique exact result count")
    shown, total = counts.pop()
    if total == 0 and (
        empty is None
        or empty.get_text(" ", strip=True)
        != "There were no results to match your search."
    ):
        raise ShapeError("eTRAKiT zero count lacks its verified empty-result label")
    if (
        shown > total
        or len(rows) > shown
        or (empty is not None and empty.get_text(" ", strip=True) and total > 0)
    ):
        raise ShapeError("eTRAKiT result rows contradict its reported count")
    return TruncatedCount(total) if shown < total else total


def _issued(value: str) -> date:
    for pattern in ("%m/%d/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(value.strip(), pattern).date()
        except ValueError:
            continue
    raise ShapeError("eTRAKiT returned an invalid issue date")


def _column(headers: list[str], names: set[str]) -> int:
    matches = [i for i, name in enumerate(headers) if name in names]
    if len(matches) != 1:
        raise ShapeError(
            "eTRAKiT records lack unique permit, date or record-ID columns"
        )
    return matches[0]


class Portal:
    def __init__(self, url: str):
        self.url = _url(url, url)
        self.page: BeautifulSoup | None = None
        self.permits: list[str] = []
        self.max_results = 0
        self.day: date | None = None

    def search(
        self, fetch: Fetcher, day: date, initial: BeautifulSoup | None = None
    ) -> int | TruncatedCount:
        if initial is None:
            initial, self.url = read_page(fetch, self.url, search_url)
        target = search_url(initial, self.url)
        values: Params = {
            "ctl00$cplMain$ddSearchBy": "Permit_Main.ISSUED",
            "ctl00$cplMain$ddSearchOper": "EQUALS",
            "ctl00$cplMain$txtSearchString": day.strftime("%m/%d/%Y"),
        }
        action, fields = _action(initial, "ctl00$cplMain$btnSearch", values)

        def validate(body: BinaryIO) -> None:
            page = _document(body)
            _, echoed = _form(page)
            if any(echoed.get(key) != value for key, value in values.items()):
                raise ShapeError("eTRAKiT changed the requested issue-date filter")
            _count(page)
            self.page = page

        fetched = fetch.post(
            _url(target, action or target),
            data=fields,
            validate=validate,
            expected_content_type="text/html",
        )
        self.url = _url(target, fetched.final_url)
        self.day = day
        assert self.page is not None
        total = _count(self.page)
        self.max_results = (
            total.lower_bound if isinstance(total, TruncatedCount) else total
        )
        return total

    def count(self, fetch: Fetcher, window: Window) -> int | TruncatedCount:
        if window.start != window.end:
            raise ShapeError("eTRAKiT equality searches require a single day")
        return self.search(fetch, window.start)

    def export(self, fetch: Fetcher, window: Window) -> dict[str, int]:
        assert self.page is not None
        if window.start != self.day or window.end != self.day:
            raise ShapeError("eTRAKiT export differs from its validated search day")
        total = _count(self.page)
        if isinstance(total, TruncatedCount):
            raise ShapeError("eTRAKiT capped day cannot export as complete")
        self.permits = []
        if total == 0:
            return {}
        action, fields = _action(self.page, "ctl00$cplMain$btnExportToExcel", {})
        export_url = _url(self.url, action or self.url)
        if urlsplit(export_url).path.casefold() != urlsplit(self.url).path.casefold():
            raise ShapeError("eTRAKiT export action changed the native search path")
        seen: set[str] = set()
        numbers: set[str] = set()
        expected: dict[str, str] = {}
        grid = self.page.select_one('table[id$="rgSearchRslts_ctl00"]')
        if grid is not None and grid.select("tr.rgRow, tr.rgAltRow"):
            headings = [
                cell.get_text(" ", strip=True).upper()
                for cell in grid.select("thead th")
            ]
            grid_id = _column(headings, {"RECORDID"})
            grid_number = _column(headings, {"PERMIT NUMBER", "PERMIT_NO", "PERMIT#"})
            for row in grid.select("tr.rgRow, tr.rgAltRow"):
                cells = [
                    cell.get_text(" ", strip=True) for cell in row.select(":scope > td")
                ]
                if (
                    len(cells) != len(headings)
                    or not cells[grid_id]
                    or cells[grid_id] in expected
                ):
                    raise ShapeError("eTRAKiT grid has invalid record identities")
                expected[cells[grid_id]] = cells[grid_number]

        def validate(body: BinaryIO) -> None:
            stream = io.TextIOWrapper(body, encoding="utf-8-sig", newline="")
            try:
                rows = csv.reader(stream, strict=True)
                headers = [value.strip().upper() for value in next(rows, [])]
                if len(headers) != len(set(headers)):
                    raise ShapeError("eTRAKiT CSV has duplicate columns")
                number = _column(headers, {"PERMIT NUMBER", "PERMIT_NO", "PERMIT#"})
                issued = _column(
                    headers, {"ISSUED DATE", "ISSUED", "ISSUE DATE", "DATE ISSUED"}
                )
                identity = _column(headers, {"RECORDID"})
                for row in rows:
                    if (
                        len(row) != len(headers)
                        or not row[identity].strip()
                        or row[identity].strip() in seen
                        or not row[number].strip()
                        or row[number].strip() in numbers
                    ):
                        raise ShapeError(
                            "eTRAKiT CSV has invalid row width or record identity"
                        )
                    if (
                        _issued(row[issued]) != window.start
                        or window.start != window.end
                    ):
                        raise ShapeError(
                            "eTRAKiT CSV issue date differs from the requested day"
                        )
                    seen.add(row[identity].strip())
                    numbers.add(row[number].strip())
                    self.permits.append(row[number].strip())
                    if (
                        row[identity].strip() in expected
                        and expected[row[identity].strip()] != row[number].strip()
                    ):
                        raise ShapeError(
                            "eTRAKiT CSV and grid permit identities disagree"
                        )
                if len(seen) == total and expected.keys() - seen:
                    raise ShapeError("eTRAKiT CSV omits visible grid records")
            except (UnicodeError, csv.Error) as error:
                raise ShapeError("eTRAKiT export is not valid CSV") from error
            finally:
                stream.detach()

        fetched = fetch.post(export_url, data=fields, validate=validate)
        _url(self.url, fetched.final_url)
        return {window.start.isoformat()[:7]: len(seen)}
