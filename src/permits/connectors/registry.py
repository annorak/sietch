"""Index wired platform and discovery connectors by source.platform."""

from collections.abc import Iterable

from permits.connectors.base import Connector
from permits.connectors.mock import MockConnector


def build_registry(
    connectors: Iterable[Connector] | None = None,
) -> dict[str, Connector]:
    """Index supplied connectors and reject duplicate platform names at startup."""
    registry: dict[str, Connector] = {}
    for connector in (MockConnector(),) if connectors is None else connectors:
        if connector.platform in registry:
            raise ValueError(f"Duplicate connector platform: {connector.platform}")
        registry[connector.platform] = connector
    return registry
