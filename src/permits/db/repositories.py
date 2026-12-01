"""Postgres access to issuers, coverage cells and discovery records."""

from psycopg import Connection
from psycopg.rows import class_row

from permits.core.models import Candidate, Cell, Issuer, Params, Source, Task


class Repositories:
    """Read and update registry records, including source-to-cell relationships."""

    def __init__(self, connection: Connection) -> None:
        self._connection = connection

    def get_issuer(self, issuer_id: str) -> Issuer:
        """Load an issuer by its stable ID."""
        raise NotImplementedError

    def issuers_by_id(self, issuer_ids: set[str]) -> dict[str, Issuer]:
        """Load all requested issuers; unknown non-null IDs are an error."""
        if not issuer_ids:
            return {}
        with (
            self._connection.transaction(),
            self._connection.cursor(row_factory=class_row(Issuer)) as cursor,
        ):
            rows = cursor.execute(
                "SELECT * FROM issuers WHERE issuer_id = ANY(%s)",
                (sorted(issuer_ids),),
            ).fetchall()
        issuers = {issuer.issuer_id: issuer for issuer in rows}
        missing = issuer_ids - issuers.keys()
        if missing:
            raise ValueError(f"Unknown issuer IDs: {', '.join(sorted(missing))}")
        return issuers

    def tasks_for_source(self, source_id: str) -> list[Task]:
        """Read this source's queue snapshots for tier 1 completeness checks."""
        raise NotImplementedError

    def record_check(
        self, source_id: str, name: str, passed: bool, details: Params
    ) -> None:
        """Store a completeness result with the evidence supporting it."""
        raise NotImplementedError

    def get_source(self, source_id: str) -> Source:
        """Load a registered source and its platform configuration."""
        raise NotImplementedError

    def list_cells(self, issuer_id: str) -> list[Cell]:
        """Read the issuer's expected permit types and coverage evidence."""
        raise NotImplementedError

    def save_candidate(self, candidate: Candidate) -> int:
        """Return the ID for the unique issuer and URL, including unknown issuers."""
        raise NotImplementedError

    def verify_source(
        self, candidate_id: int, source: Source, cells: list[Cell]
    ) -> None:
        """Record verification, host registration and source-cell links atomically."""
        raise NotImplementedError
