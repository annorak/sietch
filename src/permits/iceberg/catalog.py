"""Access to raw.fetches and its snapshot summaries."""

from collections.abc import Mapping, Sequence
from uuid import UUID

from permits.core.models import FetchRecord, Issuer


class Catalog:
    """Access the same manifest through Glue in production or a local SQL catalog."""

    def contains_batch(self, batch_id: UUID) -> bool:
        """Look for a prior append in retained Iceberg snapshot summaries."""
        raise NotImplementedError

    def append_batch(
        self, batch_id: UUID, rows: Sequence[FetchRecord], issuers: Mapping[str, Issuer]
    ) -> None:
        """Enrich rows and atomically append them with batch_id in snapshot metadata."""
        raise NotImplementedError
