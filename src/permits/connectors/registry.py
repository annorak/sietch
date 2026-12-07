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
    etrakit,
    html_table,
    opengov,
    pdf_listing,
    socrata,
)
from permits.connectors.base import Connector
from permits.connectors.listing import ListingConfig, http_url
from permits.connectors.mock import MockConnector
from permits.core.config import Settings, load_settings
from permits.core.models import BuiltinFinder, Params
from permits.core.platforms import VendorAccessReview, VendorPlatform, load_platforms

COLLECTION_CONNECTORS: tuple[Connector, ...] = (
    MockConnector(),
    bulk_file,
    socrata,
    arcgis,
    ckan,
    accela,
    energov,
    etrakit,
    opengov,
    pdf_listing,
    html_table,
    directory_index,
)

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


def disabled_platforms(
    settings: Settings, connectors: Iterable[Connector] = COLLECTION_CONNECTORS
) -> frozenset[str]:
    """Hold collection unless this image and its registry both accept the platform."""
    try:
        entries = load_platforms()
    except FileNotFoundError:
        if settings.environment == "prod":
            raise
        return frozenset()
    if settings.environment != "prod":
        return frozenset(
            name
            for name, entry in entries.items()
            if isinstance(entry, VendorAccessReview)
        )
    disabled = set(entries)
    for connector in connectors:
        name = connector.platform
        if name in BuiltinFinder:
            continue
        entry = entries.get(name)
        if (
            entry is None
            or isinstance(entry, VendorAccessReview)
            or isinstance(entry, VendorPlatform)
            and not entry.accepts(connector.version)
        ):
            disabled.add(name)
        else:
            disabled.discard(name)
    return frozenset(disabled)


def build_registry(
    connectors: Iterable[Connector] | None = None,
) -> dict[str, Connector]:
    """Index supplied connectors and reject duplicate platform names at startup."""
    registry: dict[str, Connector] = {}
    for connector in COLLECTION_CONNECTORS if connectors is None else connectors:
        if connector.platform in registry:
            raise ValueError(f"Duplicate connector platform: {connector.platform}")
        registry[connector.platform] = connector
    disabled = disabled_platforms(load_settings(), registry.values())
    return {
        name: connector for name, connector in registry.items() if name not in disabled
    }
