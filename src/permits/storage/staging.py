"""Postgres staging for downloads waiting for an Iceberg commit."""

from contextlib import AbstractContextManager
from uuid import UUID

from psycopg import Connection
from psycopg.types.json import Jsonb

from permits.core.models import FetchRecord


class Staging:
    """Own fetch_staging writes and the single-committer advisory lock."""

    def __init__(self, connection: Connection) -> None:
        self._connection = connection

    def insert(self, record: FetchRecord) -> None:
        """Commit a fetch on the worker's idle connection once the object exists."""
        params = vars(record).copy()
        for name in ("task_params", "request_params", "response_headers"):
            if params[name] is not None:
                params[name] = Jsonb(params[name])
        with self._connection.transaction():
            self._connection.execute(
                """
                INSERT INTO fetch_staging (
                    fetch_id, origin, task_id, task_kind, task_params, source_id,
                    issuer_id, request_id, url, final_url, method, request_params,
                    status_code, response_headers, content_type, bytes, sha256, s3_key,
                    fetched_at, connector, connector_version, operator, note, batch_id
                ) VALUES (
                    %(fetch_id)s, %(origin)s, %(task_id)s, %(task_kind)s, %(task_params)s,
                    %(source_id)s, %(issuer_id)s, %(request_id)s, %(url)s, %(final_url)s,
                    %(method)s, %(request_params)s, %(status_code)s, %(response_headers)s,
                    %(content_type)s, %(bytes)s, %(sha256)s, %(s3_key)s, %(fetched_at)s,
                    %(connector)s, %(connector_version)s, %(operator)s, %(note)s, %(batch_id)s
                )
                """,
                params,
            )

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
