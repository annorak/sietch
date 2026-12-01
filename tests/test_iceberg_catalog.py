"""Real local Iceberg commits exercise manifest recovery without network access."""

import json
from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import MagicMock
from uuid import uuid4

import pyarrow as pa
import pytest
from pyiceberg.catalog.sql import SqlCatalog
from pyiceberg.exceptions import CommitFailedException, NoSuchTableError

from permits.core.config import Settings
from permits.core.models import FetchRecord, Issuer
from permits.iceberg.catalog import (
    FETCHES_PARTITION_SPEC,
    FETCHES_SCHEMA,
    ICEBERG_SCHEMA,
    Catalog,
)


@pytest.fixture
def iceberg(tmp_path):
    catalog = SqlCatalog(
        "test",
        uri=f"sqlite:///{tmp_path}/catalog.db",
        warehouse=f"file://{tmp_path}/warehouse",
    )
    catalog.create_namespace("raw")
    table = catalog.create_table(
        "raw.fetches",
        schema=ICEBERG_SCHEMA,
        partition_spec=FETCHES_PARTITION_SPEC,
    )
    return catalog, Catalog(table)


def fetch(batch_id, **overrides):
    row = FetchRecord(
        fetch_id=uuid4(),
        batch_id=batch_id,
        origin="crawler",
        task_id=12,
        task_kind="page",
        task_params={"offset": 20},
        source_id="source-1",
        issuer_id="us-federal",
        request_id=None,
        url="https://example.test/a",
        final_url="https://example.test/b",
        method="GET",
        request_params={"q": "permits"},
        status_code=200,
        response_headers={"content-type": "application/json"},
        content_type="application/json",
        bytes=2,
        sha256="a" * 64,
        s3_key=f"raw/sha256/aa/{'a' * 64}",
        fetched_at=datetime(2025, 2, 3, tzinfo=UTC),
        connector="fixture",
        connector_version="1",
        operator=None,
        note=None,
    )
    return replace(row, **overrides)


def issuer():
    return Issuer(
        issuer_id="us-federal",
        level="federal",
        kind="agency",
        name="Test Agency",
        state_code=None,
        census_gov_id=None,
        fips_place=None,
        fips_county=None,
        population=None,
        website=None,
        parent_issuer_id=None,
        seed_source="test",
        created_at=datetime(2025, 1, 1, tzinfo=UTC),
    )


def test_append_preserves_all_fields_types_and_partitions(iceberg):
    sql, manifest = iceberg
    batch = uuid4()
    row = fetch(batch)
    before = datetime.now(UTC)
    manifest.append_batch(batch, [row], {"us-federal": issuer()})
    table = sql.load_table("raw.fetches")
    actual = table.scan().to_arrow().to_pylist()[0]
    assert set(actual) == set(FETCHES_SCHEMA.names)
    assert actual == {
        "fetch_id": str(row.fetch_id),
        "batch_id": str(batch),
        "origin": "crawler",
        "task_id": 12,
        "task_kind": "page",
        "task_params": json.dumps({"offset": 20}),
        "source_id": "source-1",
        "issuer_id": "us-federal",
        "request_id": None,
        "level": "federal",
        "state_code": "US",
        "url": row.url,
        "final_url": row.final_url,
        "method": "GET",
        "request_params": json.dumps({"q": "permits"}),
        "status_code": 200,
        "response_headers": json.dumps(row.response_headers),
        "content_type": "application/json",
        "bytes": 2,
        "sha256": row.sha256,
        "s3_key": row.s3_key,
        "fetched_at": row.fetched_at,
        "committed_at": actual["committed_at"],
        "connector": "fixture",
        "connector_version": "1",
        "operator": None,
        "note": None,
    }
    assert before <= actual["committed_at"] <= datetime.now(UTC)
    assert FETCHES_SCHEMA.field("fetched_at").type == pa.timestamp("us", tz="UTC")
    assert FETCHES_SCHEMA.field("committed_at").type == pa.timestamp("us", tz="UTC")
    assert FETCHES_SCHEMA.field("status_code").type == pa.int32()
    assert FETCHES_SCHEMA.field("task_id").type == pa.int64()
    assert FETCHES_SCHEMA.field("bytes").type == pa.int64()
    task = next(iter(table.scan().plan_files()))
    assert task.file.partition[0] == "US"
    assert task.file.partition[1] == (2025 - 1970) * 12 + 1
    assert table.current_snapshot().summary["batch_id"] == str(batch)
    assert "commit.retry.num-retries" not in table.metadata.properties


def test_manual_and_discovery_rows_allow_absent_metadata(iceberg):
    sql, manifest = iceberg
    batch = uuid4()
    row = fetch(
        batch,
        issuer_id=None,
        origin="manual",
        task_id=None,
        task_kind=None,
        task_params=None,
        request_params=None,
        response_headers=None,
        status_code=None,
        operator="Fixture Operator",
        note="Manual record",
    )
    manifest.append_batch(batch, [row], {})
    actual = sql.load_table("raw.fetches").scan().to_arrow().to_pylist()[0]
    assert actual["level"] is None
    assert actual["state_code"] is None
    assert actual["task_params"] is None
    assert actual["response_headers"] is None
    assert actual["operator"] == "Fixture Operator"


def test_recovery_refreshes_and_uses_snapshot_markers_without_scan(
    iceberg, monkeypatch
):
    sql, manifest = iceberg
    stale = Catalog(sql.load_table("raw.fetches"))
    batch = uuid4()
    manifest.append_batch(batch, [fetch(batch)], {"us-federal": issuer()})
    monkeypatch.setattr(
        stale.table, "scan", lambda **kw: pytest.fail("marker should avoid scan")
    )
    assert stale.contains_batch(batch)


def test_expired_batch_marker_recovers_from_current_rows(iceberg):
    _, manifest = iceberg
    batch = uuid4()
    manifest.append_batch(batch, [fetch(batch)], {"us-federal": issuer()})
    snapshot_id = manifest.table.current_snapshot().snapshot_id
    other = uuid4()
    manifest.append_batch(other, [fetch(other)], {"us-federal": issuer()})
    manifest.table.maintenance.expire_snapshots().by_id(snapshot_id).commit()
    assert manifest.table.snapshot_by_id(snapshot_id) is None
    assert manifest.contains_batch(batch)
    assert not manifest.contains_batch(uuid4())


def test_snapshot_outside_current_lineage_is_not_a_recovered_batch(iceberg):
    _, manifest = iceberg
    first = uuid4()
    manifest.append_batch(first, [fetch(first)], {"us-federal": issuer()})
    first_id = manifest.table.current_snapshot().snapshot_id
    discarded = uuid4()
    manifest.append_batch(discarded, [fetch(discarded)], {"us-federal": issuer()})
    manifest.table.manage_snapshots().rollback_to_snapshot(first_id).commit()
    assert not manifest.contains_batch(discarded)
    assert manifest.contains_batch(first)


def test_conflicting_append_cannot_rebase_after_recovery_check(iceberg):
    sql, first = iceberg
    second = Catalog(sql.load_table("raw.fetches"))
    batch = uuid4()
    row = fetch(batch)
    assert not first.contains_batch(batch)
    assert not second.contains_batch(batch)
    first.append_batch(batch, [row], {"us-federal": issuer()})
    with pytest.raises(CommitFailedException):
        second.append_batch(batch, [row], {"us-federal": issuer()})
    assert second.contains_batch(batch)
    assert sql.load_table("raw.fetches").scan().to_arrow().num_rows == 1


def test_new_claim_keeps_head_from_before_claim(iceberg):
    sql, first = iceberg
    batch = uuid4()
    row = fetch(batch)
    first.refresh()
    recovering = Catalog(sql.load_table("raw.fetches"))
    recovering.append_batch(batch, [row], {"us-federal": issuer()})
    with pytest.raises(CommitFailedException):
        first.append_batch(batch, [row], {"us-federal": issuer()})
    assert sql.load_table("raw.fetches").scan().to_arrow().num_rows == 1


def test_unknown_outcome_propagates_and_next_process_finds_batch(iceberg, monkeypatch):
    sql, manifest = iceberg
    commit = sql.commit_table

    def lose_response(*args, **kwargs):
        commit(*args, **kwargs)
        raise OSError("commit response lost")

    monkeypatch.setattr(sql, "commit_table", lose_response)
    batch = uuid4()
    with pytest.raises(OSError, match="response lost"):
        manifest.append_batch(batch, [fetch(batch)], {"us-federal": issuer()})
    recovered = Catalog(sql.load_table("raw.fetches"))
    assert recovered.contains_batch(batch)
    assert recovered.table.scan().to_arrow().num_rows == 1


@pytest.mark.parametrize(
    "invalid", ["empty", "duplicate", "wrong_batch", "missing_issuer"]
)
def test_invalid_batch_fails_before_commit(iceberg, invalid):
    _, manifest = iceberg
    batch = uuid4()
    row = fetch(batch)
    rows = {
        "empty": [],
        "duplicate": [row, row],
        "wrong_batch": [fetch(uuid4())],
        "missing_issuer": [row],
    }[invalid]
    issuers = {} if invalid == "missing_issuer" else {"us-federal": issuer()}
    with pytest.raises((ValueError, KeyError)):
        manifest.append_batch(batch, rows, issuers)
    assert manifest.table.current_snapshot() is None


def test_from_settings_uses_raw_namespace_and_manifest_partition_spec(monkeypatch):
    catalog = MagicMock()
    catalog.__enter__.return_value = catalog
    catalog.load_table.side_effect = NoSuchTableError("missing manifest")
    monkeypatch.setattr(
        "permits.iceberg.catalog.load_iceberg_catalog", lambda settings: catalog
    )
    with Catalog.from_settings(Settings(_env_file=None)) as result:
        assert result.table is catalog.create_table_if_not_exists.return_value
    catalog.__exit__.assert_called_once()
    catalog.create_namespace_if_not_exists.assert_called_once_with("raw")
    call = catalog.create_table_if_not_exists.call_args
    assert call.args == (("raw", "fetches"),)
    assert call.kwargs["schema"] == ICEBERG_SCHEMA
    assert call.kwargs["location"] == "s3://permits-local/warehouse/raw/fetches"
    spec = call.kwargs["partition_spec"]
    assert [(field.source_id, str(field.transform)) for field in spec.fields] == [
        (11, "identity"),
        (22, "month"),
    ]
    assert result.table is catalog.create_table_if_not_exists.return_value


def test_state_issuer_keeps_its_state_and_level(iceberg):
    sql, manifest = iceberg
    batch = uuid4()
    state_issuer = replace(issuer(), issuer_id="us-ca", level="state", state_code="CA")
    manifest.append_batch(
        batch, [fetch(batch, issuer_id="us-ca")], {"us-ca": state_issuer}
    )
    actual = sql.load_table("raw.fetches").scan().to_arrow().to_pylist()[0]
    assert (actual["level"], actual["state_code"]) == ("state", "CA")


def test_recovery_read_failure_is_not_an_absent_batch(iceberg, monkeypatch):
    _, manifest = iceberg

    def fail_read(**kwargs):
        raise OSError("manifest scan failed")

    monkeypatch.setattr(manifest.table, "scan", fail_read)
    with pytest.raises(OSError, match="manifest scan failed"):
        manifest.contains_batch(uuid4())


def test_glue_uses_existing_raw_namespace(monkeypatch):
    catalog = MagicMock()
    catalog.__enter__.return_value = catalog
    catalog.load_table.side_effect = NoSuchTableError("missing manifest")
    monkeypatch.setattr(
        "permits.iceberg.catalog.load_iceberg_catalog", lambda settings: catalog
    )
    settings = Settings(
        _env_file=None,
        environment="prod",
        database_url="postgresql://test:test@localhost/test",
        s3_bucket="test-bucket",
        iceberg_catalog="glue",
        crawler_contact_url="https://example.test/contact",
        user_agent="Permits https://example.test/contact",
    )
    with Catalog.from_settings(settings):
        pass
    catalog.__exit__.assert_called_once()
    catalog.create_namespace_if_not_exists.assert_not_called()
    assert catalog.create_table_if_not_exists.call_args.args == (("raw", "fetches"),)
