"""Recover and publish Postgres staging batches to raw.fetches."""

from collections.abc import Callable
from contextlib import AbstractContextManager
from uuid import UUID

from permits.db.repositories import Repositories
from permits.iceberg.catalog import Catalog
from permits.storage.staging import Staging


def commit_once(
    staging: Staging,
    open_manifest: Callable[[], AbstractContextManager[Catalog]],
    repositories: Repositories,
) -> int:
    """Return staged rows finalized, including recovered prior appends.

    Recover all pending batches, then claim at most 50,000 new rows. The staging
    connection must be dedicated and idle so claim and delete commit durably.
    """
    with staging.commit_lock(), open_manifest() as catalog:
        catalog.refresh()
        finalized = 0
        for batch_id in staging.pending_batches():
            finalized += _finish_batch(staging, catalog, repositories, batch_id, True)
        new_batch_id = staging.claim_batch(50_000)
        if new_batch_id is not None:
            finalized += _finish_batch(
                staging, catalog, repositories, new_batch_id, False
            )
        return finalized


def _finish_batch(
    staging: Staging,
    catalog: Catalog,
    repositories: Repositories,
    batch_id: UUID,
    is_recovering: bool,
) -> int:
    rows = staging.read_batch(batch_id)
    if not is_recovering or not catalog.contains_batch(batch_id):
        issuer_ids = {row.issuer_id for row in rows if row.issuer_id is not None}
        catalog.append_batch(batch_id, rows, repositories.issuers_by_id(issuer_ids))
    staging.delete_batch(batch_id)
    return len(rows)
