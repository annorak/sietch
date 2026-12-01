"""Index wired platform and discovery connectors by source.platform."""

from collections.abc import Iterable

from permits.connectors.base import Connector


def build_registry(connectors: Iterable[Connector]) -> dict[str, Connector]:
    """Index supplied connectors and reject duplicate platform names at startup."""
    raise NotImplementedError
