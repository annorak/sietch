"""Track requests and the provenance of files received from an agency."""

from datetime import date
from typing import BinaryIO
from uuid import UUID

from permits.core.models import RequestStatus
from permits.storage.raw import RawStore
from permits.storage.staging import Staging


class Tracker:
    """Own coordinator-driven updates to the records_requests table."""

    def update_status(self, request_id: int, status: RequestStatus, note: str) -> None:
        """Record a request transition and its supporting note."""
        raise NotImplementedError

    def due(self, as_of: date) -> list[int]:
        """List request IDs due for follow-up by the supplied date."""
        raise NotImplementedError

    def ingest(
        self,
        request_id: int,
        body: BinaryIO,
        operator: str,
        note: str,
        raw: RawStore,
        staging: Staging,
    ) -> UUID:
        """Upload a received file, then stage its request ID, operator and note."""
        raise NotImplementedError
