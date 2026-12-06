"""Classified fetch failures handled by the worker."""

from typing import Literal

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


class PlainForbiddenError(TemporaryError):
    """A 403 response with no recognized login or challenge page."""


class BlockedError(Exception):
    """An access restriction or robots rule prevents a public request."""

    def __init__(
        self,
        message: str,
        access: Literal[
            "login_required", "captcha", "blocked", "robots"
        ] = "login_required",
    ) -> None:
        super().__init__(message)
        self.reason = access
        self.access: Literal["login_required", "captcha", "blocked"] = (
            "blocked" if access == "robots" else access
        )

    @property
    def outcome_note(self) -> str:
        """Use the policy reason in task history and records-request drafts."""
        return self.reason if self.reason == "robots" else str(self)


class GoneError(Exception):
    """A missing or moved source requires rediscovery."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class ShapeError(Exception):
    """The response violates the expected format or schema."""


class BrowserRequired(Exception):
    """The public search needs rendering in the browser lane."""
