"""Exercise a finder allowance across CLI scheduling, worker sends and queue transitions."""

import json
import shutil
import signal
from decimal import Decimal
from importlib import import_module
from pathlib import Path
from unittest.mock import Mock

import pytest
import respx
import yaml
from typer.testing import CliRunner

from permits.cli import app
from permits.core.models import BuiltinFinder
from permits.db.queue import Queue
from permits.discovery.finders.catalogs import (
    ArcGISHub,
    ArcGISOnline,
    DataGov,
    SocrataCatalog,
)

pytest_plugins = ("test_migrations",)
FINDER = SocrataCatalog.platform
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def invoke(db, database_url, tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", database_url)
    monkeypatch.setenv("PERMITS_ENV", "local")
    monkeypatch.setenv("DATA_GOV_API_KEY", "fixture-only")
    monkeypatch.chdir(tmp_path)
    (tmp_path / "config/sources").mkdir(parents=True)
    shutil.copy(
        ROOT / "config/fingerprints.yaml", tmp_path / "config/fingerprints.yaml"
    )
    worker = import_module("permits.cli.worker")
    monkeypatch.setattr(worker, "create_s3_client", lambda settings: Mock())
    monkeypatch.setattr(
        worker,
        "start_http_server",
        lambda port: (Mock(server_port=0), Mock()),
    )
    db.execute(
        "INSERT INTO hosts(host, min_interval_ms) VALUES (%s,0)", (SocrataCatalog.host,)
    )
    db.commit()
    claim = Queue.claim

    def drain_on_idle(self, lane, worker_id):
        task = claim(self, lane, worker_id)
        if task is None:
            signal.raise_signal(signal.SIGTERM)
        return task

    monkeypatch.setattr(Queue, "claim", drain_on_idle)
    runner = CliRunner()

    def invoke(*args):
        result = runner.invoke(app, args, catch_exceptions=False)
        assert result.exit_code == 0, result.output

    return invoke


def set_limits(monkeypatch, requests, dollars):
    policy = {
        "request_limit": requests,
        "dollar_limit": dollars,
        "dollars_per_request": "0.02",
    }
    monkeypatch.setenv("FINDER_BUDGETS", json.dumps({FINDER: policy}))


def story_page(total):
    return {"resultSetSize": total, "results": [{"resource": {"type": "story"}}]}


@pytest.mark.finder_check("worker")
@pytest.mark.parametrize("name", list(BuiltinFinder), ids=str)
def test_worker_applies_configured_cap(name, db, invoke, monkeypatch):
    zero = {"request_limit": 0, "dollar_limit": "0", "dollars_per_request": "0"}
    monkeypatch.setenv("FINDER_BUDGETS", json.dumps({name: zero}))
    if name in {BuiltinFinder.CERTIFICATES, BuiltinFinder.COMMON_CRAWL}:
        Path("config/sources/federal.yaml").write_text(
            yaml.safe_dump(
                {
                    "sources": [
                        {
                            "issuer_id": "city",
                            "platform": "opengov",
                            "url": "https://alpha.portal.test/building",
                            "cells": [
                                {"issuer_id": "city", "permit_type": "test_type"}
                            ],
                            "config": {},
                        }
                    ]
                }
            )
        )
        Path("config/fingerprints.yaml").write_text(
            yaml.safe_dump(
                {"opengov": {"url_pattern": r"^https://[a-z]+\.portal\.test/"}}
            )
        )
        invalid = CliRunner().invoke(app, ["discover", "run", "--finder", name])
        assert invalid.exit_code != 0 and "unknown or retired cells" in invalid.output
        assert db.execute("SELECT count(*) FROM tasks").fetchone() == (0,)
        db.execute(
            "INSERT INTO cells (issuer_id,permit_type) VALUES ('city','test_type')"
        )
        db.commit()
    if name == BuiltinFinder.WEBSITE:
        db.execute(
            "UPDATE issuers SET website='https://city.example/' WHERE issuer_id='city'"
        )
        db.commit()
    if name == BuiltinFinder.SEARCH:
        monkeypatch.setenv("SEARCH__BRAVE_API_KEY", "fixture-brave")
        monkeypatch.setenv("SEARCH__ANTHROPIC_API_KEY", "fixture-anthropic")
        db.execute(
            "INSERT INTO cells (issuer_id,permit_type) VALUES ('city','test_type')"
        )
        db.commit()
    if name == BuiltinFinder.REGISTRY:
        entry = {
            "issuer_id": "city",
            "platform": "socrata",
            "url": "https://registry-fixture.test/permits",
            "cells": [{"issuer_id": "city", "permit_type": "test_type"}],
            "config": {},
        }
        Path("config/sources/federal.yaml").write_text(
            yaml.safe_dump({"sources": [entry]})
        )
        db.execute(
            "INSERT INTO cells (issuer_id,permit_type) VALUES ('city','test_type')"
        )
        db.execute(
            "INSERT INTO hosts(host,manual_hold) VALUES ('registry-fixture.test',true)"
        )
        db.commit()
    invoke("discover", "run", "--finder", name)
    with respx.mock(assert_all_called=False) as http:
        http.route().respond(500)
        invoke("worker", "--lane", "discovery")
        assert not http.calls
    [(status, outcome, error, source_status, requests, dollars)] = db.execute(
        "SELECT t.status, t.outcome, t.last_error, s.status, b.requests_used, b.dollars_used "
        "FROM tasks t JOIN sources s USING (source_id) "
        "JOIN finder_budgets b ON b.finder=s.platform AND b.run_id=t.finder_run_id "
        "WHERE t.source_id=%s",
        (name,),
    ).fetchall()
    assert (source_status, requests, dollars) == ("active", 0, 0)
    if name == BuiltinFinder.REGISTRY:
        assert (status, outcome, error) == ("done", "done", None)
        assert db.execute(
            "SELECT url FROM candidates WHERE finder=%s", (name,)
        ).fetchall() == [(entry["url"],)]
    else:
        assert (status, outcome) == ("blocked", "capped"), error
        assert "request cap" in error


@pytest.mark.parametrize(
    ("cap", "requests", "dollars", "total", "child_kind"),
    [
        ("request", 1, "1.00", 2, "catalog_search"),
        ("dollar", 8, "0.03", 10000, "issuer_search"),
    ],
)
def test_discovery_run_shares_cap_across_tasks(
    db, invoke, monkeypatch, cap, requests, dollars, total, child_kind
):
    set_limits(monkeypatch, requests, dollars)
    invoke("discover", "run", "--finder", FINDER)
    root, run_id = db.execute(
        "SELECT task_id, finder_run_id FROM tasks WHERE source_id=%s", (FINDER,)
    ).fetchone()
    assert run_id is not None
    db.commit()
    # A duplicate plan under looser settings must preserve the first allowance.
    set_limits(monkeypatch, 20, "20.00")
    invoke("discover", "run", "--finder", FINDER)
    assert db.execute(
        "SELECT task_id, finder_run_id FROM tasks WHERE source_id=%s", (FINDER,)
    ).fetchall() == [(root, run_id)]
    assert db.execute(
        "SELECT run_id, request_limit, dollar_limit FROM finder_budgets WHERE finder=%s",
        (FINDER,),
    ).fetchall() == [(run_id, requests, Decimal(dollars))]
    db.commit()

    with respx.mock(assert_all_called=True) as http:
        catalog = http.get(SocrataCatalog.endpoint).respond(json=story_page(total))
        invoke("worker", "--lane", "discovery")
        assert catalog.call_count == 1
        [(kind, inherited_id, status, outcome, last_error)] = db.execute(
            "SELECT kind, finder_run_id, status, outcome, last_error FROM tasks "
            "WHERE parent_task_id=%s",
            (root,),
        ).fetchall()
        assert (kind, inherited_id, status, outcome) == (
            child_kind,
            run_id,
            "blocked",
            "capped",
        )
        assert f"{cap} cap" in last_error and str(run_id) in last_error
        assert db.execute(
            "SELECT status FROM sources WHERE source_id=%s", (FINDER,)
        ).fetchone() == ("active",)
        assert db.execute(
            "SELECT requests_used, dollars_used FROM finder_budgets WHERE run_id=%s AND finder=%s",
            (run_id, FINDER),
        ).fetchone() == (1, Decimal("0.02"))
        assert db.execute(
            "SELECT task_id FROM fetch_staging WHERE source_id=%s", (FINDER,)
        ).fetchall() == [(root,)]
        db.commit()

        db.execute(
            "INSERT INTO cells(issuer_id,permit_type) VALUES ('city','test_type')"
        )
        db.commit()
        invoke("discover", "issuer", "city")
        [(fresh_run,)] = db.execute(
            "SELECT finder_run_id FROM tasks WHERE source_id='finder-registry' AND params ? 'ladder'",
        ).fetchall()
        assert fresh_run is not None and fresh_run != run_id
        db.commit()
        catalog.respond(json={"resultSetSize": 0, "results": []})
        http.get(ArcGISOnline.endpoint).respond(
            json={"total": 0, "nextStart": -1, "results": []}
        )
        http.get(ArcGISHub.endpoint).respond(
            json={"type": "FeatureCollection", "numberReturned": 0, "features": []},
            headers={"content-type": "application/geo+json"},
        )
        http.get(DataGov.endpoint).respond(json={"results": []})
        monkeypatch.setattr("permits.worker.runtime._REDISCOVERY_POLL_SECONDS", 0)
        invoke("worker", "--lane", "discovery")
        assert catalog.call_count == 2
        assert db.execute(
            "SELECT status, outcome FROM tasks WHERE finder_run_id=%s AND source_id=%s",
            (fresh_run, FINDER),
        ).fetchone() == ("done", "done")
        assert db.execute(
            "SELECT requests_used FROM finder_budgets WHERE run_id=%s AND finder=%s",
            (fresh_run, FINDER),
        ).fetchone() == (1,)


def test_worker_applies_budget_to_preexisting_task(db, invoke, monkeypatch):
    set_limits(monkeypatch, 1, "1.00")
    db.execute(
        "INSERT INTO sources (source_id,platform,config) VALUES (%s,%s,'{}')",
        (FINDER, FINDER),
    )
    (root,) = db.execute(
        "INSERT INTO tasks (source_id,kind,params,params_hash,host,lane,scope) "
        "VALUES (%s,'catalog_search','{}','legacy',%s,'discovery','item') RETURNING task_id",
        (FINDER, SocrataCatalog.host),
    ).fetchone()
    db.commit()
    with respx.mock(assert_all_called=True) as http:
        catalog = http.get(SocrataCatalog.endpoint).respond(json=story_page(2))
        invoke("worker", "--lane", "discovery")
        assert catalog.call_count == 1
    (run_id, outcome) = db.execute(
        "SELECT finder_run_id, outcome FROM tasks WHERE task_id=%s", (root,)
    ).fetchone()
    assert run_id is not None and outcome == "done"
    [(child_run, child_outcome, error)] = db.execute(
        "SELECT finder_run_id, outcome, last_error FROM tasks WHERE parent_task_id=%s",
        (root,),
    ).fetchall()
    assert (child_run, child_outcome) == (run_id, "capped")
    assert "request cap" in error
    assert db.execute(
        "SELECT run_id, requests_used FROM finder_budgets WHERE finder=%s", (FINDER,)
    ).fetchall() == [(run_id, 1)]
