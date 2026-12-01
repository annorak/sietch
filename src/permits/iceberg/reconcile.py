"""Compare an S3 Inventory snapshot with the manifest."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Reconciliation:
    """Counts and a report location for discrepancies, including raw orphans."""

    missing_objects: int
    orphan_objects: int
    report_uri: str


def reconcile(inventory_uri: str, manifest_table: str) -> Reconciliation:
    """Compare keys, report missing objects and list orphans without deleting them."""
    raise NotImplementedError
