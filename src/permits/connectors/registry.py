"""Index wired platform and discovery connectors by source.platform."""

from collections.abc import Iterable

from permits.connectors import (
    accela,
    arcgis,
    bulk_file,
    ckan,
    energov,
    opengov,
    socrata,
)
from permits.connectors.base import Connector
from permits.connectors.mock import MockConnector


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
        )
    for connector in connectors:
        if connector.platform in registry:
            raise ValueError(f"Duplicate connector platform: {connector.platform}")
        registry[connector.platform] = connector
    return registry
