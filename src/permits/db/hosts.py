"""Global per-host request budgets in Postgres."""

from datetime import datetime


class Hosts:
    """Share send slots, pauses and consecutive failure counts across workers."""

    def reserve(self, host: str) -> datetime:
        """Atomically reserve a slot for the actual request host."""
        raise NotImplementedError

    def record_response(self, host: str, *, succeeded: bool) -> None:
        """Reset or increment the failure count and apply the section 9.6 pause."""
        raise NotImplementedError
