"""Opt-in, rate-limited smoke tests. Configure three public URLs per platform."""

import os
from dataclasses import replace
from datetime import date
from unittest.mock import Mock
from urllib.parse import urlsplit

import psycopg
import pytest

from permits.connectors.registry import build_registry
from permits.core.config import load_settings
from permits.core.models import Outcome
from permits.db.hosts import Hosts
from permits.fetch.fetcher import open_fetcher
from permits.storage.raw import RawStore
from permits.storage.staging import Staging


@pytest.mark.live
@pytest.mark.parametrize("platform", ["bulk_file", "socrata", "arcgis", "ckan"])
@pytest.mark.parametrize("slot", [1, 2, 3])
def test_public_source(platform, slot, make_task):
    variable = f"PERMITS_LIVE_{platform.upper()}_URL_{slot}"
    url = os.environ.get(variable)
    if not url:
        pytest.skip(f"Set {variable} to a public source URL in staging")
    settings = load_settings()
    connector = build_registry()[platform]
    task = make_task(platform, {"url": url}, kind="probe", host=urlsplit(url).hostname)
    # Use the staging host budgets. Hash every response without publishing test provenance.
    raw = Mock(spec=RawStore, wraps=RawStore(Mock(), "smoke"))
    staging = Mock(spec=Staging)
    staging.file_validators.return_value = None
    with (
        psycopg.connect(
            settings.database_url.get_secret_value(),
            autocommit=True,
            connect_timeout=10,
        ) as db,
        Hosts(db).sending() as hosts,
    ):
        config = {"url": url}
        sample_day = settings.backfill_as_of
        if platform != "bulk_file":
            with open_fetcher(task, connector.version, hosts, raw, staging) as fetch:
                probe = connector.probe(url, fetch)
            assert probe.access == "public" and probe.platform == platform, probe.notes
            # CKAN file-only packages can be harvested without a DataStore record sample.
            assert probe.ok or platform == "ckan" and "dataset_id" in probe.config, (
                probe.notes
            )
            config = probe.config
            if probe.earliest_date:
                sample_day = min(date.fromisoformat(probe.earliest_date), sample_day)
        source = replace(
            task.source, config=config, date_from=sample_day, date_to=sample_day
        )
        (spec,) = [
            spec
            for spec in connector.plan(source)
            if spec.kind not in {"undated", "reconcile"}
        ]
        if platform == "arcgis":
            # Exercise a bounded OID slice even on layers without issue dates.
            spec = replace(spec, params={**spec.params, "oid_min": 0, "oid_max": 15})
        for _ in range(8):
            task = replace(
                task,
                source=source,
                kind=spec.kind,
                params=spec.params,
                host=spec.host or task.host,
                expected_count=spec.expected_count,
                scope=spec.scope,
            )
            with open_fetcher(task, connector.version, hosts, raw, staging) as fetch:
                result = connector.run(task, fetch)
            if result.outcome != Outcome.SPLIT:
                assert result.outcome == Outcome.DONE, result.note
                assert result.saved_count == result.expected_count
                assert staging.insert.call_count > 0
                break
            spec = result.next_tasks[0]
        else:
            pytest.fail("Smoke slice did not reach a completed download")
