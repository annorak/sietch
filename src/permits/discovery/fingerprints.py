"""Match reviewed platform rules against URLs and saved pages."""

import re
from pathlib import Path
from urllib.parse import urlsplit

from yaml import YAMLError

from permits.core.html import PageEvidence, page_text
from permits.core.models import Fetched, Params
from permits.core.yaml import parse_yaml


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
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username:
        return None
    text = page_text(page) if page is not None else ""
    matches = []
    for name, rule in rules.items():
        if not isinstance(rule, dict):
            raise TypeError("Fingerprint rule must be a mapping")
        pattern, markers = rule.get("url_pattern"), rule.get("page_markers", [])
        matched = (
            isinstance(pattern, str)
            and re.search(pattern, url, re.IGNORECASE) is not None
        )
        if isinstance(markers, list):
            matched = matched or any(
                isinstance(m, str) and m.casefold() in text.casefold() for m in markers
            )
        if rule.get("permit_pdf_links") is True:
            page_evidence = PageEvidence()
            page_evidence.feed(text)
            matched = matched or page_evidence.pdf_links >= 3
        if matched:
            matches.append(name)
    return matches[0] if len(matches) == 1 else None
