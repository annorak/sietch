"""Postgres staging for downloads waiting for an Iceberg commit."""

from contextlib import AbstractContextManager
from uuid import UUID

from permits.core.models import FetchRecord


class Staging:
    """Own fetch_staging writes and the single-committer advisory lock."""

    def insert(self, record: FetchRecord) -> None:
        """Stage provenance only after raw storage confirms the object exists."""
        raise NotImplementedError

    def commit_lock(self) -> AbstractContextManager[None]:
        """Hold the Postgres advisory lock across recovery, append and cleanup."""
        raise NotImplementedError

    def pending_batches(self) -> list[UUID]:
        """Return durable batch IDs left by interrupted commits."""
        raise NotImplementedError

    def claim_batch(self, limit: int) -> UUID | None:
        """Assign a durable ID to the oldest unbatched rows, or return None if empty."""
        raise NotImplementedError

    def read_batch(self, batch_id: UUID) -> list[FetchRecord]:
        """Load the rows belonging to this claimed batch."""
        raise NotImplementedError

    def delete_batch(self, batch_id: UUID) -> None:
        """Remove staging rows only after the snapshot confirms the append."""
        raise NotImplementedError
