"""Probe candidates and check access and issuer evidence before promotion."""

from permits.connectors.base import Connector
from permits.core.models import Candidate, Issuer, ProbeResult
from permits.fetch.fetcher import Fetcher


def verify(
    candidate: Candidate, issuer: Issuer, connector: Connector, fetch: Fetcher
) -> ProbeResult:
    """Check the matched platform, public access and issuer identity for a candidate."""
    raise NotImplementedError
