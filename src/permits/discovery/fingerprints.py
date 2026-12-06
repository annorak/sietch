"""Match reviewed platform rules against URLs and saved pages."""

import json
import re
from pathlib import Path
from typing import BinaryIO
from urllib.parse import urlsplit

from bs4 import BeautifulSoup
from yaml import YAMLError

from permits.core.html import PageEvidence, page_text
from permits.core.models import Fetched, Params
from permits.core.yaml import parse_yaml
from permits.fetch.errors import ShapeError
from permits.fetch.fetcher import Fetcher
from permits.fetch.validators import ValidateAtUrl


def load_fingerprints(path: Path = Path("config/fingerprints.yaml")) -> Params:
    """Load the reviewed platform mapping, rejecting malformed rule values."""
    try:
        rules = parse_yaml(path.read_bytes())
    except YAMLError as error:
        raise ValueError(f"Invalid fingerprints YAML: {error}") from error
    if not isinstance(rules, dict):
        raise TypeError("Fingerprints must be a platform mapping")
    for name, rule in rules.items():
        if not isinstance(name, str) or not name.strip() or not isinstance(rule, dict):
            raise TypeError("Fingerprint rules must be named mappings")
        if set(rule) - {"url_pattern", "page_markers", "permit_pdf_links"}:
            raise ValueError(f"Unknown fingerprint setting for {name}")
        if "permit_pdf_links" in rule and type(rule["permit_pdf_links"]) is not bool:
            raise ValueError("permit_pdf_links must be a boolean")
        pattern = rule.get("url_pattern")
        if pattern is not None:
            if not isinstance(pattern, str) or not pattern.strip():
                raise ValueError("url_pattern must be a string")
            try:
                re.compile(pattern)
            except re.error as error:
                raise ValueError(f"Invalid URL pattern for {name}: {error}") from error
        markers = rule.get("page_markers", [])
        if not isinstance(markers, list) or any(
            not isinstance(x, str) or not x.strip() for x in markers
        ):
            raise ValueError("page_markers must be a list of nonempty strings")
        if pattern is None and not markers and rule.get("permit_pdf_links") is not True:
            raise ValueError(f"Fingerprint {name} has no matching criteria")
    return rules


def match_platform(url: str, page: Fetched | None, rules: Params) -> str | None:
    """Return one unambiguous configured platform, preserving the response stream."""
    matches, _ = _matching_platforms(
        url, page_text(page) if page is not None else "", rules
    )
    return matches[0] if len(matches) == 1 else None


def _matching_platforms(url: str, text: str, rules: Params) -> tuple[list[str], bool]:
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username:
        return [], False
    matches = []
    has_page_match = False
    for name, rule in rules.items():
        if not isinstance(rule, dict):
            raise TypeError("Fingerprint rule must be a mapping")
        pattern, markers = rule.get("url_pattern"), rule.get("page_markers", [])
        url_matches = (
            isinstance(pattern, str)
            and re.search(pattern, url, re.IGNORECASE) is not None
        )
        page_matches = isinstance(markers, list) and any(
            isinstance(m, str) and m.casefold() in text.casefold() for m in markers
        )
        if rule.get("permit_pdf_links") is True:
            page_evidence = PageEvidence()
            page_evidence.feed(text)
            page_matches = page_matches or page_evidence.pdf_links >= 3
        has_page_match |= page_matches
        if url_matches or page_matches:
            matches.append(name)
    return matches, has_page_match


def fetch_fingerprint(
    url: str, fetch: Fetcher, rules: Params
) -> tuple[str, str | None]:
    platform: str | None = None

    def validate(body: BinaryIO, address: str) -> None:
        nonlocal platform
        text = body.read().decode("utf-8-sig", errors="replace")
        matches, has_page_match = _matching_platforms(address, text, rules)
        platform = matches[0] if len(matches) == 1 else None
        if has_page_match:
            return
        if matches and text.lstrip().startswith(("{", "[")):
            try:
                if json.loads(text):
                    return
            except ValueError as error:
                raise ShapeError(
                    "Invalid JSON in platform fingerprint response"
                ) from error
        # Keep public permit evidence for manual identification. A heading alone
        # cannot establish that an unrecognized page with a form is public.
        soup = BeautifulSoup(text, "html.parser")
        selectors = "a[href], th"
        if soup.select_one("form, input, iframe, button") is None:
            selectors += ", h1, h2"
        for element in soup.select(selectors):
            label = f"{element.get('href', '')} {element.get_text(' ', strip=True)}"
            if "permit" in label.casefold() and not re.search(
                r"\b(?:log|sign)\s*in\b", label, re.IGNORECASE
            ):
                return
        raise ShapeError("No platform fingerprint or public permit content")

    page = fetch.get(url, validate=ValidateAtUrl(validate))
    return page.final_url, platform
