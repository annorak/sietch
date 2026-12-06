"""Catalog discovery behavior against saved, synthetic public metadata shapes."""

import copy
import io
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from permits.core.models import Outcome, Source, Task
from permits.discovery.finders import Record
from permits.discovery.finders.catalogs import (
    ArcGISHub,
    ArcGISOnline,
    DataGov,
    Page,
    SocrataCatalog,
    catalog_finders,
)
from permits.discovery.finders.matching import IssuerIndex, evidenced_types, public_url
from permits.discovery.issuers import Issuer
from permits.fetch.errors import (
    BlockedError,
    GoneError,
    PlainForbiddenError,
    RateLimitedError,
)
from permits.fetch.validators import check_content_type

FIXTURES = json.loads(
    (Path(__file__).parent / "fixtures/discovery/catalogs.json").read_text()
)
CATALOG_PAGES = {
    SocrataCatalog.platform: "socrata",
    ArcGISOnline.platform: "arcgis",
    ArcGISHub.platform: "hub",
    DataGov.platform: "data-gov",
}


def issuer(identifier, name, kind="municipality", state="OK", website=None):
    return Issuer(
        issuer_id=identifier,
        name=name,
        level="local",
        kind=kind,
        state_code=state,
        website=website,
        seed_source="fixture",
    )


@pytest.fixture
def issuers():
    return [
        issuer("tulsa-city", "City of Tulsa", website="https://www.tulsa.gov"),
        issuer("tulsa-county", "Tulsa County", "county"),
        issuer("springfield-il", "City of Springfield", state="IL"),
        issuer("springfield-mo", "City of Springfield", state="MO"),
    ]


def task(kind="catalog_search", params=None):
    return Mock(
        spec=Task, kind=kind, params=params or {}, host="unused.example.invalid"
    )


def fetcher(document, content_type=None, final_url=None):
    fetch = Mock()
    body = json.dumps(document).encode()

    def get(url, *, params=None, validate=None, expected_content_type=None):
        actual = content_type or (
            "application/geo+json" if "hub.arcgis.com" in url else "application/json"
        )
        if expected_content_type is not None:
            check_content_type(actual, expected_content_type)
        stream = io.BytesIO(body)
        if validate:
            validate(stream)
            stream.seek(0)
        return SimpleNamespace(body=stream, final_url=final_url or url)

    fetch.get.side_effect = get
    return fetch


@pytest.mark.parametrize(
    ("finder_type", "key", "expected", "cursor"),
    [
        (SocrataCatalog, "socrata", "tulsa-city", 2),
        (ArcGISOnline, "arcgis", "tulsa-city", 2),
        (ArcGISHub, "hub", "tulsa-county", 2),
        (DataGov, "data-gov", "springfield-il", "fixture-next-page"),
    ],
)
def test_catalog_pages_match_each_result_and_paginate(
    issuers, finder_type, key, expected, cursor
):
    finder = finder_type(issuers, ["building", "electrical", "plumbing"])
    fetch = fetcher(FIXTURES[key]["first"])
    result = finder.run(task(), fetch)
    assert result.outcome == Outcome.DONE
    assert result.candidates
    assert {c.issuer_id for c in result.candidates} == {expected}
    assert all((expected, "building") in c.cells for c in result.candidates)
    assert all((expected, "plumbing") not in c.cells for c in result.candidates)
    assert all(c.status == "new" for c in result.candidates)
    assert all(c.evidence_urls == [finder.endpoint] for c in result.candidates)
    (next_task,) = result.next_tasks
    assert next_task.params["cursor"] == cursor
    assert next_task.scope == "item"
    assert next_task.host == finder.host
    assert next_task.lane == "discovery"
    final = finder.run(task(params=next_task.params), fetcher(FIXTURES[key]["last"]))
    assert final.outcome == Outcome.DONE
    assert final.next_tasks == []
    assert fetch.get.call_args.args == (finder.endpoint,)


@pytest.mark.finder_fixture(SocrataCatalog.platform)
def test_socrata_uses_dataset_metadata_url_and_shared_domain_suffix(issuers):
    finder = SocrataCatalog(issuers, ["building", "plumbing"])
    result = finder.run(task(), fetcher(FIXTURES["socrata"]["first"]))
    (candidate,) = result.candidates
    assert candidate.url == "https://data.tulsa.gov/api/views/abcd-1234"
    assert candidate.config["dataset_id"] == "abcd-1234"
    assert candidate.config["discovery_evidence"]["matched_by"] == "domain"
    assert candidate.cells == [("tulsa-city", "building")]
    assert candidate.platform_guess == "socrata"


@pytest.mark.finder_fixture(DataGov.platform)
def test_shared_dataset_url_preserves_distinct_publishing_issuers(issuers):
    url = "https://state.example/datasets/building"
    rows = [
        {"title": "Building permits", "publisher": publisher, "landingPage": url}
        for publisher in ("City of Springfield, IL", "City of Springfield, MO")
    ]
    result = DataGov(issuers, ["building"]).run(task(), fetcher({"results": rows}))
    assert {(c.issuer_id, c.url) for c in result.candidates} == {
        ("springfield-il", url),
        ("springfield-mo", url),
    }


@pytest.mark.finder_fixture(SocrataCatalog.platform)
def test_unmatched_result_is_not_assigned_to_current_issuer(issuers):
    finder = SocrataCatalog(issuers, ["building", "plumbing"])
    result = finder.run(
        task("issuer_search", {"issuer_id": "tulsa-city", "cursor": 2}),
        fetcher(FIXTURES["socrata"]["last"]),
    )
    (candidate,) = result.candidates
    assert candidate.issuer_id is None
    assert candidate.cells == []
    assert candidate.status == "new"


@pytest.mark.finder_fixture(DataGov.platform)
def test_catalog_response_evidence_removes_credentials_and_queries(issuers):
    result = DataGov(issuers, ["building"]).run(
        task(),
        fetcher(
            FIXTURES["data-gov"]["first"],
            final_url="https://user:password@catalog.example/response?q=secret&api_key=secret#secret",
        ),
    )
    assert result.candidates
    assert all(
        candidate.evidence_urls == ["https://catalog.example/response"]
        for candidate in result.candidates
    )


@pytest.mark.finder_fixture(SocrataCatalog.platform)
def test_catalog_response_url_does_not_supply_publisher_identity(issuers):
    result = SocrataCatalog(issuers, ["building"]).run(
        task(params={"cursor": 2}),
        fetcher(FIXTURES["socrata"]["last"], final_url="https://tulsa.gov/catalog"),
    )
    (candidate,) = result.candidates
    assert candidate.evidence_urls == ["https://tulsa.gov/catalog"]
    assert candidate.issuer_id is None
    assert candidate.cells == []


@pytest.mark.parametrize(
    ("text", "estimate", "expected_issuer", "expected_confidence"),
    [
        ("City of Tulsa building permits", 0.3, "tulsa-city", 0.3),
        ("City of Tulsa building permits", 0.99, "tulsa-city", 0.7),
        ("Unknown place building permits", 0.99, None, None),
    ],
)
@pytest.mark.finder_fixture(DataGov.platform)
def test_record_confidence_can_only_lower_identity_confidence(
    issuers, text, estimate, expected_issuer, expected_confidence
):
    finder = DataGov(issuers, ["building"])
    finder.parse = Mock(
        return_value=Page(
            [
                Record(
                    "https://records.example/permits",
                    "Building permits",
                    text,
                    None,
                    confidence=estimate,
                )
            ],
            None,
        )
    )
    result = finder.run(task(), fetcher({"results": []}))
    (candidate,) = result.candidates
    assert candidate.issuer_id == expected_issuer
    assert candidate.confidence == expected_confidence
    assert candidate.cells == (
        [(expected_issuer, "building")] if expected_issuer else []
    )


@pytest.mark.finder_fixture(ArcGISOnline.platform)
def test_issuer_search_preserves_scope_and_rediscovery_context(issuers):
    finder = ArcGISOnline(issuers, ["building"])
    fetch = fetcher(FIXTURES["arcgis"]["first"])
    params = {"issuer_id": "tulsa-county", "rediscovery_id": "loss-1"}
    result = finder.run(task("issuer_search", params), fetch)
    assert result.candidates == []
    (next_task,) = result.next_tasks
    assert next_task.kind == "issuer_search"
    assert next_task.params == {**params, "cursor": 2, "page": 1}
    assert "Tulsa County" in fetch.get.call_args.kwargs["params"]["q"]


def test_domain_and_names_resolve_only_unambiguous_issuers(issuers):
    index = IssuerIndex(issuers)
    assert (
        index.match("building permits", ["https://data.tulsa.gov/a"])[0].issuer_id
        == "tulsa-city"
    )
    assert (
        index.match("building permits", ["https://tulsa.gov.evil.invalid/a"])[0] is None
    )
    assert index.match("Springfield building permits", [])[0] is None
    assert (
        index.match("City of Springfield, IL building permits", [])[0].issuer_id
        == "springfield-il"
    )
    assert (
        index.match("City of Springfield, Illinois building permits", [])[0].issuer_id
        == "springfield-il"
    )
    assert index.match("Tulsa building permits", [])[0] is None
    assert (
        index.match("Tulsa County building permits", [])[0].issuer_id == "tulsa-county"
    )
    assert (
        index.match("Tulsa County building permits", ["https://data.tulsa.gov/a"])[0]
        is None
    )
    assert (
        index.match("City of Tulsa building permits", [])[0].issuer_id == "tulsa-city"
    )


def test_shared_publisher_domain_remains_ambiguous(issuers):
    issuers[1] = issuers[1].model_copy(update={"website": "https://tulsa.gov"})
    assert (
        IssuerIndex(issuers).match("Building permits", ["https://data.tulsa.gov/a"])[0]
        is None
    )


def test_cells_require_named_type_and_permit_context():
    codes = [
        "building",
        "electrical",
        "plumbing",
        "zoning_permit",
        "certificate_of_occupancy",
    ]
    assert evidenced_types("Building footprints", codes) == []
    assert evidenced_types("Electrical permits for building work", codes) == [
        "electrical"
    ]
    assert evidenced_types("Issued building and electrical permits", codes) == [
        "building",
        "electrical",
    ]
    assert evidenced_types("Zoning permits", codes) == ["zoning_permit"]
    assert evidenced_types("Certificate of occupancy", codes) == [
        "certificate_of_occupancy"
    ]


@pytest.mark.parametrize("key", ["socrata", "arcgis", "hub", "data-gov"])
def test_invalid_envelope_is_broken_never_done(issuers, key):
    finder = dict(
        zip(
            ["socrata", "arcgis", "hub", "data-gov"],
            catalog_finders(issuers, ["building"]),
        )
    )[key]
    for document in (
        {},
        {"error": {"message": "bad request"}},
        {"results": "not an array"},
    ):
        result = finder.run(task(), fetcher(document))
        assert result.outcome == Outcome.BROKEN
        assert result.note


@pytest.mark.parametrize(
    ("error", "outcome"),
    [
        (BlockedError("API key required"), Outcome.BLOCKED),
        (RateLimitedError("rate limited", 15), Outcome.RETRY),
        (PlainForbiddenError("HTTP 403"), Outcome.RETRY),
        (GoneError("catalog moved"), Outcome.GONE),
    ],
)
@pytest.mark.finder_fixture(DataGov.platform)
def test_fetch_failures_keep_worker_classification(issuers, error, outcome):
    fetch = Mock()
    fetch.get.side_effect = error
    result = DataGov(issuers, ["building"]).run(task(), fetch)
    assert result.outcome == outcome
    assert result.plain_403 == isinstance(error, PlainForbiddenError)
    if outcome == Outcome.RETRY:
        assert result.retry_after_s == error.retry_after_s


@pytest.mark.finder_fixture(ArcGISOnline.platform)
def test_nonadvancing_cursor_and_search_cap_are_broken(issuers):
    document = copy.deepcopy(FIXTURES["arcgis"]["first"])
    document["nextStart"] = 1
    finder = ArcGISOnline(issuers, ["building"])
    assert finder.run(task(), fetcher(document)).outcome == Outcome.BROKEN
    document.update(total=10000, nextStart=-1)
    assert (
        finder.run(
            task("issuer_search", {"issuer_id": "tulsa-city", "cursor": 9999}),
            fetcher(document),
        ).outcome
        == Outcome.BROKEN
    )


@pytest.mark.finder_fixture(DataGov.platform)
def test_data_gov_repeated_cursor_is_broken(issuers):
    result = DataGov(issuers, ["building"]).run(
        task(params={"cursor": "fixture-next-page"}),
        fetcher(FIXTURES["data-gov"]["first"]),
    )
    assert result.outcome == Outcome.BROKEN


@pytest.mark.finder_fixture(ArcGISOnline.platform)
def test_arcgis_premature_empty_page_is_not_complete(issuers):
    arcgis = {"total": 10, "start": 1, "num": 0, "nextStart": -1, "results": []}
    assert (
        ArcGISOnline(issuers, ["building"]).run(task(), fetcher(arcgis)).outcome
        == Outcome.BROKEN
    )


@pytest.mark.finder_fixture(ArcGISHub.platform)
def test_hub_premature_empty_page_is_not_complete(issuers):
    hub = copy.deepcopy(FIXTURES["hub"]["first"])
    hub["numberReturned"] = 0
    assert (
        ArcGISHub(issuers, ["building"]).run(task(), fetcher(hub)).outcome
        == Outcome.BROKEN
    )


@pytest.mark.parametrize(
    ("finder_type", "key", "total_key"),
    [
        (SocrataCatalog, "socrata", "resultSetSize"),
        (ArcGISOnline, "arcgis", "total"),
        (ArcGISHub, "hub", "numberMatched"),
    ],
)
def test_capped_global_search_preserves_candidates_and_falls_back_by_issuer(
    issuers, finder_type, key, total_key
):
    document = copy.deepcopy(FIXTURES[key]["first"])
    document[total_key] = 10000
    finder = finder_type(issuers, ["building"])
    result = finder.run(task(), fetcher(document))
    assert result.outcome == Outcome.DONE
    assert result.candidates
    assert {t.params["issuer_id"] for t in result.next_tasks} == {
        i.issuer_id for i in issuers
    }
    assert all(
        t.kind == "issuer_search" and t.host == finder.host for t in result.next_tasks
    )
    no_issuers = finder_type([], ["building"]).run(task(), fetcher(document))
    assert no_issuers.outcome == Outcome.BROKEN
    assert all(spec.scope == "item" for spec in result.next_tasks)
    assert no_issuers.candidates
    assert not no_issuers.next_tasks
    scoped = finder.run(
        task("issuer_search", {"issuer_id": "springfield-il"}), fetcher(document)
    )
    assert scoped.outcome == Outcome.BROKEN
    assert not scoped.next_tasks


@pytest.mark.finder_fixture(ArcGISHub.platform)
def test_hub_null_url_item_is_preserved_without_claiming_platform(issuers):
    document = copy.deepcopy(FIXTURES["hub"]["first"])
    document["numberMatched"] = 1
    properties = document["features"][0]["properties"]
    properties.update(id="a" * 32, url=None, description="", accessInformation="")
    result = ArcGISHub(issuers, ["building"]).run(task(), fetcher(document))
    assert result.outcome == Outcome.DONE
    (candidate,) = result.candidates
    assert candidate.url == "https://www.arcgis.com/home/item.html?id=" + "a" * 32
    assert candidate.platform_guess is None


@pytest.mark.finder_fixture(ArcGISHub.platform)
def test_hub_accepts_missing_number_matched_and_real_geojson_media_type(issuers):
    document = copy.deepcopy(FIXTURES["hub"]["first"])
    del document["numberMatched"]
    finder = ArcGISHub(issuers, ["building"])
    result = finder.run(
        task(), fetcher(document, "application/geo+json; charset=utf-8")
    )
    assert result.outcome == Outcome.DONE
    assert result.candidates
    assert not result.next_tasks
    assert finder.run(task(), fetcher(document, "text/html")).outcome == Outcome.BROKEN


def test_factory_shares_index_and_plans_explicit_hosts(issuers):
    finders = catalog_finders(issuers, ["building"])
    assert len({id(f.index) for f in finders}) == 1
    for finder in finders:
        (planned,) = finder.plan(Mock(spec=Source))
        assert planned.host == finder.host
        assert planned.kind == "catalog_search"
        assert planned.scope == "item"
        assert planned.lane == "discovery"


@pytest.mark.parametrize(
    "url",
    [
        "javascript:alert(1)",
        "https://user:secret@example.invalid/a",
        "https://example.invalid/a?api_key=secret",
        "https://example.invalid/a?%74oken=secret",
    ],
)
def test_credential_urls_are_not_candidates(url):
    assert not public_url(url)
