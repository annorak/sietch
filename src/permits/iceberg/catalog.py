"""Access to raw.fetches and its snapshot summaries."""

import json
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Self
from uuid import UUID

import pyarrow as pa  # type: ignore[import-untyped]
from pyiceberg.catalog import Catalog as IcebergCatalog
from pyiceberg.catalog import load_catalog
from pyiceberg.exceptions import NoSuchTableError
from pyiceberg.partitioning import PartitionField, PartitionSpec
from pyiceberg.schema import Schema
from pyiceberg.table import Table
from pyiceberg.transforms import IdentityTransform, MonthTransform
from pyiceberg.types import (
    IntegerType,
    LongType,
    NestedField,
    StringType,
    TimestamptzType,
)

from permits.core.config import Settings
from permits.core.models import FetchRecord, Issuer

LOCAL_ACCESS_KEY_ID = "permits-local"
LOCAL_SECRET_ACCESS_KEY = "permits-local-secret"
LOCAL_REGION = "us-east-1"

ICEBERG_SCHEMA = Schema(
    NestedField(1, "fetch_id", StringType(), required=True),
    NestedField(2, "batch_id", StringType(), required=True),
    NestedField(3, "origin", StringType(), required=True),
    NestedField(4, "task_id", LongType()),
    NestedField(5, "task_kind", StringType()),
    NestedField(6, "task_params", StringType()),
    NestedField(7, "source_id", StringType()),
    NestedField(8, "issuer_id", StringType()),
    NestedField(9, "request_id", LongType()),
    NestedField(10, "level", StringType()),
    NestedField(11, "state_code", StringType()),
    NestedField(12, "url", StringType()),
    NestedField(13, "final_url", StringType()),
    NestedField(14, "method", StringType()),
    NestedField(15, "request_params", StringType()),
    NestedField(16, "status_code", IntegerType()),
    NestedField(17, "response_headers", StringType()),
    NestedField(18, "content_type", StringType()),
    NestedField(19, "bytes", LongType(), required=True),
    NestedField(20, "sha256", StringType(), required=True),
    NestedField(21, "s3_key", StringType(), required=True),
    NestedField(22, "fetched_at", TimestamptzType(), required=True),
    NestedField(23, "committed_at", TimestamptzType(), required=True),
    NestedField(24, "connector", StringType()),
    NestedField(25, "connector_version", StringType()),
    NestedField(26, "operator", StringType()),
    NestedField(27, "note", StringType()),
)
FETCHES_SCHEMA = ICEBERG_SCHEMA.as_arrow()
FETCHES_PARTITION_SPEC = PartitionSpec(
    PartitionField(
        source_id=ICEBERG_SCHEMA.find_field("state_code").field_id,
        field_id=1000,
        transform=IdentityTransform(),
        name="state_code",
    ),
    PartitionField(
        source_id=ICEBERG_SCHEMA.find_field("fetched_at").field_id,
        field_id=1001,
        transform=MonthTransform(),
        name="fetched_at_month",
    ),
)


def iceberg_catalog_properties(settings: Settings) -> dict[str, str]:
    """Use the same catalog and storage credentials for doctor and the committer."""
    properties = {
        "warehouse": f"s3://{settings.s3_bucket}/warehouse",
        "type": settings.iceberg_catalog,
    }
    if settings.s3_endpoint is not None:
        properties["s3.endpoint"] = str(settings.s3_endpoint)
    if settings.environment == "local":
        properties.update(
            {
                "uri": "postgresql+psycopg://"
                + settings.database_url.get_secret_value().split("://", 1)[1],
                "s3.access-key-id": LOCAL_ACCESS_KEY_ID,
                "s3.secret-access-key": LOCAL_SECRET_ACCESS_KEY,
                "s3.region": LOCAL_REGION,
                "s3.force-virtual-addressing": "false",
            }
        )
    return properties


def load_iceberg_catalog(
    settings: Settings, *, initialize: bool = True
) -> IcebergCatalog:
    properties = iceberg_catalog_properties(settings)
    if not initialize:
        properties["init_catalog_tables"] = "false"
    return load_catalog("permits", **properties)


class Catalog:
    """Manifest operations pinned to the checked main-branch head until append."""

    def __init__(self, table: Table) -> None:
        self.table = table

    @classmethod
    @contextmanager
    def from_settings(cls, settings: Settings) -> Iterator[Self]:
        with load_iceberg_catalog(settings) as catalog:
            try:
                table = catalog.load_table(("raw", "fetches"))
            except NoSuchTableError:
                if settings.environment == "local":
                    catalog.create_namespace_if_not_exists("raw")
                table = catalog.create_table_if_not_exists(
                    ("raw", "fetches"),
                    schema=ICEBERG_SCHEMA,
                    partition_spec=FETCHES_PARTITION_SPEC,
                    properties={
                        "history.expire.max-snapshot-age-ms": str(
                            7 * 24 * 60 * 60 * 1000
                        )
                    },
                    location=f"s3://{settings.s3_bucket}/warehouse/raw/fetches",
                )
            yield cls(table)

    def refresh(self) -> None:
        """Refresh before reading staging or claiming a new batch, never after claim."""
        self.table.refresh()

    def contains_batch(self, batch_id: UUID) -> bool:
        """Recover using main's ancestry, then current rows if markers expired."""
        self.refresh()
        snapshots = {s.snapshot_id: s for s in self.table.snapshots()}
        snapshot = self.table.current_snapshot()
        while snapshot is not None:
            if snapshot.summary is not None and snapshot.summary.get("batch_id") == str(
                batch_id
            ):
                return True
            snapshot = (
                snapshots.get(snapshot.parent_snapshot_id)
                if snapshot.parent_snapshot_id is not None
                else None
            )
        return bool(
            self.table.scan(
                row_filter=f"batch_id = '{batch_id}'",
                selected_fields=("batch_id",),
                limit=1,
            )
            .to_arrow()
            .num_rows
        )

    def append_batch(
        self, batch_id: UUID, rows: Sequence[FetchRecord], issuers: Mapping[str, Issuer]
    ) -> None:
        """Append against the checked head; a conflict must restart recovery."""
        if not rows:
            raise ValueError("cannot append an empty manifest batch")
        committed_at = datetime.now(UTC)
        records = []
        fetch_ids: set[UUID] = set()
        for row in rows:
            if row.batch_id != batch_id or row.fetch_id in fetch_ids:
                raise ValueError(
                    "manifest rows must have the claimed batch and unique fetch IDs"
                )
            fetch_ids.add(row.fetch_id)
            issuer = issuers[row.issuer_id] if row.issuer_id is not None else None
            record = vars(row).copy()
            record.update(
                fetch_id=str(row.fetch_id),
                batch_id=str(batch_id),
                level=issuer.level if issuer is not None else None,
                state_code=("US" if issuer.level == "federal" else issuer.state_code)
                if issuer is not None
                else None,
                committed_at=committed_at,
            )
            for field in ("task_params", "request_params", "response_headers"):
                if record[field] is not None:
                    record[field] = json.dumps(record[field], sort_keys=True)
            records.append(record)
        arrow = pa.Table.from_pylist(records, schema=FETCHES_SCHEMA)
        # PyIceberg can rebase appends after a conflict. Recovery requires a strict
        # head CAS instead, so disable retries on this operation's metadata copy.
        table = Table(
            identifier=self.table.name(),
            metadata=self.table.metadata.model_copy(
                update={
                    "properties": {
                        **self.table.metadata.properties,
                        "commit.retry.num-retries": "0",
                    }
                }
            ),
            metadata_location=self.table.metadata_location,
            io=self.table.io,
            catalog=self.table.catalog,
            config=self.table.config,
        )
        table.append(arrow, snapshot_properties={"batch_id": str(batch_id)})
        self.table = table
