"""Translate classified errors into connector outcomes."""

from permits.core.models import Outcome, Result
from permits.fetch.errors import BlockedError, GoneError, ShapeError, TemporaryError


def from_fetch_error(
    error: TemporaryError | BlockedError | GoneError | ShapeError,
) -> Result:
    """Map a classified error to section 9.6's outcome and retain its note or retry hint."""
    if isinstance(error, TemporaryError):
        return Result(Outcome.RETRY, note=str(error), retry_after_s=error.retry_after_s)
    if isinstance(error, BlockedError):
        return Result(Outcome.BLOCKED, note=str(error))
    if isinstance(error, GoneError):
        return Result(Outcome.GONE, note=str(error))
    return Result(Outcome.BROKEN, note=str(error))
