"""Recover and publish Postgres staging batches to raw.fetches."""

from permits.db.repositories import Repositories
from permits.iceberg.catalog import Catalog
from permits.storage.staging import Staging


def commit_once(staging: Staging, catalog: Catalog, repositories: Repositories) -> int:
    """Under one lock, recover pending batches, then commit up to 50,000 new rows."""
    raise NotImplementedError
