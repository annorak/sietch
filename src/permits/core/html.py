"""Pure parsing of saved public portal pages."""

import re
from html.parser import HTMLParser
from urllib.parse import urlsplit

from permits.core.models import Fetched


def publisher_heading(headings: list[str]) -> str | None:
    """Prefer the shortest complete heading that names a government publisher."""
    names = (
        heading
        for heading in headings
        if re.search(
            r"\b(?:city|county|town|village|borough|municipality|tribe|department|agency|commission)\b",
            heading,
            re.IGNORECASE,
        )
    )
    return min(names, key=len, default=None)


class PageEvidence(HTMLParser):
    """Read visible headings and PDF anchor text, without executing page scripts."""

    def __init__(self) -> None:
        super().__init__()
        self.headings: list[str] = []
        self.pdf_links = 0
        self.text: list[str] = []
        self._heading = False
        self._heading_text = ""
        self._hidden = False
        self._pdf = False
        self._anchor = ""
        self.table_rows: list[list[str]] = []
        self._row: list[str] = []
        self._cell: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "tr":
            self._row = []
        if tag in {"td", "th"}:
            self._cell = ""
        if tag in {"title", "h1"}:
            self._heading = True
            self._heading_text = ""
        if tag in {"script", "style"}:
            self._hidden = True
        if tag == "a":
            self._pdf = (
                urlsplit(dict(attrs).get("href") or "").path.lower().endswith(".pdf")
            )
            self._anchor = ""

    def handle_data(self, data: str) -> None:
        if not self._hidden:
            self.text.append(data)
            if self._cell is not None:
                self._cell += data
            if self._heading:
                self._heading_text += data
            self._anchor += data

    def handle_endtag(self, tag: str) -> None:
        if tag in {"td", "th"} and self._cell is not None:
            self._row.append(self._cell.strip())
            self._cell = None
        if tag == "tr" and self._row:
            self.table_rows.append(self._row)
            self._row = []
        if tag in {"title", "h1"}:
            heading = " ".join(self._heading_text.split())
            if heading and heading not in self.headings:
                self.headings.append(heading)
            self._heading = False
        if tag in {"script", "style"}:
            self._hidden = False
        if tag == "a":
            if self._pdf and "permit" in self._anchor.casefold():
                self.pdf_links += 1
            self._pdf = False
            self._anchor = ""


def page_text(page: Fetched) -> str:
    position = page.body.tell()
    page.body.seek(0)
    text = page.body.read().decode("utf-8", errors="replace")
    page.body.seek(position)
    return text
