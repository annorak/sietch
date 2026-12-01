from contextlib import contextmanager, nullcontext
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from json import loads
from uuid import uuid4

import psycopg
import pytest
from pyiceberg.catalog.sql import SqlCatalog
from test_migrations import migrate

from permits.core.models import FetchRecord
from permits.db.repositories import Repositories
from permits.iceberg.catalog import FETCHES_PARTITION_SPEC, ICEBERG_SCHEMA, Catalog
from permits.iceberg.committer import commit_once
from permits.storage.staging import Staging

pytest_plugins = ("test_migrations",)


@pytest.fixture
def registry(database_url):
    migrate(database_url, "upgrade", "head")
    with psycopg.connect(database_url, autocommit=True) as connection:
        connection.execute(
            "INSERT INTO issuers "
            "(issuer_id, level, kind, name, state_code, seed_source) VALUES "
            "('city', 'local', 'municipality', 'Test City', 'OK', 'fixture'), "
            "('agency', 'federal', 'federal_agency', 'Test Agency', NULL, 'fixture')"
        )
    return database_url


@pytest.fixture
def iceberg(tmp_path):
    catalog = SqlCatalog(
        "committer-test",
        uri=f"sqlite:///{tmp_path / 'catalog.db'}",
        warehouse=(tmp_path / "warehouse").as_uri(),
    )
    catalog.create_namespace("raw")
    catalog.create_table(
        "raw.fetches",
        schema=ICEBERG_SCHEMA,
        partition_spec=FETCHES_PARTITION_SPEC,
    )
    return catalog


def manifest(iceberg):
    return Catalog(iceberg.load_table("raw.fetches"))


def record(issuer_id="city"):
    digest = "a" * 64
    return FetchRecord(
        fetch_id=uuid4(),
        origin="crawler",
        task_id=None,
        task_kind="pages",
        task_params={"year": 2020, "nested": {"verified": True}},
        source_id="portal",
        issuer_id=issuer_id,
        request_id=None,
        url="https://example.test/permits?page=2",
        final_url="https://example.test/export",
        method="GET",
        request_params={"page": 2},
        status_code=200,
        response_headers={"content-type": "text/csv", "x-note": "fixture"},
        content_type="text/csv",
        bytes=42,
        sha256=digest,
        s3_key=f"raw/sha256/aa/{digest}",
        fetched_at=datetime(2020, 3, 1, 1, 2, 3, 123456, timezone(timedelta(hours=2))),
        connector="bulk_file",
        connector_version="test-v1",
        operator=None,
        note="test provenance",
        batch_id=None,
    )


def stage(url, records):
    with psycopg.connect(url) as connection:
        staging = Staging(connection)
        for row in records:
            staging.insert(row)


def staged(url):
    with psycopg.connect(url) as connection:
        return connection.execute(
            "SELECT fetch_id, batch_id FROM fetch_staging ORDER BY fetch_id"
        ).fetchall()


def assert_manifest(iceberg, records):
    table = iceberg.load_table("raw.fetches")
    rows = table.scan().to_arrow().to_pylist()
    assert len(rows) == len(records)
    by_id = {row["fetch_id"]: row for row in rows}
    assert set(by_id) == {str(row.fetch_id) for row in records}
    for expected in records:
        actual = by_id[str(expected.fetch_id)]
        for name, value in vars(expected).items():
            if name == "batch_id":
                assert actual[name] is not None
            elif name == "fetch_id":
                assert actual[name] == str(value)
            elif name in {"task_params", "request_params", "response_headers"}:
                assert loads(actual[name]) == value
            else:
                assert actual[name] == value
        assert actual["committed_at"].utcoffset() == timedelta(0)
        assert (
            actual["level"]
            == {"city": "local", "agency": "federal", None: None}[expected.issuer_id]
        )
        assert (
            actual["state_code"]
            == {"city": "OK", "agency": "US", None: None}[expected.issuer_id]
        )


@pytest.mark.parametrize("autocommit", [False, True])
@pytest.mark.parametrize("crash_after", ["claim_batch", "append_batch", "delete_batch"])
def test_crash_after_durable_step_recovers_once(
    registry, iceberg, monkeypatch, autocommit, crash_after
):
    records = [record(), record("agency"), record(None)]
    stage(registry, records)
    with psycopg.connect(registry, autocommit=autocommit) as connection:
        staging = Staging(connection)
        catalog = manifest(iceberg)
        owner = catalog if crash_after == "append_batch" else staging
        original = getattr(owner, crash_after)

        def crash(*args, **kwargs):
            original(*args, **kwargs)
            raise RuntimeError("injected crash after completed step")

        monkeypatch.setattr(owner, crash_after, crash)
        with pytest.raises(RuntimeError, match="injected crash"):
            commit_once(staging, lambda: nullcontext(catalog), Repositories(connection))

    durable_rows = staged(registry)
    if crash_after == "delete_batch":
        assert durable_rows == []
    else:
        assert len(durable_rows) == 3
        assert len({batch_id for _, batch_id in durable_rows}) == 1
        assert durable_rows[0][1] is not None
    before = iceberg.load_table("raw.fetches").scan().to_arrow().num_rows
    assert before == (0 if crash_after == "claim_batch" else 3)

    with psycopg.connect(registry, autocommit=autocommit) as connection:
        staging = Staging(connection)
        catalog = manifest(iceberg)
        expected = 0 if crash_after == "delete_batch" else 3
        assert (
            commit_once(staging, lambda: nullcontext(catalog), Repositories(connection))
            == expected
        )
        assert (
            commit_once(staging, lambda: nullcontext(catalog), Repositories(connection))
            == 0
        )
    assert staged(registry) == []
    assert_manifest(iceberg, records)
    assert len(iceberg.load_table("raw.fetches").snapshots()) == 1


def test_recovers_published_rows_and_claims_new_rows(registry, iceberg):
    old = [record(), record("agency")]
    stage(registry, old)
    with psycopg.connect(registry) as connection:
        staging = Staging(connection)
        batch_id = staging.claim_batch(50_000)
        assert batch_id is not None
        manifest(iceberg).append_batch(
            batch_id,
            staging.read_batch(batch_id),
            Repositories(connection).issuers_by_id({"city", "agency"}),
        )
    new = record(None)
    stage(registry, [new])
    with psycopg.connect(registry) as connection:
        assert (
            commit_once(
                Staging(connection),
                lambda: nullcontext(manifest(iceberg)),
                Repositories(connection),
            )
            == 3
        )
    assert staged(registry) == []
    assert_manifest(iceberg, [*old, new])


def test_unknown_issuer_fails_without_losing_batch(registry, iceberg):
    missing = record("missing")
    stage(registry, [missing])
    with (
        psycopg.connect(registry) as connection,
        pytest.raises(ValueError, match="missing"),
    ):
        commit_once(
            Staging(connection),
            lambda: nullcontext(manifest(iceberg)),
            Repositories(connection),
        )
    rows = staged(registry)
    assert len(rows) == 1 and rows[0][1] is not None
    assert iceberg.load_table("raw.fetches").scan().to_arrow().num_rows == 0
    with psycopg.connect(registry, autocommit=True) as connection:
        connection.execute(
            "INSERT INTO issuers (issuer_id, level, kind, name, seed_source) "
            "VALUES ('missing', 'local', 'municipality', 'Missing City', 'fixture')"
        )
        assert (
            commit_once(
                Staging(connection),
                lambda: nullcontext(manifest(iceberg)),
                Repositories(connection),
            )
            == 1
        )
    assert staged(registry) == []
    assert iceberg.load_table("raw.fetches").scan().to_arrow().num_rows == 1


def test_worker_cannot_add_to_a_claimed_batch(registry):
    row = record()
    stage(registry, [row])
    with psycopg.connect(registry, autocommit=True) as connection:
        staging = Staging(connection)
        batch_id = staging.claim_batch(1)
        assert batch_id is not None
        with pytest.raises(ValueError, match="Only the committer"):
            staging.insert(replace(record(), batch_id=batch_id))
    assert staged(registry) == [(row.fetch_id, batch_id)]


@pytest.mark.parametrize("autocommit", [False, True])
def test_claim_is_oldest_first_bounded_and_durable(registry, autocommit):
    oldest = record()
    middle = replace(record(), fetched_at=oldest.fetched_at + timedelta(days=1))
    newest = replace(record(), fetched_at=oldest.fetched_at + timedelta(days=2))
    stage(registry, [newest, middle, oldest])
    with psycopg.connect(registry, autocommit=autocommit) as connection:
        staging = Staging(connection)
        batch_id = staging.claim_batch(2)
        assert batch_id is not None
        assert [row.fetch_id for row in staging.read_batch(batch_id)] == [
            oldest.fetch_id,
            middle.fetch_id,
        ]
        assert staging.pending_batches() == [batch_id]
        assert dict(staged(registry))[oldest.fetch_id] == batch_id
        staging.delete_batch(batch_id)
        assert staged(registry) == [(newest.fetch_id, None)]
        assert staging.claim_batch(1) is not None
        assert staging.claim_batch(1) is None
        with pytest.raises(ValueError, match="positive"):
            staging.claim_batch(0)


@pytest.mark.parametrize("operation", ["claim", "delete", "lock"])
def test_staging_rejects_enclosing_transactions(registry, operation):
    with psycopg.connect(registry) as connection:
        staging = Staging(connection)
        connection.execute("SELECT 1")
        with pytest.raises(RuntimeError, match="idle, dedicated"):
            if operation == "claim":
                staging.claim_batch(1)
            elif operation == "delete":
                staging.delete_batch(uuid4())
            else:
                with staging.commit_lock():
                    pytest.fail("must reject active transaction")
        assert connection.execute("SELECT 1").fetchone() == (1,)


def test_lock_is_exclusive_and_released_on_failure_or_disconnect(registry):
    with psycopg.connect(registry) as connection, psycopg.connect(registry) as peer:
        staging = Staging(connection)
        with pytest.raises(RuntimeError, match="crash"), staging.commit_lock():
            held = connection.execute(
                "SELECT objid, classid FROM pg_locks "
                "WHERE pid = pg_backend_pid() AND locktype = 'advisory'"
            ).fetchone()
            connection.commit()
            lock_id = (held[1] << 32) + held[0]
            assert peer.execute(
                "SELECT pg_try_advisory_lock(%s)", (lock_id,)
            ).fetchone() == (False,)
            peer.commit()
            raise RuntimeError("crash")
        for disconnect in (False, True):
            with staging.commit_lock():
                if disconnect:
                    connection.close()
            assert peer.execute(
                "SELECT pg_try_advisory_lock(%s)", (lock_id,)
            ).fetchone() == (True,)
            peer.execute("SELECT pg_advisory_unlock(%s)", (lock_id,))
            peer.commit()


def test_refreshes_stale_catalog_after_acquiring_lock(registry, iceberg, monkeypatch):
    stale_catalog = manifest(iceberg)
    old = record()
    stage(registry, [old])
    with psycopg.connect(registry) as connection:
        assert (
            commit_once(
                Staging(connection),
                lambda: nullcontext(manifest(iceberg)),
                Repositories(connection),
            )
            == 1
        )
    new = record()
    stage(registry, [new])
    with psycopg.connect(registry) as connection:
        staging = Staging(connection)
        original_lock = staging.commit_lock
        original_refresh = stale_catalog.refresh
        has_lock = False
        refreshed = False

        @contextmanager
        def checked_lock():
            nonlocal has_lock
            with original_lock():
                has_lock = True
                try:
                    yield
                finally:
                    has_lock = False

        def checked_refresh():
            nonlocal refreshed
            assert has_lock
            original_refresh()
            refreshed = True

        @contextmanager
        def open_manifest():
            assert has_lock
            try:
                yield stale_catalog
            finally:
                assert has_lock

        monkeypatch.setattr(staging, "commit_lock", checked_lock)
        monkeypatch.setattr(stale_catalog, "refresh", checked_refresh)
        assert commit_once(staging, open_manifest, Repositories(connection)) == 1
        assert refreshed
    assert_manifest(iceberg, [old, new])
