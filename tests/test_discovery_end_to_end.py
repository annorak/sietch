"""Drive the CLI, real queue, Fetcher and worker with offline HTTP fixtures."""

import shutil
import signal
from contextlib import closing
from pathlib import Path

import respx
import yaml
from typer.testing import CliRunner

from permits.cli import app
from permits.core.config import load_settings
from permits.db.queue import Queue
from permits.storage.client import create_s3_client

pytest_plugins = ("test_migrations",)
ROOT = Path(__file__).resolve().parents[1]
PORTAL = "https://data.example.gov"


def test_finders_and_verifier_through_cli(db, database_url, monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_URL", database_url)
    monkeypatch.setenv("PERMITS_ENV", "local")
    monkeypatch.setenv("BACKFILL_AS_OF", "2021-08-15")
    monkeypatch.setenv("S3_BUCKET", "permits-local-discovery-fixtures")
    monkeypatch.setenv("METRICS_PORT", "0")
    with closing(create_s3_client(load_settings())) as storage:
        try:
            storage.create_bucket(Bucket=load_settings().s3_bucket)
        except storage.exceptions.BucketAlreadyOwnedByYou:
            pass

    db.execute(
        "UPDATE issuers SET name='City of Example', website='https://example.gov' WHERE issuer_id='city'"
    )
    db.execute(
        "INSERT INTO issuers (issuer_id, level, kind, name, seed_source) VALUES ('town','local','municipality','Town of North Example','fixture')"
    )
    db.execute(
        "INSERT INTO permit_types (code, family, name, description) SELECT code,'trade',code,code FROM unnest(ARRAY['building','plumbing','electrical','demolition']) code"
    )
    db.execute(
        "INSERT INTO cells (issuer_id,permit_type) SELECT 'city', code FROM permit_types WHERE family='trade'"
    )
    db.execute("INSERT INTO cells (issuer_id,permit_type) VALUES ('town','building')")
    db.execute(
        "INSERT INTO hosts (host,min_interval_ms) VALUES ('data.example.gov',0),('api.us.socrata.com',0)"
    )
    db.commit()

    monkeypatch.chdir(tmp_path)
    states = tmp_path / "config/sources/states"
    states.mkdir(parents=True)
    shutil.copy(
        ROOT / "config/fingerprints.yaml", tmp_path / "config/fingerprints.yaml"
    )
    entries = []
    for dataset, permit_type in [
        ("abcd-1234", "building"),
        ("lock-0001", "plumbing"),
        ("gone-0001", "electrical"),
        ("diff-0001", "demolition"),
    ]:
        cells = [{"issuer_id": "city", "permit_type": permit_type}]
        if permit_type == "building":
            cells.append({"issuer_id": "town", "permit_type": permit_type})
        entries.append(
            {
                "issuer_id": "city",
                "url": f"{PORTAL}/api/views/{dataset}",
                "platform": "socrata",
                "config": {"dataset_id": dataset},
                "cells": cells,
            }
        )
    (states / "CA.yaml").write_text(yaml.safe_dump({"sources": entries}))
    runner = CliRunner()

    def invoke(*args):
        result = runner.invoke(app, args, catch_exceptions=False)
        assert result.exit_code == 0, result.output

    # Replaying a global plan before the workers start creates no extra root work.
    for _ in range(2):
        invoke("discover", "run", "--finder", "finder-registry")
        invoke("discover", "run", "--finder", "finder-socrata-catalog")
    sources = db.execute(
        "SELECT count(*) FROM sources WHERE issuer_id IS NULL AND host IS NULL"
    ).fetchone()
    assert sources == (9,)
    assert db.execute("SELECT count(*) FROM tasks").fetchone() == (5,)
    db.commit()

    claim = Queue.claim

    def drain_when_idle(self, lane, worker_id):
        task = claim(self, lane, worker_id)
        if task is None:
            signal.raise_signal(signal.SIGTERM)
        return task

    monkeypatch.setattr(Queue, "claim", drain_when_idle)
    with respx.mock(assert_all_called=True) as http:
        http.get("https://api.us.socrata.com/api/catalog/v1").respond(
            200,
            json={
                "resultSetSize": 2,
                "results": [
                    {
                        "metadata": {"domain": "data.example.gov"},
                        "resource": {
                            "id": identifier,
                            "name": "Building permits",
                            "type": "dataset",
                        },
                    }
                    for identifier in ("abcd-1234", "open-0002")
                ],
            },
        )
        for identifier, publisher in [
            ("abcd-1234", "City of Example"),
            ("open-0002", "City of Example"),
            ("diff-0001", "Example County"),
        ]:
            name = (
                "Demolition permits"
                if identifier == "diff-0001"
                else "Building permits"
            )
            http.get(f"{PORTAL}/api/views/{identifier}.json").respond(
                200,
                json={
                    "id": identifier,
                    "name": name,
                    "attribution": publisher,
                    "columns": [
                        {"fieldName": "permit_number", "name": "Permit number"}
                    ],
                },
            )
            http.get(
                f"{PORTAL}/resource/{identifier}.json", params={"$limit": 1}
            ).respond(200, json=[{"permit_number": "P-1"}])
            http.get(
                f"{PORTAL}/resource/{identifier}.json",
                params={"$select": "count(*) AS total"},
            ).respond(200, json=[{"total": "37"}])
        http.get(f"{PORTAL}/api/views/lock-0001.json").respond(
            403, html='<html><form><input type="password"></form></html>'
        )
        http.get(f"{PORTAL}/api/views/gone-0001.json").respond(404)
        invoke("worker", "--lane", "discovery")

    assert dict(
        db.execute("SELECT status,count(*) FROM candidates GROUP BY status")
    ) == {
        "verified": 2,
        "rejected": 2,
        "needs_review": 1,
    }
    assert db.execute(
        "SELECT count(*) FROM tasks WHERE source_id='discovery-verify' AND host='data.example.gov'"
    ).fetchone() == (5,)
    assert db.execute(
        "SELECT count(*) FROM tasks WHERE lane='discovery' AND status IN ('ready','running')"
    ).fetchone() == (0,)
    assert db.execute(
        "SELECT c.finder, t.kind, t.status FROM candidates c JOIN tasks t "
        "ON t.source_id = 'discovery-' || c.candidate_id ORDER BY c.finder"
    ).fetchall() == [
        ("finder-registry", "snapshot", "ready"),
        ("finder-socrata-catalog", "snapshot", "ready"),
    ]
    assert db.execute(
        "SELECT DISTINCT date_to::text,reported_total FROM sources WHERE source_id LIKE 'discovery-%' AND issuer_id IS NOT NULL"
    ).fetchall() == [("2021-08-15", 37)]
    assert db.execute(
        "SELECT issuer_id,permit_type,count(*) FROM source_cells GROUP BY 1,2 ORDER BY 1,2"
    ).fetchall() == [
        ("city", "building", 2),
        ("town", "building", 1),
    ]
    assert dict(
        db.execute("SELECT permit_type,status FROM cells WHERE issuer_id='city'")
    ) == {
        "building": "searching",
        "demolition": "searching",
        "electrical": "searching",
        "plumbing": "blocked",
    }
    assert db.execute("SELECT status FROM cells WHERE issuer_id='town'").fetchone() == (
        "searching",
    )
    assert db.execute("SELECT permit_types FROM records_requests").fetchall() == [
        (["plumbing"],)
    ]
    assert db.execute(
        "SELECT count(DISTINCT source_id) FROM fetch_staging"
    ).fetchone() == (2,)
    db.commit()
    invoke("discover", "issuer", "city")
    assert set(
        db.execute(
            "SELECT source_id,host FROM tasks WHERE kind='issuer_search' AND params->>'issuer_id'='city'"
        )
    ) == {
        ("finder-registry", "localhost"),
        ("finder-data-gov", "api.gsa.gov"),
        ("finder-socrata-catalog", "api.us.socrata.com"),
        ("finder-arcgis-online", "www.arcgis.com"),
        ("finder-arcgis-hub", "hub.arcgis.com"),
        ("finder-certificate-transparency", "crt.sh"),
        ("finder-common-crawl", "index.commoncrawl.org"),
        ("finder-website-crawl", "example.gov"),
    }
