"""Shared discovery budget and evidence URL handling."""

from dataclasses import dataclass
from decimal import Decimal
from ipaddress import ip_address
from urllib.parse import urlsplit
from uuid import UUID


def is_public_discovery_host(host: str) -> bool:
    """Check a literal host without resolving names or probing a destination."""
    host = host.rstrip(".").casefold()
    try:
        return ip_address(host).is_global
    except ValueError:
        return "." in host and host != "localhost" and not host.endswith(".localhost")


def evidence_urls(*addresses: str) -> list[str]:
    """List public HTTP locations for display. The original evidence stays with its task."""
    locations = []
    for address in addresses:
        try:
            url = urlsplit(address)
        except ValueError:
            continue  # Malformed references remain in the declaration for verification.
        if url.scheme in {"http", "https"} and url.hostname:
            location = url._replace(
                netloc=url.netloc.rsplit("@", 1)[-1], query="", fragment=""
            ).geturl()
            if location not in locations:
                locations.append(location)
    return locations


@dataclass(frozen=True)
class DiscoveryBudget:
    run_id: UUID
    finder: str
    request_limit: int
    dollar_limit: Decimal


class FinderBudgetExceeded(Exception):
    """The run lacks the request allowance or funds for the next physical send."""
