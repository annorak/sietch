"""Fixture-driven finder ordering, not a production discovery coordinator."""

import json
from functools import partial
from unittest.mock import Mock
from uuid import uuid4

import respx
import yaml
from robots_cache import mock_robots_hosts

from permits.cli.discover import discovery_finders
from permits.cli.planning import get_source
from permits.core.models import Outcome, TaskSpec
from permits.db.finder_spend import reserve_finder_send
from permits.db.queue import Queue
from permits.discovery.finders.archive import ArchiveFinder
from permits.discovery.finders.catalogs import (
    ArcGISHub,
    ArcGISOnline,
    DataGov,
    SocrataCatalog,
)
from permits.discovery.finders.certificates import CertificateFinder
from permits.fetch.fetcher import open_fetcher
from permits.storage.raw import RawStore
from permits.storage.staging import Staging

pytest_plugins = ("test_migrations",)


def test_searching_cells_reach_persisted_candidates_in_fixture_ladder_order(
    db, database_url, monkeypatch, tmp_path
):
    monkeypatch.setenv("DATABASE_URL", database_url)
    monkeypatch.setenv("PERMITS_ENV", "local")
    monkeypatch.setenv("DATA_GOV_API_KEY", "fixture-only")
    monkeypatch.setenv("COMMON_CRAWL_CACHE_DAYS", "0")
    monkeypatch.chdir(tmp_path)
    config = tmp_path / "config"
    (config / "sources").mkdir(parents=True)
    publication = "https://old.portal.invalid/permits"
    archived = publication + "/issued-permits.csv"
    (config / "sources/federal.yaml").write_text(
        yaml.safe_dump(
            {
                "sources": [
                    {
                        "issuer_id": "stale",
                        "platform": "opengov",
                        "url": publication,
                        "config": {},
                        "cells": [{"issuer_id": "stale", "permit_type": "building"}],
                    }
                ]
            }
        )
    )
    (config / "fingerprints.yaml").write_text(
        yaml.safe_dump(
            {"opengov": {"url_pattern": r"^https://[a-z]+\.portal\.invalid/"}}
        )
    )
    db.execute(
        "UPDATE issuers SET name='City of Elm', website='https://elm.invalid/' WHERE issuer_id='city'"
    )
    db.execute(
        "INSERT INTO issuers (issuer_id,level,kind,name,website,seed_source) VALUES "
        "('town','local','municipality','Town of Cedar','https://cedar.invalid/','fixture'),"
        "('stale','local','municipality','City of Old Portal',NULL,'fixture')"
    )
    db.execute(
        "INSERT INTO permit_types (code,family,name,description) VALUES "
        "('building','trade','Building permits','Fixture'),"
        "('electrical','trade','Electrical permits','Fixture')"
    )
    db.execute(
        "INSERT INTO cells (issuer_id,permit_type,status) VALUES "
        "('city','building','searching'),('city','electrical','searching'),"
        "('town','electrical','searching'),"
        "('stale','building','searching')"
    )
    db.commit()
    db.autocommit = True
    finders = discovery_finders(db)
    assert len({id(f.index) for f in finders if f.index.issuers}) == 1
    assert db.execute(
        "SELECT min_interval_ms FROM hosts WHERE host=%s", (CertificateFinder.host,)
    ).fetchone() == (5000,)
    db.execute(
        "UPDATE hosts SET min_interval_ms=10000 WHERE host=%s",
        (CertificateFinder.host,),
    )
    discovery_finders(db)
    assert db.execute(
        "SELECT min_interval_ms FROM hosts WHERE host=%s", (CertificateFinder.host,)
    ).fetchone() == (10000,)
    ordered = [
        "finder-registry",
        "finder-socrata-catalog",
        "finder-arcgis-online",
        "finder-arcgis-hub",
        "finder-data-gov",
        "finder-certificate-transparency",
        "finder-common-crawl",
        "finder-website-crawl",
    ]
    assert [finder.platform for finder in finders] == [*ordered, "finder-search-llm"]
    finders = finders[:-1]  # This fixture drives the publication and website rungs.
    queue = Queue(db, max_claim_seconds=600)
    staging = Staging(db)
    hosts = mock_robots_hosts()
    for origin in ("https://crt.sh", "https://elm.invalid", "https://cedar.invalid"):
        with hosts.robots_cache(origin) as cache:
            cache.store(b"User-agent: *\nAllow: /\n")
    objects = {}
    s3 = Mock()

    def put_object(*, Key, Body, IfNoneMatch, **kwargs):
        assert IfNoneMatch == "*"
        objects[Key] = Body.read()

    s3.put_object.side_effect = put_object
    raw = RawStore(s3, "fixture")
    completed = []
    with respx.mock(assert_all_called=True, assert_all_mocked=True) as http:
        http.get(SocrataCatalog.endpoint).respond(
            json={"resultSetSize": 0, "results": []}
        )
        http.get(ArcGISOnline.endpoint).respond(
            json={"total": 0, "nextStart": -1, "results": []}
        )
        http.get(ArcGISHub.endpoint).respond(
            json={
                "type": "FeatureCollection",
                "numberMatched": 0,
                "numberReturned": 0,
                "features": [],
            },
            headers={"content-type": "application/geo+json"},
        )
        http.get(DataGov.endpoint).respond(json={"results": []})
        certificate = http.get(
            CertificateFinder.endpoint,
            params={
                "q": "old.portal.invalid",
                "match": "=",
                "output": "json",
            },
        ).respond(
            json=[
                {
                    "id": 123,
                    "name_value": "old.portal.invalid",
                    "issuer_name": "Fixture CA",
                }
            ]
        )
        collections = ["CC-MAIN-2026-47", "CC-MAIN-2026-43"]
        http.get(ArchiveFinder.endpoint).respond(
            json=[
                {
                    "id": collection,
                    "cdx-api": f"https://index.commoncrawl.org/{collection}-index",
                }
                for collection in collections
            ]
        )
        for collection in collections:
            endpoint = f"https://index.commoncrawl.org/{collection}-index"
            query = {
                "url": publication,
                "matchType": "prefix",
                "output": "json",
                "pageSize": 1,
            }
            http.get(endpoint, params={**query, "showNumPages": "true"}).respond(
                json={"pages": 1, "blocks": 1, "pageSize": 1}
            )
            http.get(endpoint, params={**query, "page": 0}).respond(
                text=json.dumps(
                    {
                        "url": archived,
                        "timestamp": "20261010000000",
                        "status": "200",
                        "mime": "text/csv",
                    }
                )
                + "\n",
                headers={"content-type": "text/x-ndjson"},
            )
        for host, name, permit_type in [
            ("elm", "City of Elm", "building"),
            ("cedar", "Town of Cedar", "electrical"),
        ]:
            http.get(f"https://{host}.invalid/").respond(
                html=f'<html><title>{name}</title><a href="/permits">{permit_type} permits issued records</a></html>'
            )
            types = [permit_type, "electrical"] if host == "elm" else [permit_type]
            links = "".join(
                f'<a href="https://{host}.portal.invalid/records">Search {code} permits issued records</a>'
                for code in types
            )
            http.get(f"https://{host}.invalid/permits").respond(
                html=f"<html><title>{name}</title>{links}</html>"
            )

        # This loop deliberately supplies stage ordering. Production CLI dispatch
        # still fans out finders; this fixture does not claim to implement F6.
        for index, finder in enumerate(finders):
            source = get_source(db, finder.platform)
            if index in range(1, 5):
                specs = [
                    TaskSpec(
                        "issuer_search",
                        {"issuer_id": issuer_id},
                        lane="discovery",
                        host=finder.host,
                        scope="item",
                    )
                    for issuer_id in ("city", "town")
                ]
            else:
                specs = finder.plan(source)
            if index in (5, 6):
                specs += [
                    TaskSpec(
                        "issuer_search",
                        {"issuer_id": issuer_id},
                        lane="discovery",
                        host=finder.host,
                        scope="item",
                    )
                    for issuer_id in ("city", "town")
                ]
            if index == 7:
                assert db.execute(
                    "SELECT count(*) FROM candidates WHERE issuer_id IN ('city','town')"
                ).fetchone() == (0,)
            queue.enqueue(source, specs, finder_run_id=uuid4())
            for _ in range(30):
                row = db.execute(
                    "SELECT task_id FROM tasks WHERE source_id=%s AND status='ready' ORDER BY task_id LIMIT 1",
                    (source.source_id,),
                ).fetchone()
                if row is None:
                    break
                task = queue.claim("discovery", "fixture-worker", task_id=row[0])
                assert task is not None
                reserve = partial(
                    reserve_finder_send, db, task.finder_run_id, finder.platform
                )
                with open_fetcher(
                    task, finder.version, hosts, raw, staging, reserve_send=reserve
                ) as fetch:
                    result = finder.run(task, fetch)
                assert result.outcome == Outcome.DONE, result.note
                assert queue.finish(task, result)
            else:
                raise AssertionError(
                    f"{finder.platform} did not settle within fixture task bound"
                )
            completed.append(finder.platform)
        assert certificate.call_count == 1
        assert not any(
            call.request.url.host.endswith(".portal.invalid") for call in http.calls
        )

    assert completed == ordered
    rows = db.execute(
        "SELECT c.issuer_id,c.url,c.status,t.status,t.params FROM candidates c JOIN tasks t "
        "ON t.source_id='discovery-verify' AND t.params->>'candidate_id'=c.candidate_id::text "
        "WHERE c.issuer_id IN ('city','town') ORDER BY c.issuer_id"
    ).fetchall()
    assert len(rows) == 2
    for issuer_id, url, status, task_status, params in rows:
        host, permit_types = {
            "city": ("elm", ["building", "electrical"]),
            "town": ("cedar", ["electrical"]),
        }[issuer_id]
        assert (url, status, task_status) == (
            f"https://{host}.portal.invalid/records",
            "new",
            "ready",
        )
        assert params["cells"] == [[issuer_id, code] for code in permit_types]
        evidence = params["config"]["discovery_evidence"]
        assert evidence["page_url"] == f"https://{host}.invalid/permits"
        assert evidence["referring_url"] == f"https://{host}.invalid/"
        assert evidence["fetch_id"] and evidence["sha256"]
        assert f"https://{host}.invalid/permits" in params["evidence_urls"]
    assert db.execute("SELECT count(*) FROM source_cells").fetchone() == (0,)
    assert db.execute("SELECT DISTINCT status FROM cells").fetchall() == [
        ("searching",)
    ]
    assert db.execute(
        "SELECT finder_report->'certificate_ids' FROM tasks "
        "WHERE source_id='finder-certificate-transparency' AND kind='index_publication'"
    ).fetchone() == ([123],)
    assert db.execute(
        "SELECT count(*) FROM candidates WHERE issuer_id='stale'"
    ).fetchone() == (2,)
    archive_params = db.execute(
        "SELECT params FROM tasks WHERE source_id='discovery-verify' AND params->>'url'=%s",
        (archived,),
    ).fetchone()[0]
    assert archive_params["cells"] == []
    assert archive_params["platform_guess"] is None
    assert archive_params["config"]["discovery_evidence"]["capture"]["url"] == archived
    assert (
        db.execute(
            "SELECT count(*) FROM tasks WHERE source_id='finder-common-crawl' AND parent_task_id IS NOT NULL"
        ).fetchone()[0]
        >= 4
    )
    assert {
        row[0] for row in db.execute("SELECT DISTINCT source_id FROM fetch_staging")
    } == set(ordered[1:])
    assert objects
