"""Behavioral checks driven by tests/verify_finder.py for one selected finder."""

import inspect
import json
from dataclasses import replace
from decimal import Decimal
from functools import partial
from hashlib import sha256
from pathlib import Path
from unittest.mock import Mock
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
import respx
from robots_cache import mock_robots_hosts
from test_catalog_finders import CATALOG_PAGES, FIXTURES, issuer
from test_import_rules import ROOT, imports, violations

from permits.core.discovery import DiscoveryBudget
from permits.core.models import BuiltinFinder, Candidate, Outcome, Source, Task
from permits.core.source_registry import RegistryEntry
from permits.db.discovery import insert_candidates
from permits.discovery.finders.archive import ArchiveFinder
from permits.discovery.finders.catalogs import catalog_finders
from permits.discovery.finders.certificates import CertificateFinder
from permits.discovery.finders.registry import RegistryFinder
from permits.discovery.finders.website import WebsiteCrawlFinder
from permits.fetch.errors import BlockedError
from permits.fetch.fetcher import open_fetcher
from permits.fetch.policy import policy_for_platform
from permits.storage.raw import RawStore, raw_key
from permits.storage.staging import Staging

pytest_plugins = ("test_migrations",)


@pytest.fixture
def finder(finder_name):
    rules = {"opengov": {"url_pattern": r"^https://[a-z]+\.portal\.test/"}}
    entry = RegistryEntry(
        issuer_id="city",
        url="https://alpha.portal.test/building",
        platform="opengov",
        cells=[{"issuer_id": "city", "permit_type": "building"}],
        config={},
    )
    if finder_name == BuiltinFinder.CERTIFICATES:
        return CertificateFinder([entry], rules)
    if finder_name == BuiltinFinder.COMMON_CRAWL:
        return ArchiveFinder([entry], rules)
    if finder_name == BuiltinFinder.WEBSITE:
        return WebsiteCrawlFinder(
            [issuer("city", "City of Example", website="https://city.example/")],
            ["building"],
            rules,
        )
    if finder_name == RegistryFinder.platform:
        entry = RegistryEntry.model_validate(
            {
                "issuer_id": "city",
                "url": "https://portal.test/permits",
                "platform": "socrata",
                "config": {},
                "cells": [{"issuer_id": "city", "permit_type": "test_type"}],
            }
        )
        return RegistryFinder([entry])
    return next(f for f in catalog_finders((), ()) if f.platform == finder_name)


class OfflinePage:
    """One planned finder job, with in-process HTTP and S3 fixture boundaries."""

    def __init__(self, finder, http):
        self.finder = finder
        self.http = http
        self.source = Mock(spec=Source, platform=finder.platform, issuer_id=None)
        (self.spec,) = finder.plan(self.source)
        self.objects = {}
        client = Mock()

        def put_object(*, Key, Body, IfNoneMatch, **kwargs):
            assert IfNoneMatch == "*"
            self.objects[Key] = Body.read()

        client.put_object.side_effect = put_object
        self.raw = RawStore(client, "fixture")
        self.staging = Mock(spec=Staging)
        self.staging.cached_get.return_value = None
        self.hosts = mock_robots_hosts()
        self.body = None
        self.endpoint = getattr(finder, "endpoint", None)
        if finder.platform == BuiltinFinder.WEBSITE:
            self.endpoint = "https://city.example/"
            self.body = b'<html><title>City of Example</title><body><a href="https://alpha.portal.test/building">Search building permit records</a></body></html>'
            http.get(self.endpoint).respond(
                200, content=self.body, headers={"content-type": "text/html"}
            )
        if finder.platform == BuiltinFinder.CERTIFICATES:
            self.body = b'[{"id":123,"name_value":"alpha.portal.test","common_name":"alpha.portal.test","issuer_name":"Test CA"}]'
            http.get(self.endpoint).respond(
                200, content=self.body, headers={"content-type": "application/json"}
            )
        if finder.platform == BuiltinFinder.COMMON_CRAWL:
            self.endpoint = "https://index.commoncrawl.org/CC-MAIN-2026-43-index"
            self.spec = replace(
                self.spec,
                params={
                    **self.spec.params,
                    "collection": "CC-MAIN-2026-43",
                    "pages": 1,
                    "page": 0,
                },
            )
            self.body = b'{"url":"https://alpha.portal.test/building","timestamp":"20261010000000","status":"200","mime":"text/html"}\n'
            http.get(self.endpoint).respond(
                200, content=self.body, headers={"content-type": "text/x-ndjson"}
            )
        if finder.platform in (BuiltinFinder.CERTIFICATES, BuiltinFinder.WEBSITE):
            parts = urlsplit(self.endpoint)
            with self.hosts.robots_cache(f"{parts.scheme}://{parts.netloc}") as cache:
                cache.store(b"User-agent: *\nAllow: /\n")
        if finder.platform in CATALOG_PAGES:
            page = FIXTURES[CATALOG_PAGES[finder.platform]]["first"]
            self.body = (json.dumps(page, indent=2) + "\n").encode()
            http.get(finder.endpoint).respond(
                200, content=self.body, headers={"Content-Type": finder.content_type}
            )

    def fetcher(self, spec, **options):
        task = Mock(
            spec=Task,
            task_id=1,
            source=self.source,
            source_id=self.finder.platform,
            host=spec.host,
            lane=spec.lane,
            kind=spec.kind,
            params=spec.params,
            claim_deadline=None,
        )
        return task, open_fetcher(
            task, self.finder.version, self.hosts, self.raw, self.staging, **options
        )

    def run(self, spec, **options):
        task, scope = self.fetcher(spec, **options)
        with scope as fetcher:
            return self.finder.run(task, fetcher)


@pytest.fixture
def page(finder, monkeypatch):
    monkeypatch.setenv("DATA_GOV_API_KEY", "fixture-only")
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as http:
        yield OfflinePage(finder, http)


@pytest.mark.finder_check("imports")
def test_fetcher_boundary(finder):
    pending = {
        Path(inspect.getfile(cls))
        for cls in type(finder).__mro__
        if cls.__module__.startswith("permits.")
    }
    modules = {
        ".".join(path.relative_to(ROOT.parent).with_suffix("").parts).removesuffix(
            ".__init__"
        ): path
        for path in (ROOT / "discovery/finders").rglob("*.py")
    }
    seen, errors = set(), []
    while pending:
        path = pending.pop()
        seen.add(path)
        source = path.read_text()
        errors.extend(violations(path, source))
        package = ".".join(path.parent.relative_to(ROOT.parent).parts)
        for _, dependency in imports(source, package):
            pending.update(
                target
                for name, target in modules.items()
                if target not in seen
                and (dependency == name or dependency.startswith(name + "."))
            )
    assert not errors, "\n".join(errors)


@pytest.mark.finder_check("matching")
def test_labeled_hits(finder_name, record_property):
    from finder_matching import check_matching

    try:
        evidence = check_matching(finder_name)
    except AssertionError as error:
        record_property("matching", str(error))
        raise
    record_property("matching", evidence)


@pytest.mark.finder_check("raw")
def test_saved_response(page):
    def staged(record, **kwargs):
        assert page.objects[record.s3_key] == page.body

    page.staging.insert.side_effect = staged
    result = page.run(page.spec)
    assert result.outcome == Outcome.DONE, result.note
    assert result.candidates
    if page.body is None:
        assert not page.http.calls and not page.objects
        page.staging.insert.assert_not_called()
        return
    assert len(page.http.calls) == 1
    page.staging.insert.assert_called_once()
    (record,) = page.staging.insert.call_args.args
    digest = sha256(page.body).hexdigest()
    assert page.objects == {raw_key(digest): page.body}
    assert (record.sha256, record.s3_key, record.bytes) == (
        digest,
        raw_key(digest),
        len(page.body),
    )
    assert (record.url, record.task_id, record.connector, record.connector_version) == (
        page.endpoint,
        1,
        page.finder.platform,
        page.finder.version,
    )


@pytest.mark.parametrize(
    ("cap", "requests", "dollars", "price"),
    [
        pytest.param(
            "request", 1, "1", "0", marks=pytest.mark.finder_check("requests")
        ),
        pytest.param(
            "dollar", 8, "0.03", "0.02", marks=pytest.mark.finder_check("dollars")
        ),
    ],
)
def test_run_stops_at_budget(page, db, cap, requests, dollars, price):
    from permits.db.finder_spend import reserve_finder_send, set_finder_budget

    db.commit()
    db.autocommit = True
    run_id = uuid4()
    finder = page.finder.platform
    if finder == RegistryFinder.platform:
        requests, dollars, price = 0, "0", "0"
    set_finder_budget(
        db,
        DiscoveryBudget(run_id, finder, requests, Decimal(dollars)),
        dollars_per_request=Decimal(price),
    )
    reserve = partial(reserve_finder_send, db, run_id, finder)
    first = page.run(page.spec, reserve_send=reserve)
    assert first.outcome == Outcome.DONE and first.candidates, first.note
    if finder == RegistryFinder.platform:
        assert first.next_tasks == [] and not page.http.calls
        expected = (0, Decimal(0))
    else:
        (following,) = first.next_tasks or [page.spec]
        second = page.run(following, reserve_send=reserve)
        assert second.outcome == Outcome.CAPPED, second.note
        assert f"{cap} cap" in second.note.lower()
        assert second.next_tasks == [] and len(page.http.calls) == 1
        expected = (1, Decimal(price))
    used = db.execute(
        "SELECT requests_used, dollars_used FROM finder_budgets WHERE run_id=%s AND finder=%s",
        (run_id, finder),
    ).fetchone()
    assert used == expected


@pytest.mark.finder_check("robots")
def test_registered_robots_policy(page):
    policy = policy_for_platform(page.finder.platform)
    if policy == "published_data":
        assert page.finder.platform != RegistryFinder.platform
        assert page.run(page.spec).outcome == Outcome.DONE
        assert [call.request.url.path for call in page.http.calls] == [
            urlsplit(page.endpoint).path
        ]
        return
    assert policy == "crawl"
    page.hosts = mock_robots_hosts()
    target = page.endpoint or "https://portal.test/private"
    origin = urlsplit(target)
    robots_url = f"{origin.scheme}://{origin.netloc}/robots.txt"
    policy_body = b"User-agent: *\nDisallow: /\n"
    robots = page.http.get(robots_url).respond(200, content=policy_body)
    if page.finder.platform == RegistryFinder.platform:
        assert page.run(page.spec).outcome == Outcome.DONE
        assert not page.http.calls
        _, scope = page.fetcher(page.spec)
        with scope as fetcher, pytest.raises(BlockedError, match="robots"):
            fetcher.get(target)
    else:
        result = page.run(page.spec)
        assert result.outcome == Outcome.BLOCKED and "robots" in result.note.lower()
    assert robots.call_count == 1 and len(page.http.calls) == 1
    assert list(page.objects.values()) == [policy_body]
    page.staging.insert.assert_called_once()
    assert page.staging.insert.call_args.args[0].url == robots_url


@pytest.mark.finder_check("dedupe")
def test_persisted_candidate_key(page, db):
    result = page.run(page.spec)
    assert result.outcome == Outcome.DONE and result.candidates, result.note
    observed: Candidate = result.candidates[0]
    assert observed.finder == page.finder.platform
    db.execute(
        "INSERT INTO issuers (issuer_id, level, kind, name, seed_source) "
        "VALUES ('county', 'local', 'county', 'Test County', 'fixture')"
    )
    rows = [
        replace(observed, issuer_id=publisher, url=url, cells=[])
        for publisher, url in [
            ("city", observed.url),
            ("county", observed.url),
            ("city", observed.url + "/another"),
            (None, observed.url),
        ]
    ]
    probes = insert_candidates(db, rows + rows)
    assert len(probes) == len(rows)
    db.commit()
    assert insert_candidates(db, rows) == []
    persisted = db.execute("SELECT issuer_id, url FROM candidates").fetchall()
    assert len(persisted) == len(rows)
    assert set(persisted) == {(row.issuer_id, row.url) for row in rows}
