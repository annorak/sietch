"""F3 through F5 inherit Finder's typed hooks. F6 is a human decision."""

from permits.discovery.finders import Finder


class VendorFingerprintFinder(Finder):
    """F3 certificate and archive searches, followed by ordinary verification."""

    platform = "finder-vendor-fingerprints"


class WebsiteCrawlFinder(Finder):
    """F4 official-site crawling, capped at depth two and 50 pages per issuer."""

    platform = "finder-website-crawl"


class SearchLlmFinder(Finder):
    """F5 budgeted search and typed classification; below 0.8 needs review."""

    platform = "finder-search-llm"
