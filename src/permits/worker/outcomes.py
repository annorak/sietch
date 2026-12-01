"""Translate classified errors into connector outcomes."""

from permits.core.models import Result
from permits.fetch.errors import BlockedError, GoneError, ShapeError, TemporaryError


def from_fetch_error(
    error: TemporaryError | BlockedError | GoneError | ShapeError,
) -> Result:
    """Map a classified error to section 9.6's outcome and retain its note or retry hint."""
    raise NotImplementedError
