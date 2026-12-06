"""Execute Accela count, export, pagination and durable detail planning."""

import csv
import io
import re
from collections import Counter
from typing import BinaryIO
from urllib.parse import urlsplit

from permits.connectors.accela_html import (
    Page,
    _control,
    _grid,
    _page,
    _rows,
    _search_page,
    _total,
    _url,
)
from permits.connectors.window import TruncatedCount, Window
from permits.core.models import Params, Task, TaskSpec
from permits.fetch.errors import ShapeError, TemporaryError
from permits.fetch.fetcher import Fetcher


class Portal:
    def __init__(self, url: str, cap: int, required_fields: tuple[str, ...] = ()):
        self.required_fields = required_fields
        self.url = url
        self.max_results = cap
        self.total = 0
        self.truncated = False
        self.page: Page | None = None
        self.missing: dict[str, list[str]] = {}
        self.detail_urls: dict[str, str] = {}

    def search(self, fetch: Fetcher, page: Page, start: str, end: str) -> Page:
        fields = dict(page.fields)
        fields[_control(page, "txtGSStartDate")] = start
        fields[_control(page, "txtGSEndDate")] = end
        targets = [
            href
            for href, label in page.links
            if label.lower() == "search" and "PostBack" in href
        ]
        if len(targets) != 1:
            raise ShapeError("Accela search postback was not uniquely identified")
        return self.navigate(fetch, page, targets[0], fields)

    def count(self, fetch: Fetcher, window: Window) -> int | TruncatedCount:
        page = _search_page(fetch, self.url)
        self.page = self.search(
            fetch,
            page,
            window.start.strftime("%m/%d/%Y"),
            window.end.strftime("%m/%d/%Y"),
        )
        count = _total(self.page)
        self.truncated = isinstance(count, TruncatedCount)
        self.total = count.lower_bound if isinstance(count, TruncatedCount) else count
        return count

    def navigate(
        self, fetch: Fetcher, page: Page, href: str, fields: Params | None = None
    ) -> Page:
        data = dict(page.fields) if fields is None else fields
        match = re.fullmatch(r"javascript:__doPostBack\('([^']*)','([^']*)'\);?", href)
        if match is None:
            match = re.search(
                r'WebForm_PostBackOptions\("([^\"]*)",\s*"([^\"]*)"', href
            )
        if match:
            data.update({"__EVENTTARGET": match[1], "__EVENTARGUMENT": match[2]})
            return _page(fetch, _url(self.url, page.action or self.url), data)
        if fields is not None or href.lower().startswith("javascript:"):
            raise ShapeError("Accela search needs unsupported JavaScript")
        return _page(fetch, _url(self.url, href))

    def require_details(self, headers: list[str], records: list[list[str]]) -> None:
        names = [name.strip() for name in headers]
        for record in records:
            missing = [
                field
                for field in self.required_fields
                if field not in names or not record[names.index(field)].strip()
            ]
            if not missing:
                continue
            if "Record Number" not in names:
                raise ShapeError("Accela detail fallback needs a record number")
            self.missing[record[names.index("Record Number")].strip()] = missing

    def remember_details(self, page: Page) -> None:
        for href, label in page.links:
            if "capdetail.aspx" in href.lower() and label.strip():
                identifier = label.strip()
                url = _url(self.url, href)
                if (
                    identifier in self.detail_urls
                    and self.detail_urls[identifier] != url
                ):
                    raise ShapeError("Accela record has conflicting detail URLs")
                self.detail_urls[identifier] = url

    def detail_tasks(
        self, fetch: Fetcher, task: Task, window: Window
    ) -> list[TaskSpec]:
        if not self.missing:
            return []
        assert self.page is not None
        page = self.page
        visited: set[str] = set()
        for _ in range(self.total):
            self.remember_details(page)
            unresolved = self.missing.keys() - self.detail_urls.keys()
            if not unresolved:
                return [
                    TaskSpec(
                        "detail",
                        {
                            "url": self.detail_urls[number],
                            "record_number": number,
                            "required_fields": list(fields),
                            "module": task.params["module"],
                        },
                        lane=task.lane,
                        host=task.host,
                        scope="item",
                        priority=task.priority,
                    )
                    for number, fields in sorted(self.missing.items())
                ]
            links = [
                href
                for href, label in page.links
                if label.lower().strip(" >") == "next"
            ]
            if len(links) != 1:
                raise ShapeError("Accela CSV records missing fields lack detail URLs")
            page = self.navigate(fetch, page, links[0])
            if _total(page) != self.total:
                raise TemporaryError(
                    "Accela result count changed while locating details"
                )
            headers, records = _grid(page)
            _rows(headers, records, window, visited)
            if not records:
                raise ShapeError("Accela detail-link pagination made no progress")
        raise ShapeError("Accela detail-link pagination exceeded result count")

    def export(self, fetch: Fetcher, window: Window) -> dict[str, int]:
        assert self.page is not None
        if self.truncated:
            raise ShapeError("Accela truncated windows must split before export")
        page = self.page
        if self.total == 0:
            return {}
        exports = [
            href
            for href, label in page.links
            if re.search(
                r"export.*csv|download.*csv|^download results$", label, re.IGNORECASE
            )
        ]
        if len(exports) > 1:
            raise ShapeError("Accela CSV export link is ambiguous")
        seen: set[str] = set()
        months: Counter[str] = Counter()
        if exports:
            is_html = False
            export_url: str | None = None

            def validate(body: BinaryIO) -> None:
                nonlocal is_html, export_url
                raw = body.read()
                if raw.lstrip().lower().startswith((b"<!doctype", b"<html")):
                    confirmation = Page(raw.decode("utf-8-sig"))
                    if (
                        not confirmation.has_export_frame
                        or "__VIEWSTATE" not in confirmation.fields
                    ):
                        raise ShapeError(
                            "Accela export confirmation lacks iframeExport and form state"
                        )
                    export_url = _url(
                        self.url,
                        confirmation.export_frame_src or "../Export2CSV.ashx?flag=0",
                    )
                    parsed_export = urlsplit(export_url)
                    if (
                        not parsed_export.path.lower().endswith("/export2csv.ashx")
                        or parsed_export.fragment
                    ):
                        raise ShapeError(
                            "Accela export frame is not the public CSV handler"
                        )
                    page.fields.update(confirmation.fields)
                    is_html = True
                    return
                try:
                    records = list(
                        csv.reader(io.StringIO(raw.decode("utf-8-sig")), strict=True)
                    )
                    if not records:
                        raise ShapeError("Accela CSV is empty")
                    months.update(_rows(records[0], records[1:], window, seen))
                    self.require_details(records[0], records[1:])
                except (UnicodeError, csv.Error) as error:
                    raise ShapeError("Accela CSV is malformed") from error

            href = exports[0]
            match = re.fullmatch(
                r"javascript:__doPostBack\('([^']*)','([^']*)'\);?", href
            )
            if match:
                fetch.post(
                    _url(self.url, page.action or self.url),
                    data={
                        **page.fields,
                        "__EVENTTARGET": match[1],
                        "__EVENTARGUMENT": match[2],
                    },
                    validate=validate,
                )
            else:
                fetch.get(_url(self.url, href), validate=validate)
            if is_html:
                is_html = False
                assert export_url is not None
                fetch.get(export_url, validate=validate)
                if is_html:
                    raise ShapeError(
                        "Accela export handler returned HTML instead of CSV"
                    )
            return dict(months)
        for _ in range(self.total):
            headers, records = _grid(page)
            if not records:
                raise ShapeError("Accela pagination made no progress")
            months.update(_rows(headers, records, window, seen))
            self.require_details(headers, records)
            self.remember_details(page)
            next_links = [
                href
                for href, label in page.links
                if label.lower().strip(" >") == "next"
            ]
            if not next_links:
                return dict(months)
            if len(next_links) != 1 or len(seen) >= self.total:
                raise ShapeError("Accela pagination contradicts the result count")
            page = self.navigate(fetch, page, next_links[0])
            if _total(page) != self.total:
                raise TemporaryError("Accela result count changed during pagination")
        raise ShapeError("Accela pagination exceeded the record count")
