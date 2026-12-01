"""Classified fetch failures handled by the worker."""

from datetime import datetime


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


class HostBusyError(Exception):
    """Return a task to the queue without consuming an attempt."""

    def __init__(self, send_at: datetime) -> None:
        """Carry the next eligible send time for postponement."""
        super().__init__(f"Host slot available at {send_at.isoformat()}")
        self.send_at = send_at

    send_at: datetime
