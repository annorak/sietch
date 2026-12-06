"""Reconciliation detects missing objects without changing raw or the manifest."""

import sqlite3
from re import search
from types import SimpleNamespace
from unittest.mock import Mock

import pyarrow as pa
import pytest

from permits.core.config import Settings
from permits.iceberg.reconcile import (
    reconcile,
    reconcile_inventory,
    reconcile_local,
)
from permits.storage.raw import DOCTOR_PROBE_KEY as DOCTOR_KEY


def key(digest):
    return f"raw/sha256/{digest[:2]}/{digest}"


def s3_pages(*keys):
    client = Mock()
    client.get_paginator.return_value.paginate.return_value = [
        {"Contents": [{"Key": value} for value in keys[:2]]},
        {"Contents": [{"Key": value} for value in keys[2:]]},
        {},
    ]
    return client


def test_local_distinct_hashes_canonical_keys_and_exact_doctor_exclusion():
    present, missing, orphan = "a" * 64, "b" * 64, "c" * 64
    table = Mock()
    table.scan.return_value.to_arrow_batch_reader.return_value = (
        pa.RecordBatchReader.from_batches(
            pa.schema([("sha256", pa.string())]),
            [pa.record_batch({"sha256": [present, missing, present]})],
        )
    )
    client = s3_pages(key(present), DOCTOR_KEY, key(orphan), DOCTOR_KEY + "-unexpected")

    result = reconcile_local(table, client, "raw-bucket")

    assert result.missing_keys == (key(missing),)
    assert result.orphan_keys == (DOCTOR_KEY + "-unexpected", key(orphan))
    assert result.missing_objects == 1
    assert result.orphan_objects == 2
    assert result.report_uri is None
    client.get_paginator.assert_called_once_with("list_objects_v2")
    client.get_paginator.return_value.paginate.assert_called_once_with(
        Bucket="raw-bucket", Prefix="raw/"
    )
    table.scan.assert_called_once_with(selected_fields=("sha256",))
    assert not table.append.called


class Athena:
    """Run comparison SQL on planted rows, returning Athena-shaped result pages."""

    def __init__(self):
        self.database = sqlite3.connect(":memory:")
        self.database.execute("ATTACH DATABASE ':memory:' AS raw")
        self.database.executescript("""
            CREATE TABLE raw.raw_inventory (key TEXT, bucket TEXT, dt TEXT,
                                             size INTEGER, last_modified_date TEXT);
            CREATE TABLE raw.fetches (sha256 TEXT, committed_at TEXT);
        """)
        self.database.create_function("concat", -1, lambda *parts: "".join(parts))
        self.database.create_function("starts_with", 2, str.startswith)
        self.database.create_function(
            "regexp_like", 2, lambda value, pattern: bool(search(pattern, value))
        )
        self.query = None
        self.workgroup = None
        self.rows = []
        self.results = []
        self.pages_read = []

    def start_query_execution(self, QueryString, QueryExecutionContext, WorkGroup):
        assert QueryExecutionContext == {"Database": "raw"}
        self.query = QueryString
        self.workgroup = WorkGroup
        self.rows = self.database.execute(
            QueryString.replace("TIMESTAMP '", "'").replace(
                "CAST(last_modified_date AS date)", "date(last_modified_date)"
            )
        ).fetchall()
        self.results.append(self.rows)
        self.pages_read.append(0)
        return {"QueryExecutionId": "query-1"}

    def get_query_execution(self, QueryExecutionId):
        return {
            "QueryExecution": {
                "Status": {"State": "SUCCEEDED"},
                "ResultConfiguration": {"OutputLocation": "s3://results/query-1.csv"},
            }
        }

    def get_paginator(self, name):
        def row(cells):
            return {"Data": [{"VarCharValue": str(cell)} for cell in cells]}

        def paginate(**kwargs):
            size = min(25, kwargs.get("PaginationConfig", {}).get("PageSize", 1000))
            self.pages_read[-1] += 1
            yield {"ResultSet": {"Rows": [row(("kind", "key"))]}}
            for offset in range(0, len(self.rows), size):
                self.pages_read[-1] += 1
                yield {
                    "ResultSet": {
                        "Rows": [
                            row(value) for value in self.rows[offset : offset + size]
                        ]
                    }
                }

        return SimpleNamespace(paginate=paginate)


@pytest.fixture
def production():
    return Settings.model_construct(
        environment="prod", s3_bucket="raw-bucket", s3_inventory_bucket="reports"
    )


def test_production_single_completed_delivery_consistent_missing_scope(production):
    athena = Athena()
    present, missing, new, late, orphan = (letter * 64 for letter in "abcde")
    athena.database.executemany(
        "INSERT INTO raw.fetches VALUES (?, ?)",
        [
            (present, "2026-11-01"),
            (present, "2026-11-02"),
            (missing, "2026-11-01"),
            (new, "2026-11-30 12:00:00"),
            (late, "2026-11-30 12:00:00"),
        ],
    )
    athena.database.executemany(
        "INSERT INTO raw.raw_inventory(key,bucket,dt) VALUES (?, ?, ?)",
        [
            (key(present), "raw-bucket", "2026-11-30-00-00"),
            (key(late), "raw-bucket", "2026-11-30-00-00"),
            (key(orphan), "raw-bucket", "2026-11-30-00-00"),
            (DOCTOR_KEY, "raw-bucket", "2026-11-30-00-00"),
            (key(missing), "raw-bucket", "2026-11-29-00-00"),
            (key(missing), "other-bucket", "2026-11-30-00-00"),
        ],
    )
    athena.database.execute(
        "UPDATE raw.raw_inventory SET size=10, last_modified_date='2026-11-20'"
    )
    prefix = "inventory/raw-bucket/raw-daily/hive/"
    client = s3_pages(
        prefix + "dt=2026-11-29-00-00/symlink.txt",
        prefix + "dt=2026-11-30-00-00/symlink.txt",
        prefix + "dt=2026-12-01-00-00/incomplete.parquet",
    )

    result = reconcile_inventory(production, client, athena, include_storage=True)

    assert result.missing_keys == (key(missing),)
    assert result.orphan_keys == (key(orphan),)
    assert result.report_uri == "s3://results/query-1.csv"
    assert result.storage_daily == (("2026-11-20", 3, 30),)
    assert athena.workgroup == "permits-prod"
    client.get_paginator.return_value.paginate.assert_called_once_with(
        Bucket="reports", Prefix=prefix
    )
    athena.database.close()


def test_empty_completed_inventory_still_reports_missing(production):
    athena = Athena()
    digest = "f" * 64
    athena.database.execute(
        "INSERT INTO raw.fetches VALUES (?, ?)", (digest, "2026-11-01")
    )
    client = s3_pages(
        "inventory/raw-bucket/raw-daily/hive/dt=2026-11-30-00-00/symlink.txt"
    )
    result = reconcile_inventory(production, client, athena)
    assert result.missing_keys == (key(digest),)
    athena.database.close()


@pytest.mark.parametrize(
    "missing_count,orphan_count", [(140, 160), (140, 0), (0, 160), (0, 0)]
)
@pytest.mark.parametrize("include_storage", [False, True])
def test_published_inventory_bounds_samples_but_retains_exact_report(
    production, missing_count, orphan_count, include_storage
):
    athena = Athena()
    athena.database.executemany(
        "INSERT INTO raw.fetches VALUES (?, ?)",
        [(f"{n:064x}", "2026-11-01") for n in range(missing_count)],
    )
    athena.database.executemany(
        "INSERT INTO raw.raw_inventory VALUES (?, ?, ?, ?, ?)",
        [
            (
                key(f"{1000 + n:064x}"),
                "raw-bucket",
                "2026-11-30-00-00",
                10,
                "2026-11-20",
            )
            for n in range(orphan_count)
        ],
    )
    client = s3_pages(
        "inventory/raw-bucket/raw-daily/hive/dt=2026-11-30-00-00/symlink.txt"
    )

    result = reconcile_inventory(
        production, client, athena, include_storage=include_storage
    )

    assert result.missing_objects == missing_count
    assert result.orphan_objects == orphan_count
    total = missing_count + orphan_count
    assert len(result.missing_keys) + len(result.orphan_keys) == (
        min(total, 100) if include_storage else total
    )
    assert bool(result.missing_keys) == bool(missing_count)
    assert bool(result.orphan_keys) == bool(orphan_count)
    assert len(athena.results[0]) == total
    assert result.report_uri == "s3://results/query-1.csv"
    assert result.inventory_at.isoformat() == "2026-11-30T00:00:00+00:00"
    if include_storage:
        assert athena.pages_read[0] <= 5
        assert result.storage_daily == (
            (("2026-11-20", orphan_count, orphan_count * 10),) if orphan_count else ()
        )
    else:
        assert result.storage_daily == ()
    athena.database.close()


def test_no_completed_inventory_fails_instead_of_reporting_clean(production):
    athena = Mock()
    with pytest.raises(ValueError, match="No completed"):
        reconcile_inventory(production, s3_pages(), athena)
    athena.start_query_execution.assert_not_called()


def test_production_requires_inventory_bucket_before_starting_athena(production):
    production.s3_inventory_bucket = None
    with pytest.raises(ValueError, match="S3_INVENTORY_BUCKET"):
        reconcile(production, Mock())


@pytest.mark.parametrize("state", ["FAILED", "CANCELLED"])
def test_athena_failure_is_observable(production, state):
    athena = Mock()
    athena.start_query_execution.return_value = {"QueryExecutionId": "query-failed"}
    athena.get_query_execution.return_value = {
        "QueryExecution": {
            "Status": {"State": state, "StateChangeReason": "test failure"}
        }
    }
    client = s3_pages(
        "inventory/raw-bucket/raw-daily/hive/dt=2026-11-30-00-00/symlink.txt"
    )
    with pytest.raises(RuntimeError, match="query-failed"):
        reconcile_inventory(production, client, athena)
    athena.get_paginator.assert_not_called()


def test_athena_timeout_cancels_query(production, monkeypatch):
    monkeypatch.setattr(
        "permits.iceberg.reconcile.monotonic", Mock(side_effect=[0, 301])
    )
    athena = Mock()
    athena.start_query_execution.return_value = {"QueryExecutionId": "query-slow"}
    athena.get_query_execution.return_value = {
        "QueryExecution": {"Status": {"State": "RUNNING"}}
    }
    client = s3_pages(
        "inventory/raw-bucket/raw-daily/hive/dt=2026-11-30-00-00/symlink.txt"
    )
    with pytest.raises(TimeoutError, match="query-slow"):
        reconcile_inventory(production, client, athena)
    athena.stop_query_execution.assert_called_once_with(QueryExecutionId="query-slow")


@pytest.mark.parametrize("is_local", [True, False])
def test_only_exact_multipart_success_probe_names_are_excluded(production, is_local):
    prefix = "raw/_doctor/v1/multipart/"
    success = prefix + "a" * 32
    unexpected = [
        success + "-unconditional",
        prefix + "z" * 32,
        success + "/other",
        prefix + "a" * 31,
    ]
    if is_local:
        table = Mock()
        table.scan.return_value.to_arrow_batch_reader.return_value = (
            pa.RecordBatchReader.from_batches(pa.schema([("sha256", pa.string())]), [])
        )
        result = reconcile_local(table, s3_pages(success, *unexpected), "raw-bucket")
    else:
        athena = Athena()
        athena.database.executemany(
            "INSERT INTO raw.raw_inventory(key,bucket,dt) VALUES (?, ?, ?)",
            [
                (value, "raw-bucket", "2026-11-30-00-00")
                for value in [success, *unexpected]
            ],
        )
        client = s3_pages(
            "inventory/raw-bucket/raw-daily/hive/dt=2026-11-30-00-00/symlink.txt"
        )
        result = reconcile_inventory(production, client, athena)
        athena.database.close()
    assert result.orphan_keys == tuple(sorted(unexpected))
