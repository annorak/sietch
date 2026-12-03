"""Archive an operator-supplied file in its caller's transaction."""

from datetime import UTC, datetime
from mimetypes import guess_type
from pathlib import Path
from typing import Literal
from uuid import uuid4

from psycopg import Connection

from permits.core.models import FetchRecord
from permits.storage.raw import RawStore
from permits.storage.staging import Staging


def stage_file(
    db: Connection,
    raw: RawStore,
    path: Path,
    *,
    issuer_id: str | None,
    request_id: int | None,
    operator: str,
    note: str,
    origin: Literal["manual", "records_request"],
) -> str:
    if not operator.strip() or not note.strip():
        raise ValueError("The operator and acquisition note must be nonblank.")
    content_type = guess_type(path.name)[0]
    with path.open("rb") as body:
        stored = raw.put(body, content_type=content_type)
    Staging(db).insert(
        FetchRecord(
            fetch_id=uuid4(),
            origin=origin,
            operator=operator,
            note=note,
            issuer_id=issuer_id,
            request_id=request_id,
            content_type=content_type,
            bytes=stored.size,
            sha256=stored.sha256,
            s3_key=stored.s3_key,
            fetched_at=datetime.now(UTC),
            task_id=None,
            task_kind=None,
            task_params=None,
            source_id=None,
            url=None,
            final_url=None,
            method=None,
            request_params=None,
            status_code=None,
            response_headers=None,
            connector=None,
            connector_version=None,
            batch_id=None,
        )
    )
    return stored.sha256
