"""Inspect response bodies before saving or treating a request as successful."""

import codecs
import json
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Any, BinaryIO
from urllib.parse import parse_qs, urlsplit
from zipfile import is_zipfile

import ijson  # type: ignore[import-untyped]

from permits.fetch.errors import BlockedError, ShapeError, TemporaryError

type Validator = Callable[[BinaryIO], None]


@dataclass(frozen=True)
class ValidateAtUrl:
    """Validate content that depends on the response URL after redirects."""

    check: Callable[[BinaryIO, str], None]


@dataclass(frozen=True)
class ValidateHtml:
    """Validate HTML in a response that may also carry non-HTML resources."""

    check: Validator


@dataclass(frozen=True)
class ValidateNotFound:
    """Opt in to validating GET 404 bodies, retaining their original HTTP status."""

    check: Callable[[BinaryIO, int, str], None]


type ContentValidator = Validator | ValidateAtUrl | ValidateHtml | ValidateNotFound

_CHUNK_SIZE = 64 * 1024
_MESSAGE_LIMIT = 256
CAPTCHA_WIDGET_CLASSES = frozenset({"g-recaptcha", "h-captcha", "cf-turnstile"})
_SOFT_ERROR = re.compile(
    r"(?:(?:http\s+)?(?:error\s+)?5\d\d\s*[-:]?\s*)?"
    r"(?:internal server error|service (?:temporarily )?unavailable|"
    r"temporarily unavailable|bad gateway|gateway timeout|an error (?:has )?occurred)"
    r"\.?(?:\s+please try again later\.?)?",
    re.IGNORECASE,
)


_CHALLENGE_SCRIPT = re.compile(
    r"/cdn-cgi/challenge-platform/(?:[^/'\"?\s]+/)*orchestrate/chl_page/"
)
_CHALLENGE_PROMPT = re.compile(
    r"verify (?:that )?you are (?:a )?human|checking your browser|security (?:check|verification)",
    re.IGNORECASE,
)


def check_challenge_header(mitigated: str | None) -> None:
    if mitigated and mitigated.strip().lower() == "challenge":
        raise BlockedError("Cloudflare challenge response", "captcha")


def _check_captcha_url(src: str, status: int) -> bool:
    """Reject interstitial orchestration and recognize embedded CAPTCHA resources."""
    try:
        url = urlsplit(src)
    except ValueError:
        return False
    host = url.hostname or ""
    if url.scheme not in {"", "http", "https"}:
        return False
    if _CHALLENGE_SCRIPT.match(url.path):
        raise BlockedError("Cloudflare interstitial challenge script", "captcha")
    if url.path.startswith("/cdn-cgi/challenge-platform/"):
        return status in {403, 503}
    if host == "hcaptcha.com" or host.endswith(".hcaptcha.com"):
        return True
    if host == "challenges.cloudflare.com":
        return url.path.startswith("/turnstile/")
    return (
        host
        in {
            "google.com",
            "www.google.com",
            "recaptcha.net",
            "www.recaptcha.net",
        }
        and url.path.startswith("/recaptcha/")
        and "render" not in parse_qs(url.query, keep_blank_values=True)
    )


class _AccessPage(HTMLParser):
    def __init__(self, status: int) -> None:
        super().__init__()
        self.status = status
        self.heading: str | None = None
        self.page_text = ""
        self.hidden: str | None = None
        self.has_password = False
        self.has_captcha_widget = False
        self.has_captcha_script = False
        self.has_soft_error = False
        self.has_links_or_controls = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"title", "h1"}:
            self.heading = ""
        if tag in {"script", "style"}:
            self.hidden = tag
        attributes = dict(attrs)
        if tag in {"input", "table", "select", "textarea"} or (
            tag == "a" and attributes.get("href")
        ):
            self.has_links_or_controls = True
        if tag in {"script", "iframe"} and _check_captcha_url(
            attributes.get("src") or "", self.status
        ):
            if tag == "script":
                self.has_captcha_script = True
            else:
                self.has_captcha_widget = True
        if (
            tag == "input"
            and (attributes.get("type") or "").strip().lower() == "password"
        ):
            self.has_password = True
        classes = (attributes.get("class") or "").split()
        if CAPTCHA_WIDGET_CLASSES.intersection(classes):
            self.has_captcha_widget = True

    def handle_data(self, data: str) -> None:
        if self.hidden:
            if (
                self.hidden == "script"
                and "window._cf_chl_opt" in data
                and _CHALLENGE_SCRIPT.search(data)
            ):
                raise BlockedError(
                    "Cloudflare interstitial challenge script", "captcha"
                )
            return
        if len(self.page_text) < _MESSAGE_LIMIT:
            self.page_text = (self.page_text + data).lstrip()[:_MESSAGE_LIMIT]
        if self.heading is not None and len(self.heading) < _MESSAGE_LIMIT:
            self.heading = (self.heading + data).lstrip()[:_MESSAGE_LIMIT]

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style"}:
            self.hidden = None
        if tag in {"title", "h1"} and self.heading is not None:
            self.check_message(self.heading)
            self.heading = None

    def check_message(self, text: str) -> None:
        if self.status in {403, 503} and text.strip().casefold() == "just a moment...":
            raise BlockedError(f"HTTP {self.status} challenge page", "captcha")
        if _SOFT_ERROR.fullmatch(" ".join(text.split())):
            self.has_soft_error = True

    def diagnose(self) -> None:
        challenge_prompt = not self.page_text.strip() or (
            len(self.page_text) < _MESSAGE_LIMIT
            and (
                _CHALLENGE_PROMPT.search(self.page_text) is not None
                or self.status in {403, 503}
                and not self.has_links_or_controls
            )
        )
        if self.status == 503 and not challenge_prompt:
            return
        if self.has_captcha_widget or (self.has_captcha_script and challenge_prompt):
            raise BlockedError("Page requires a CAPTCHA", "captcha")
        if self.status != 503 and self.has_password:
            raise BlockedError("Login page contains a password input")
        if self.status == 200 and self.has_soft_error:
            raise TemporaryError(
                "Server returned an error message with a successful HTTP status"
            )


def validate_pdf(body: BinaryIO) -> None:
    """Require the PDF signature and raise ShapeError for mismatched bytes."""
    if body.read(5) != b"%PDF-":
        raise ShapeError("Expected PDF signature %PDF- at the start of the response")


def validate_bulk_file(file_format: str) -> Validator:
    """Check a download's envelope without parsing rows or unpacking archives."""
    if file_format == "pdf":
        return validate_pdf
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


def iter_json_events(body: BinaryIO) -> Iterator[tuple[str, Any]]:
    """Stream JSON tokens, including documents encoded as UTF-16 or UTF-32."""
    try:
        encoding = json.detect_encoding(body.read(4))
        body.seek(0)
        source = body
        if encoding != "utf-8":
            chunks = iter(lambda: body.read(_CHUNK_SIZE), b"")
            text = codecs.iterdecode(chunks, encoding)
            source = ijson.from_iter(part.encode("utf-8") for part in text)
        yield from ijson.basic_parse(source)
    except (ijson.JSONError, ValueError) as exc:
        raise ShapeError("Expected valid JSON") from exc


def require_json_keys(*keys: str) -> Validator:
    """Build a validator for the fields required by a platform response."""

    def validate(body: BinaryIO) -> None:
        missing = set(keys)
        events = iter_json_events(body)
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
        if missing:
            raise ShapeError(f"Missing required JSON key {min(missing)!r}")

    return validate


def _inspect_page(
    body: BinaryIO, content_type: str | None, status: int
) -> _AccessPage | None:
    body.seek(0)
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
        if (
            status == 200
            and len(prefix) < _CHUNK_SIZE
            and _SOFT_ERROR.fullmatch(" ".join(text.split()))
        ):
            raise TemporaryError(
                "Server returned an error message with a successful HTTP status"
            )
        return None

    page = _AccessPage(status)
    page.feed(text)
    while chunk := body.read(_CHUNK_SIZE):
        page.feed(decoder.decode(chunk))
    page.feed(decoder.decode(b"", final=True))
    page.close()
    page.check_message(page.page_text)
    return page


def validate_access(
    body: BinaryIO, *, content_type: str | None = None, status: int = 200
) -> None:
    """Diagnose access barriers when there is no usable response (e.g. HTTP 403)."""
    page = _inspect_page(body, content_type, status)
    if page is not None:
        page.diagnose()


def validate_content(
    body: BinaryIO,
    *,
    final_url: str,
    content_type: str | None,
    validate: ContentValidator | None,
    expected_content_type: str | tuple[str, ...] | None = None,
    status: int = 200,
) -> None:
    """Reject interstitials, require the expected content and diagnose failed shapes."""
    page = _inspect_page(body, content_type, status)
    if isinstance(validate, ValidateHtml):
        validate = validate.check if page is not None else None
    try:
        if expected_content_type is not None:
            check_content_type(content_type, expected_content_type)
        media_type = (content_type or "").partition(";")[0].strip().lower()
        if media_type == "application/pdf" and validate is not validate_pdf:
            body.seek(0)
            validate_pdf(body)
        if validate is not None:
            body.seek(0)
            if isinstance(validate, ValidateNotFound):
                validate.check(body, status, final_url)
            elif isinstance(validate, ValidateAtUrl):
                validate.check(body, final_url)
            else:
                validate(body)
        elif page is not None:
            raise ShapeError("HTML responses require a content validator")
    except ShapeError:
        if page is not None:
            page.diagnose()
        raise
    body.seek(0)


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
