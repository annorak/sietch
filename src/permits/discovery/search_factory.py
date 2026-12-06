"""Construct configured F5 providers outside pure finder parsing."""

from collections.abc import Mapping, Sequence

from permits.core.config import Settings
from permits.discovery.finders.matching import IssuerIdentity, IssuerIndex
from permits.discovery.finders.planned import SearchLlmFinder


def build_search_finder(
    settings: Settings,
    issuers: Sequence[IssuerIdentity] | IssuerIndex,
    codes: Sequence[str],
    *,
    active_cells: Mapping[str, Sequence[str]] | None = None,
) -> SearchLlmFinder:
    """Register missing credentials as incomplete work instead of omitting F5."""
    from permits.discovery.search_providers import BraveSearch, HaikuClassifier

    search = BraveSearch(settings.search) if settings.search.brave_api_key else None
    classifier = (
        HaikuClassifier(settings.search) if settings.search.anthropic_api_key else None
    )
    return SearchLlmFinder(
        issuers, codes, search, classifier, active_cells=active_cells
    )
