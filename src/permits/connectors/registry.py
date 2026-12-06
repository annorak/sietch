"""Index wired platform and discovery connectors by source.platform."""

from collections.abc import Iterable, Mapping
from typing import cast

from permits.connectors import (
    accela,
    arcgis,
    bulk_file,
    ckan,
    directory_index,
    energov,
    html_table,
    opengov,
    pdf_listing,
    socrata,
)
from permits.connectors.base import Connector
from permits.connectors.listing import ListingConfig, http_url
from permits.connectors.mock import MockConnector
from permits.core.config import load_settings
from permits.core.models import Params

LISTING_CONFIGS: dict[str, type[ListingConfig]] = {
    pdf_listing.platform: pdf_listing.PdfListingConfig,
    html_table.platform: html_table.HtmlTableConfig,
    directory_index.platform: directory_index.DirectoryIndexConfig,
}


def task_budgets(connectors: Mapping[str, Connector]) -> dict[str, dict[str, int]]:
    """Read optional per-kind claim durations declared by connectors."""
    return {
        platform: dict(budgets)
        for platform, connector in connectors.items()
        if (budgets := cast(Mapping[str, int], getattr(connector, "task_budgets", {})))
    }


def parse_listing_config(platform: str, url: str, params: Params) -> ListingConfig:
    """Bind a reviewed configuration to the URL being declared and verified."""
    config = LISTING_CONFIGS[platform].model_validate({"url": url, **params})
    if config.url != http_url(url):
        raise ValueError("The listing config URL must match the declared source URL")
    return config


def build_registry(
    connectors: Iterable[Connector] | None = None,
) -> dict[str, Connector]:
    """Index supplied connectors and reject duplicate platform names at startup."""
    registry: dict[str, Connector] = {}
    if connectors is None:
        connectors = (
            MockConnector(),
            bulk_file,
            socrata,
            arcgis,
            ckan,
            accela,
            energov,
            opengov,
            pdf_listing,
            html_table,
            directory_index,
        )
    disabled = load_settings().disabled_platforms
    seen: set[str] = set()
    for connector in connectors:
        if connector.platform in seen:
            raise ValueError(f"Duplicate connector platform: {connector.platform}")
        seen.add(connector.platform)
        if connector.platform not in disabled:
            registry[connector.platform] = connector
    return registry
