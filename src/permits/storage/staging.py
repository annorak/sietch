"""Postgres staging for downloads waiting for an Iceberg commit."""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from typing import NamedTuple
from uuid import UUID, uuid4

from psycopg import Connection
from psycopg.pq import TransactionStatus
from psycopg.rows import class_row
from psycopg.types.json import Jsonb

from permits.core.models import FetchRecord

_COMMIT_LOCK = 0x7065726D697473


class FileValidators(NamedTuple):
    final_url: str
    etag: str | None
    last_modified: str | None


class CachedGet(NamedTuple):
    fetch_id: UUID
    fetched_at: datetime
    final_url: str
    status_code: int
    headers: dict[str, str]
    sha256: str


class Staging:
    """Own staging writes and the committer's session advisory lock.

    Committer methods require an idle, dedicated connection. Autocommit may be
    enabled or disabled; each operation commits its own top-level transaction.
    Never share the connection with another thread or an enclosing transaction.
    """

    def __init__(self, connection: Connection) -> None:
        self._connection = connection

    def file_validators(
        self, source_id: str, url: str, file_format: str, version: str
    ) -> FileValidators | None:
        """Look up the validators of a previously saved representation."""
        with self._connection.transaction():
            row = self._connection.execute(
                "SELECT final_url, etag, last_modified FROM bulk_file_validators "
                "WHERE source_id = %s AND url = %s AND file_format = %s AND connector_version = %s",
                (source_id, url, file_format, version),
            ).fetchone()
        return FileValidators(*row) if row is not None else None

    def cached_get(self, key: str, max_days: int) -> CachedGet | None:
        with self._connection.transaction():
            row = self._connection.execute(
                "SELECT fetch_id, fetched_at, final_url, status_code, headers, sha256 "
                "FROM finder_response_cache WHERE request_key=%s AND fetched_at <= now() "
                "AND now() - fetched_at < make_interval(days => %s)",
                (key, max_days),
            ).fetchone()
        return CachedGet(*row) if row else None

    def record_cache_use(self, task_id: int, response: CachedGet) -> None:
        with self._connection.transaction():
            self._connection.execute(
                "INSERT INTO finder_cache_uses (task_id, fetch_id, fetched_at) "
                "VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
                (task_id, response.fetch_id, response.fetched_at),
            )

    def insert(
        self,
        record: FetchRecord,
        *,
        file_format: str | None = None,
        cache_key: str | None = None,
    ) -> None:
        """Commit a fetch on the worker's idle connection once the object exists."""
        if record.batch_id is not None:
            raise ValueError("Only the committer may assign a staging batch ID")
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
            if cache_key is not None:
                self._connection.execute(
                    """
                    INSERT INTO finder_response_cache AS c
                        (request_key, fetch_id, fetched_at, final_url, status_code, headers, sha256)
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (request_key) DO UPDATE SET
                        (fetch_id, fetched_at, final_url, status_code, headers, sha256) =
                        (EXCLUDED.fetch_id, EXCLUDED.fetched_at, EXCLUDED.final_url,
                         EXCLUDED.status_code, EXCLUDED.headers, EXCLUDED.sha256)
                    WHERE c.fetched_at <= EXCLUDED.fetched_at OR c.fetched_at > clock_timestamp()
                    """,
                    (
                        cache_key,
                        record.fetch_id,
                        record.fetched_at,
                        record.final_url,
                        record.status_code,
                        params["response_headers"],
                        record.sha256,
                    ),
                )
            if file_format is not None:
                headers = record.response_headers or {}
                self._connection.execute(
                    """
                    INSERT INTO bulk_file_validators
                        (source_id, url, final_url, etag, last_modified, file_format, connector_version)
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (source_id, url) DO UPDATE SET final_url = EXCLUDED.final_url,
                        etag = EXCLUDED.etag, last_modified = EXCLUDED.last_modified,
                        file_format = EXCLUDED.file_format, connector_version = EXCLUDED.connector_version
                    """,
                    (
                        record.source_id,
                        record.url,
                        record.final_url,
                        headers.get("etag"),
                        headers.get("last-modified"),
                        file_format,
                        record.connector_version,
                    ),
                )

    def _require_idle(self) -> None:
        if self._connection.info.transaction_status != TransactionStatus.IDLE:
            raise RuntimeError("Staging requires an idle, dedicated connection")

    @contextmanager
    def commit_lock(self) -> Iterator[None]:
        """Hold the Postgres advisory lock across recovery, append and cleanup."""
        self._require_idle()
        with self._connection.transaction():
            self._connection.execute("SELECT pg_advisory_lock(%s)", (_COMMIT_LOCK,))
        try:
            yield
        finally:
            if not self._connection.closed:
                with self._connection.transaction():
                    self._connection.execute(
                        "SELECT pg_advisory_unlock(%s)", (_COMMIT_LOCK,)
                    )

    def pending_batches(self) -> list[UUID]:
        """Return durable batch IDs left by interrupted commits."""
        self._require_idle()
        with self._connection.transaction():
            rows = self._connection.execute(
                "SELECT batch_id FROM fetch_staging WHERE batch_id IS NOT NULL "
                "GROUP BY batch_id ORDER BY min(fetched_at), batch_id"
            ).fetchall()
        return [row[0] for row in rows]

    def claim_batch(self, limit: int) -> UUID | None:
        """Assign a durable ID to the oldest unbatched rows, or return None if empty."""
        self._require_idle()
        if limit <= 0:
            raise ValueError("Batch limit must be positive")
        batch_id = uuid4()
        with self._connection.transaction():
            result = self._connection.execute(
                "UPDATE fetch_staging SET batch_id = %s WHERE fetch_id IN ("
                "SELECT fetch_id FROM fetch_staging WHERE batch_id IS NULL "
                "ORDER BY fetched_at, fetch_id LIMIT %s FOR UPDATE)",
                (batch_id, limit),
            )
        return batch_id if result.rowcount else None

    def read_batch(self, batch_id: UUID) -> list[FetchRecord]:
        """Load the rows belonging to this claimed batch."""
        self._require_idle()
        with (
            self._connection.transaction(),
            self._connection.cursor(row_factory=class_row(FetchRecord)) as cursor,
        ):
            return cursor.execute(
                "SELECT * FROM fetch_staging WHERE batch_id = %s "
                "ORDER BY fetched_at, fetch_id",
                (batch_id,),
            ).fetchall()

    def delete_batch(self, batch_id: UUID) -> None:
        """Remove staging rows after the manifest confirms the append."""
        self._require_idle()
        with self._connection.transaction():
            self._connection.execute(
                "DELETE FROM fetch_staging WHERE batch_id = %s", (batch_id,)
            )
