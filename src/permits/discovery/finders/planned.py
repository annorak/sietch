"""F5 inherits Finder's typed hooks. F6 is a human decision."""

from permits.discovery.finders import Finder


class SearchLlmFinder(Finder):
    """F5 budgeted search and typed classification; below 0.8 needs review."""

    platform = "finder-search-llm"
