"""Inspect response bodies before saving or treating a request as successful."""

import codecs
import json
import re
from collections.abc import Callable
from html.parser import HTMLParser
from typing import BinaryIO
from urllib.parse import urlsplit
from zipfile import is_zipfile

import ijson  # type: ignore[import-untyped]

from permits.fetch.errors import BlockedError, ShapeError, TemporaryError

type Validator = Callable[[BinaryIO], None]

_CHUNK_SIZE = 64 * 1024
_SOFT_ERROR = re.compile(
    r"(?:(?:http\s+)?(?:error\s+)?5\d\d\s*[-:]?\s*)?"
    r"(?:internal server error|service (?:temporarily )?unavailable|"
    r"temporarily unavailable|bad gateway|gateway timeout|an error (?:has )?occurred)"
    r"\.?(?:\s+please try again later\.?)?",
    re.IGNORECASE,
)


def _check_error_text(text: str, *, forbidden: bool) -> None:
    if forbidden:
        if text.strip().casefold() == "just a moment...":
            raise BlockedError("HTTP 403 challenge page", "captcha")
        return
    if _SOFT_ERROR.fullmatch(" ".join(text.split())):
        raise TemporaryError(
            "Server returned an error message with a successful HTTP status"
        )


def _is_captcha_script(src: str) -> bool:
    try:
        url = urlsplit(src)
    except ValueError:
        return False
    host = url.hostname or ""
    if url.scheme not in {"", "http", "https"}:
        return False
    if host == "hcaptcha.com" or host.endswith(".hcaptcha.com"):
        return True
    if host == "challenges.cloudflare.com":
        return url.path.startswith(("/turnstile/", "/cdn-cgi/challenge-platform/"))
    return host in {
        "google.com",
        "www.google.com",
        "recaptcha.net",
        "www.recaptcha.net",
        "www.gstatic.com",
    } and url.path.startswith("/recaptcha/")


class _AccessPage(HTMLParser):
    def __init__(self, *, forbidden: bool) -> None:
        super().__init__()
        self.forbidden = forbidden
        self.heading: str | None = None
        self.page_text = ""
        self.hidden = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"title", "h1"}:
            self.heading = ""
        if tag in {"script", "style"}:
            self.hidden = True
        if tag in {"input", "script"}:
            attributes = dict(attrs)
            if (
                tag == "input"
                and (attributes.get("type") or "").strip().lower() == "password"
            ):
                raise BlockedError("Login page contains a password input")
            if tag == "script" and _is_captcha_script(attributes.get("src") or ""):
                raise BlockedError("Page contains a CAPTCHA script", "captcha")

    def handle_data(self, data: str) -> None:
        if self.hidden:
            return
        # All recognized messages fit within 256 characters.
        if len(self.page_text) < 256:
            self.page_text = (self.page_text + data).lstrip()[:256]
        if self.heading is not None and len(self.heading) < 256:
            self.heading = (self.heading + data).lstrip()[:256]

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style"}:
            self.hidden = False
        if tag in {"title", "h1"} and self.heading is not None:
            _check_error_text(self.heading, forbidden=self.forbidden)
            self.heading = None


def validate_pdf(body: BinaryIO) -> None:
    """Require the PDF signature and raise ShapeError for mismatched bytes."""
    if body.read(5) != b"%PDF-":
        raise ShapeError("Expected PDF signature %PDF- at the start of the response")


def validate_bulk_file(file_format: str) -> Validator:
    """Check a download's envelope without parsing rows or unpacking archives."""
    signatures = {
        "zip": (b"PK\x03\x04", b"PK\x05\x06"),
        "xlsx": (b"PK\x03\x04",),
        "xls": (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1",),
    }
    if file_format not in (*signatures, "csv"):
        raise ShapeError(f"Unsupported bulk file format {file_format!r}")

    def validate(body: BinaryIO) -> None:
        prefix = body.read(8192)
        if file_format != "csv":
            if not prefix.startswith(signatures[file_format]):
                raise ShapeError(f"Expected a {file_format} file signature")
            if file_format in {"zip", "xlsx"} and not is_zipfile(body):
                raise TemporaryError("Missing ZIP end-of-directory record")
            return
        # CSV has no magic number. Reject empty, binary and common error documents.
        encoding = "latin-1"
        if prefix.startswith((codecs.BOM_UTF32_BE, codecs.BOM_UTF32_LE)):
            encoding = "utf-32"
        elif prefix.startswith((codecs.BOM_UTF16_BE, codecs.BOM_UTF16_LE)):
            encoding = "utf-16"
        elif prefix.startswith(codecs.BOM_UTF8):
            encoding = "utf-8-sig"
        text = (
            codecs.getincrementaldecoder(encoding)(errors="replace")
            .decode(prefix)
            .lstrip()
        )
        if (
            not text
            or text.startswith(("<", "{", "[", "%PDF-", "PK\x03\x04"))
            or "\x00" in text
        ):
            raise ShapeError("Expected a nonempty CSV file")

    return validate


def require_json_keys(*keys: str) -> Validator:
    """Build a validator for the fields required by a platform response."""

    def validate(body: BinaryIO) -> None:
        encoding = json.detect_encoding(body.read(4))
        body.seek(0)
        source = body
        if encoding != "utf-8":
            chunks = iter(lambda: body.read(_CHUNK_SIZE), b"")
            text = codecs.iterdecode(chunks, encoding)
            source = ijson.from_iter(part.encode("utf-8") for part in text)

        missing = set(keys)
        try:
            events = ijson.basic_parse(source)
            if next(events, (None, None))[0] != "start_map":
                raise ShapeError("Expected a JSON object")
            depth = 1
            for event, value in events:
                if event == "map_key" and depth == 1:
                    missing.discard(value)
                elif event in {"start_map", "start_array"}:
                    depth += 1
                elif event in {"end_map", "end_array"}:
                    depth -= 1
        except (ijson.JSONError, ValueError) as exc:
            raise ShapeError("Expected valid JSON") from exc
        if missing:
            raise ShapeError(f"Missing required JSON key {min(missing)!r}")

    return validate


def validate_access(
    body: BinaryIO, *, content_type: str | None = None, forbidden: bool = False
) -> None:
    """Recognize login, CAPTCHA and soft error pages even when HTTP reports success."""
    prefix = body.read(_CHUNK_SIZE)
    encoding = "utf-8-sig"
    if prefix.startswith((codecs.BOM_UTF32_BE, codecs.BOM_UTF32_LE)):
        encoding = "utf-32"
    elif prefix.startswith((codecs.BOM_UTF16_BE, codecs.BOM_UTF16_LE)):
        encoding = "utf-16"
    decoder = codecs.getincrementaldecoder(encoding)(errors="replace")
    text = decoder.decode(prefix)
    media_type = (content_type or "").partition(";")[0].strip().lower()
    is_html = media_type in {"text/html", "application/xhtml+xml"}
    if not is_html and not text.lstrip().startswith("<"):
        if len(prefix) < _CHUNK_SIZE:
            _check_error_text(text, forbidden=forbidden)
        return

    page = _AccessPage(forbidden=forbidden)
    page.feed(text)
    while chunk := body.read(_CHUNK_SIZE):
        page.feed(decoder.decode(chunk))
    page.feed(decoder.decode(b"", final=True))
    page.close()
    _check_error_text(page.page_text, forbidden=forbidden)


def check_content_type(actual: str | None, expected: str | tuple[str, ...]) -> None:
    """Require the expected response media type, ignoring its parameters."""
    types = (expected,) if isinstance(expected, str) else expected
    if (actual or "").partition(";")[0].strip().lower() not in (
        value.lower() for value in types
    ):
        raise ShapeError(f"Expected content type {expected}, received {actual!r}")


def check_count(actual: int, expected: int) -> None:
    """Require the observed count to match the reported record count."""
    if actual != expected:
        raise ShapeError(f"Expected {expected} records, received {actual}")
