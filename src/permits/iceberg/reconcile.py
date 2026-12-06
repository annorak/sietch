"""Read-only comparisons of raw objects and the fetch manifest."""

from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from re import fullmatch
from time import monotonic, sleep
from typing import TYPE_CHECKING, Any

import boto3
from botocore.config import Config

from permits.core.config import Settings
from permits.storage.raw import DOCTOR_MULTIPART_PATTERN, DOCTOR_PROBE_KEY, raw_key

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client
    from pyiceberg.table import Table

_PUBLISHED_SAMPLE_LIMIT = 100


@dataclass(frozen=True)
class Reconciliation:
    """Exact totals and keys, sampled only for published Athena comparisons."""

    missing_keys: tuple[str, ...]
    orphan_keys: tuple[str, ...]
    missing_objects: int
    orphan_objects: int
    report_uri: str | None = None
    storage_daily: tuple[tuple[str, int, int], ...] = ()
    inventory_at: datetime | None = None


def reconcile(
    settings: Settings, s3_client: "S3Client", *, include_storage: bool = False
) -> Reconciliation:
    """Read an existing manifest without creating catalogs, namespaces or tables."""
    if settings.environment == "local":
        from permits.iceberg.catalog import load_iceberg_catalog

        with load_iceberg_catalog(settings, initialize=False) as catalog:
            table = catalog.load_table(("raw", "fetches"))
            return reconcile_local(
                table, s3_client, settings.s3_bucket, include_storage=include_storage
            )
    if not settings.s3_inventory_bucket:
        raise ValueError("S3_INVENTORY_BUCKET is required for reconciliation")
    client = boto3.client(
        "athena",
        config=Config(connect_timeout=10, read_timeout=30, retries={"max_attempts": 3}),
    )
    try:
        return reconcile_inventory(
            settings, s3_client, client, include_storage=include_storage
        )
    finally:
        client.close()


def reconcile_local(
    table: "Table", s3_client: "S3Client", bucket: str, *, include_storage: bool = False
) -> Reconciliation:
    """Stream manifest batches and S3 pages, retaining identities and discrepancies."""
    expected = set()
    with table.scan(selected_fields=("sha256",)).to_arrow_batch_reader() as reader:
        for batch in reader:
            for digest in batch.column("sha256").to_pylist():
                expected.add(raw_key(digest))
    orphans = []
    objects_by_day: Counter[str] = Counter()
    bytes_by_day: Counter[str] = Counter()
    for page in s3_client.get_paginator("list_objects_v2").paginate(
        Bucket=bucket, Prefix="raw/"
    ):
        for item in page.get("Contents", []):
            key = item["Key"]
            if key == DOCTOR_PROBE_KEY or fullmatch(DOCTOR_MULTIPART_PATTERN, key):
                continue
            if include_storage and key.startswith("raw/sha256/"):
                day = item["LastModified"].astimezone(UTC).date().isoformat()
                objects_by_day[day] += 1
                bytes_by_day[day] += item["Size"]
            if key in expected:
                expected.remove(key)
            else:
                orphans.append(key)
    return Reconciliation(
        tuple(sorted(expected)),
        tuple(sorted(orphans)),
        missing_objects=len(expected),
        orphan_objects=len(orphans),
        storage_daily=tuple(
            (day, count, bytes_by_day[day])
            for day, count in sorted(objects_by_day.items())
        ),
    )


def reconcile_inventory(
    settings: Settings,
    s3_client: "S3Client",
    athena: Any,
    *,
    include_storage: bool = False,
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
      AND NOT regexp_like(key, '{DOCTOR_MULTIPART_PATTERN}')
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
), discrepancies AS (
    SELECT 'missing' AS kind, key FROM missing
    UNION ALL SELECT 'orphan' AS kind, key FROM orphan
)
"""
    if include_storage:
        query += """
SELECT kind, key, count(*) OVER (PARTITION BY kind) AS object_count,
       row_number() OVER (PARTITION BY kind ORDER BY key) AS ordinal
FROM discrepancies ORDER BY ordinal, kind
"""
    else:
        query += "SELECT kind, key FROM discrepancies ORDER BY kind, key"
    rows, report_uri = _query(
        athena,
        query,
        f"permits-{settings.environment}",
        max_rows=_PUBLISHED_SAMPLE_LIMIT if include_storage else None,
    )
    missing, orphans = [], []
    counts: Counter[str] = Counter()
    for row in rows:
        kind, key = row[:2]
        if kind == "missing":
            missing.append(key)
        elif kind == "orphan":
            orphans.append(key)
        else:
            raise ValueError(f"Unexpected reconciliation result kind: {kind}")
        counts[kind] = int(row[2]) if include_storage else counts[kind] + 1
    daily = []
    if include_storage:
        totals, _ = _query(
            athena,
            f"""
            SELECT CAST(last_modified_date AS date), count(*), sum(size)
            FROM raw.raw_inventory
            WHERE dt='{delivery}' AND bucket='{bucket}' AND starts_with(key, 'raw/sha256/')
            GROUP BY 1 ORDER BY 1
        """,
            f"permits-{settings.environment}",
        )
        daily = [(day, int(count), int(size)) for day, count, size in totals]
    return Reconciliation(
        tuple(missing),
        tuple(orphans),
        missing_objects=counts["missing"],
        orphan_objects=counts["orphan"],
        report_uri=report_uri,
        storage_daily=tuple(daily),
        inventory_at=datetime.fromisoformat(cutoff).replace(tzinfo=UTC),
    )


def _query(
    athena: Any, query: str, workgroup: str, *, max_rows: int | None = None
) -> tuple[list[list[str]], str]:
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
    report_uri = execution["ResultConfiguration"]["OutputLocation"]
    for page in athena.get_paginator("get_query_results").paginate(
        QueryExecutionId=query_id,
        PaginationConfig={"PageSize": max_rows + 1} if max_rows is not None else {},
    ):
        for row in page["ResultSet"]["Rows"]:
            if first:
                first = False
                continue
            rows.append([cell["VarCharValue"] for cell in row["Data"]])
            if len(rows) == max_rows:
                return rows, report_uri
    return rows, report_uri
