"""Read-only comparisons of raw objects and the fetch manifest."""

from dataclasses import dataclass
from datetime import datetime
from time import monotonic, sleep
from typing import TYPE_CHECKING, Any

import boto3
from botocore.config import Config

from permits.core.config import Settings
from permits.storage.raw import DOCTOR_PROBE_KEY, raw_key

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client
    from pyiceberg.table import Table


@dataclass(frozen=True)
class Reconciliation:
    """Distinct missing and orphan keys, with the Athena report when available."""

    missing_keys: tuple[str, ...]
    orphan_keys: tuple[str, ...]
    report_uri: str | None = None

    @property
    def missing_objects(self) -> int:
        return len(self.missing_keys)

    @property
    def orphan_objects(self) -> int:
        return len(self.orphan_keys)


def reconcile(settings: Settings, s3_client: "S3Client") -> Reconciliation:
    """Read an existing manifest without creating catalogs, namespaces or tables."""
    if settings.environment == "local":
        from permits.iceberg.catalog import load_iceberg_catalog

        with load_iceberg_catalog(settings, initialize=False) as catalog:
            table = catalog.load_table(("raw", "fetches"))
            return reconcile_local(table, s3_client, settings.s3_bucket)
    if not settings.s3_inventory_bucket:
        raise ValueError("S3_INVENTORY_BUCKET is required for reconciliation")
    client = boto3.client(
        "athena",
        config=Config(connect_timeout=10, read_timeout=30, retries={"max_attempts": 3}),
    )
    try:
        return reconcile_inventory(settings, s3_client, client)
    finally:
        client.close()


def reconcile_local(
    table: "Table", s3_client: "S3Client", bucket: str
) -> Reconciliation:
    """Stream manifest batches and S3 pages, retaining identities and discrepancies."""
    expected = set()
    with table.scan(selected_fields=("sha256",)).to_arrow_batch_reader() as reader:
        for batch in reader:
            for digest in batch.column("sha256").to_pylist():
                expected.add(raw_key(digest))
    orphans = []
    for page in s3_client.get_paginator("list_objects_v2").paginate(
        Bucket=bucket, Prefix="raw/"
    ):
        for item in page.get("Contents", []):
            key = item["Key"]
            if key == DOCTOR_PROBE_KEY:
                continue
            if key in expected:
                expected.remove(key)
            else:
                orphans.append(key)
    return Reconciliation(tuple(sorted(expected)), tuple(sorted(orphans)))


def reconcile_inventory(
    settings: Settings, s3_client: "S3Client", athena: Any
) -> Reconciliation:
    """Compare one completed inventory delivery, never a union of daily snapshots."""
    inventory_bucket = settings.s3_inventory_bucket
    if not inventory_bucket:
        raise ValueError("S3_INVENTORY_BUCKET is required for reconciliation")
    prefix = f"inventory/{settings.s3_bucket}/raw-daily/hive/"
    latest_delivery = None
    for page in s3_client.get_paginator("list_objects_v2").paginate(
        Bucket=inventory_bucket, Prefix=prefix
    ):
        for item in page.get("Contents", []):
            relative = item["Key"][len(prefix) :]
            if relative.startswith("dt=") and relative.endswith("/symlink.txt"):
                delivery = relative[3 : -len("/symlink.txt")]
                datetime.strptime(delivery, "%Y-%m-%d-%H-%M")
                if latest_delivery is None or delivery > latest_delivery:
                    latest_delivery = delivery
    if latest_delivery is None:
        raise ValueError("No completed S3 Inventory delivery is available")
    delivery = latest_delivery
    cutoff = datetime.strptime(delivery, "%Y-%m-%d-%H-%M").strftime("%Y-%m-%d %H:%M:%S")
    bucket = settings.s3_bucket.replace("'", "''")
    # Bytes precede manifest commits. Rows committed after the inventory cutoff
    # cannot establish a missing object. Orphans use all rows so late commits
    # still resolve objects already present in this older inventory delivery.
    query = f"""
WITH inventory AS (
    SELECT DISTINCT key FROM raw.raw_inventory
    WHERE dt = '{delivery}' AND bucket = '{bucket}'
      AND starts_with(key, 'raw/') AND key <> '{DOCTOR_PROBE_KEY}'
), manifest AS (
    SELECT concat('raw/sha256/', substr(sha256, 1, 2), '/', sha256) AS key,
           committed_at
    FROM raw.fetches
), missing AS (
    SELECT DISTINCT m.key FROM manifest m
    LEFT JOIN inventory i ON m.key = i.key
    WHERE m.committed_at < TIMESTAMP '{cutoff}' AND i.key IS NULL
), orphan AS (
    SELECT i.key FROM inventory i
    LEFT JOIN manifest m ON i.key = m.key WHERE m.key IS NULL
)
SELECT 'missing' AS kind, key FROM missing
UNION ALL SELECT 'orphan' AS kind, key FROM orphan
ORDER BY kind, key
"""
    rows, report_uri = _query(athena, query, f"permits-{settings.environment}")
    missing, orphans = [], []
    for kind, key in rows:
        if kind == "missing":
            missing.append(key)
        elif kind == "orphan":
            orphans.append(key)
        else:
            raise ValueError(f"Unexpected reconciliation result kind: {kind}")
    return Reconciliation(tuple(missing), tuple(orphans), report_uri)


def _query(athena: Any, query: str, workgroup: str) -> tuple[list[list[str]], str]:
    query_id = athena.start_query_execution(
        QueryString=query,
        QueryExecutionContext={"Database": "raw"},
        WorkGroup=workgroup,
    )["QueryExecutionId"]
    deadline = monotonic() + 300
    while True:
        execution = athena.get_query_execution(QueryExecutionId=query_id)[
            "QueryExecution"
        ]
        status = execution["Status"]
        if status["State"] == "SUCCEEDED":
            break
        if status["State"] in {"FAILED", "CANCELLED"}:
            raise RuntimeError(f"Athena reconciliation {query_id}: {status}")
        if monotonic() >= deadline:
            athena.stop_query_execution(QueryExecutionId=query_id)
            raise TimeoutError(f"Athena reconciliation {query_id} timed out")
        sleep(1)
    rows = []
    first = True
    for page in athena.get_paginator("get_query_results").paginate(
        QueryExecutionId=query_id
    ):
        for row in page["ResultSet"]["Rows"]:
            if first:
                first = False
                continue
            rows.append([cell["VarCharValue"] for cell in row["Data"]])
    return rows, execution["ResultConfiguration"]["OutputLocation"]
