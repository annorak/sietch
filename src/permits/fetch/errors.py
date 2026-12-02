"""Classified fetch failures handled by the worker."""

from permits.db.hosts import HostBusyError as HostBusyError  # noqa: PLC0414


class TemporaryError(Exception):
    """Transient failure eligible for the bounded task retry schedule."""

    def __init__(self, message: str, retry_after_s: int | None = None) -> None:
        """Carry a retry hint in seconds when supplied by the host."""
        super().__init__(message)
        self.retry_after_s = retry_after_s

    retry_after_s: int | None


class RateLimitedError(TemporaryError):
    """A 429 or 503 response eligible for Retry-After handling."""


class BlockedError(Exception):
    """Authentication, authorization or CAPTCHA prevents public access."""


class GoneError(Exception):
    """A missing or moved source requires rediscovery."""


class ShapeError(Exception):
    """The response violates the expected format or schema."""
