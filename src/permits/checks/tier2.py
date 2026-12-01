"""Batch checks of permit number gaps, BPS benchmarks and raw-object reconciliation."""

from permits.core.models import Source
from permits.db.repositories import Repositories
from permits.iceberg.catalog import Catalog
from permits.iceberg.reconcile import Reconciliation


def run_checks(
    source: Source,
    catalog: Catalog,
    repositories: Repositories,
    reconciliation: Reconciliation,
) -> None:
    """Record tier 2 findings for sign-off alongside the inventory comparison."""
    raise NotImplementedError
