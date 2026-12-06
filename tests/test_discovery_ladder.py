"""Run the production coordinator, worker and F6 CSV against offline publications."""

import csv
import json
import signal
from datetime import date
from importlib import import_module
from pathlib import Path
from unittest.mock import Mock

import respx
from typer.testing import CliRunner

from permits.cli import app
from permits.db.ladder import STAGES
from permits.db.queue import Queue
from permits.discovery.finders.catalogs import (
    ArcGISHub,
    ArcGISOnline,
    DataGov,
    SocrataCatalog,
)
from permits.discovery.search_providers import BRAVE_ENDPOINT

pytest_plugins = ("test_migrations",)


def test_two_cells_reach_f6_and_one_draft_each(db, database_url, tmp_path, monkeypatch):
    for name, value in {
        "DATABASE_URL": database_url,
        "DATA_GOV_API_KEY": "fixture-only",
        "BACKFILL_AS_OF": "2024-06-30",
        "SEARCH__BRAVE_API_KEY": "fixture-only",
        "SEARCH__ANTHROPIC_API_KEY": "fixture-only",
        "METRICS_PORT": "0",
        "FINDER_BUDGETS": json.dumps(
            {
                "finder-search-llm": {
                    "request_limit": 8,
                    "dollar_limit": "1",
                    "daily_dollar_limit": "1",
                }
            }
        ),
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.chdir(tmp_path)
    Path("config/sources").mkdir(parents=True)
    Path("config/fingerprints.yaml").write_text("{}")
    db.execute("UPDATE issuers SET state_code='CA' WHERE issuer_id='city'")
    db.execute(
        "INSERT INTO permit_types(code,family,name,description) VALUES ('electrical','trade','Electrical','Fixture')"
    )
    db.execute(
        "INSERT INTO cells(issuer_id,permit_type) VALUES ('city','test_type'),('city','electrical')"
    )
    db.commit()
    db.autocommit = True
    runner = CliRunner()

    def invoke(*args):
        result = runner.invoke(app, list(args), catch_exceptions=False)
        assert result.exit_code == 0, result.output
        return result.output

    invoke("discover", "issuer", "city")
    invoke("discover", "issuer", "city")
    assert db.execute("SELECT source_id FROM tasks").fetchall() == [
        ("finder-registry",)
    ]
    # Let the real worker poll after each task and shut down when the queue drains.
    monkeypatch.setattr("permits.worker.runtime._REDISCOVERY_POLL_SECONDS", 0)
    claim = Queue.claim

    def stop_when_idle(self, lane, worker_id):
        task = claim(self, lane, worker_id)
        if task is None:
            signal.raise_signal(signal.SIGTERM)
        return task

    monkeypatch.setattr(Queue, "claim", stop_when_idle)
    worker = import_module("permits.cli.worker")
    monkeypatch.setattr(worker, "create_s3_client", lambda _: Mock())
    with respx.mock(assert_all_called=True) as http:
        http.get(SocrataCatalog.endpoint).respond(
            json={"resultSetSize": 0, "results": []}
        )
        http.get(ArcGISOnline.endpoint).respond(
            json={"total": 0, "nextStart": -1, "results": []}
        )
        http.get(ArcGISHub.endpoint).respond(
            headers={"content-type": "application/geo+json"},
            json={
                "type": "FeatureCollection",
                "numberMatched": 0,
                "numberReturned": 0,
                "features": [],
            },
        )
        http.get(DataGov.endpoint).respond(json={"results": []})
        brave = http.get(BRAVE_ENDPOINT).respond(json={"web": {"results": []}})
        invoke("worker", "--lane", "discovery")
        assert brave.call_count == 2, db.execute(
            "SELECT source_id,status,last_error FROM tasks ORDER BY task_id"
        ).fetchall()
    assert db.execute("SELECT count(*) FROM records_requests").fetchone() == (0,)
    assert db.execute("SELECT DISTINCT status FROM cells").fetchall() == [
        ("searching",)
    ]
    attempts = db.execute(
        "SELECT permit_type,finder FROM discovery_work ORDER BY stage"
    ).fetchall()
    for code in ("electrical", "test_type"):
        assert {finder for permit, finder in attempts if permit == code} == {
            f for stage in STAGES.values() for f in stage
        }
    assert db.execute(
        "SELECT count(*) FROM discovery_claims WHERE outcome='done'"
    ).fetchone() == (10,)
    assert db.execute(
        "SELECT method,count(*) FROM fetch_staging WHERE source_id='finder-search-llm' "
        "AND url LIKE 'https://api.search.brave.com/%%' GROUP BY method"
    ).fetchall() == [("REQUEST", 2)]
    path = tmp_path / "review.csv"
    invoke("review", "export", str(path))
    with path.open(newline="") as stream:
        rows = list(csv.DictReader(stream))
    assert len(rows) == 2 and all(row["kind"] == "exhausted_cell" for row in rows)
    for row in rows:
        row.update(
            action="no_online_source",
            reviewer="Fixture reviewer",
            rationale="Checked town and county permit indexes",
            evidence_urls='["https://county.example/permits"]',
            time_spent_seconds="900",
        )
    with path.open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=rows[0])
        writer.writeheader()
        writer.writerows(rows)
    invoke("review", "import", str(path))
    invoke("review", "import", str(path))
    assert db.execute("SELECT DISTINCT status FROM cells").fetchall() == [
        ("no_online_source",)
    ]
    assert db.execute(
        "SELECT permit_types,date_to,status FROM records_requests ORDER BY permit_types"
    ).fetchall() == [
        ([code], date(2024, 6, 30), "draft") for code in ("electrical", "test_type")
    ]
