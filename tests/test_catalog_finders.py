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
    ShapeError,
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
        spec=Task,
        task_id=1,
        kind=kind,
        params=params or {},
        host="unused.example.invalid",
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


@pytest.mark.parametrize(
    "finder_type,key",
    [
        (SocrataCatalog, "socrata"),
        (ArcGISOnline, "arcgis"),
        (ArcGISHub, "hub"),
        (DataGov, "data-gov"),
    ],
)
@pytest.mark.parametrize("final_page", [False, True])
def test_malformed_catalog_row_preserves_valid_rows_and_pagination(
    issuers, finder_type, key, final_page
):
    document = copy.deepcopy(FIXTURES[key]["first"])
    rows_key = "features" if key == "hub" else "results"
    valid = document[rows_key][0]
    malformed = copy.deepcopy(valid)
    if key == "socrata":
        malformed["resource"].pop("id")
        document["resultSetSize"] = 3
    elif key == "hub":
        malformed["properties"].pop("title")
        document.update(numberReturned=2, numberMatched=3)
    else:
        malformed.pop("title")
        if key == "arcgis":
            document.update(total=3, nextStart=3)
    malformed["untrusted_detail"] = "https://user:secret@publisher.test/private"
    document[rows_key] = [malformed, valid]
    if final_page:
        if key == "socrata":
            document["resultSetSize"] = 2
        elif key == "arcgis":
            document.update(total=2, nextStart=-1)
        elif key == "hub":
            document["numberMatched"] = 2
        else:
            document.pop("after")
    finder = finder_type(issuers, ["building"])
    result = finder.run(task(), fetcher(document))
    assert result.outcome is Outcome.DONE
    assert result.candidates
    assert result.finder_report["status"] == "incomplete"
    failures = [{"row_index": 0, "reason": "Catalog expected a nonempty string"}]
    assert result.finder_report["failures"] == failures
    continuations = [
        spec for spec in result.next_tasks if spec.kind == "catalog_search"
    ]
    if final_page:
        assert not continuations
    else:
        [continuation] = continuations
        assert continuation.params["cursor"] == (
            "fixture-next-page" if key == "data-gov" else 2 if key == "socrata" else 3
        )
    failure = next(
        spec for spec in result.next_tasks if spec.kind == "catalog_page_failure"
    )
    assert failure.scope == "item"
    assert failure.params == {"catalog_task_id": 1, "failures": failures}
    fetch = Mock()
    rejected = finder.run(task(failure.kind, failure.params), fetch)
    assert rejected.outcome is Outcome.BROKEN
    assert rejected.finder_report["status"] == "incomplete"
    assert rejected.finder_report["failures"] == failures
    assert "secret" not in repr(result.finder_report)
    assert "secret" not in repr(failure.params) + rejected.note
    fetch.get.assert_not_called()
    with pytest.raises(ShapeError, match="malformed records"):
        finder.probe(finder.endpoint, fetcher(document))


@pytest.mark.parametrize(
    "invalid", [None, {}, {"accessURL": 1}, {"accessURL": "https://[secret"}]
)
def test_data_gov_preserves_valid_distributions_around_malformed_entry(
    issuers, invalid
):
    finder = DataGov(issuers, ["building"])
    document = {
        "results": [
            {
                "title": "Building permits",
                "publisher": "City of Tulsa",
                "landingPage": "https://records.test/dataset",
                "dcat": {
                    "distribution": [
                        {"accessURL": "https://records.test/before.csv"},
                        invalid,
                        {"downloadURL": "https://records.test/after.csv"},
                    ]
                },
            }
        ]
    }
    result = finder.run(task(), fetcher(document))
    assert result.outcome is Outcome.DONE
    assert {candidate.url for candidate in result.candidates} == {
        "https://records.test/dataset",
        "https://records.test/before.csv",
        "https://records.test/after.csv",
    }
    [failure] = result.finder_report["failures"]
    assert failure["row_index"] == 0 and failure["distribution_index"] == 1
    assert failure["reason"]
    assert "secret" not in repr(result.finder_report)
    [review] = result.next_tasks
    assert review.kind == "catalog_page_failure" and review.scope == "item"


@pytest.mark.parametrize(
    "finder_type,key",
    [
        (SocrataCatalog, "socrata"),
        (ArcGISOnline, "arcgis"),
        (ArcGISHub, "hub"),
        (DataGov, "data-gov"),
    ],
)
def test_all_malformed_final_page_requires_review(issuers, finder_type, key):
    document = copy.deepcopy(FIXTURES[key]["first"])
    document["features" if key == "hub" else "results"] = [None]
    if key == "socrata":
        document["resultSetSize"] = 1
    elif key == "arcgis":
        document.update(total=1, nextStart=-1)
    elif key == "hub":
        document.update(numberReturned=1, numberMatched=1)
    else:
        document.pop("after")
    finder = finder_type(issuers, ["building"])
    result = finder.run(task(), fetcher(document))
    assert not result.candidates
    assert result.finder_report["status"] == "incomplete"
    [review] = result.next_tasks
    fetch = Mock()
    failed = finder.run(task(review.kind, review.params), fetch)
    assert failed.outcome is Outcome.BROKEN
    assert failed.finder_report["failures"] == [
        {"row_index": 0, "reason": "Catalog expected a JSON object"}
    ]
    fetch.get.assert_not_called()


@pytest.mark.parametrize("value", [None, ""])
def test_missing_arcgis_service_url_requires_review(issuers, value):
    document = copy.deepcopy(FIXTURES["arcgis"]["first"])
    document.update(total=1, nextStart=-1)
    document["results"][0]["url"] = value
    result = ArcGISOnline(issuers, ["building"]).run(task(), fetcher(document))
    assert not result.candidates
    assert result.finder_report["status"] == "incomplete"
    [review] = result.next_tasks
    assert review.kind == "catalog_page_failure"


@pytest.mark.parametrize(
    "finder_type,key",
    [(ArcGISOnline, "arcgis"), (ArcGISHub, "hub"), (DataGov, "data-gov")],
)
@pytest.mark.parametrize(
    "url", ["relative/path", "https://user:secret@records.test/private"]
)
def test_invalid_catalog_url_keeps_valid_neighbor_and_requires_review(
    issuers, finder_type, key, url
):
    document = copy.deepcopy(FIXTURES[key]["first"])
    rows_key = "features" if key == "hub" else "results"
    invalid = copy.deepcopy(document[rows_key][0])
    if key == "hub":
        invalid["properties"]["url"] = url
        document.update(numberReturned=2, numberMatched=2)
    else:
        invalid["url" if key == "arcgis" else "landingPage"] = url
        if key == "arcgis":
            document.update(total=2, nextStart=-1)
    document[rows_key].insert(0, invalid)
    result = finder_type(issuers, ["building"]).run(task(), fetcher(document))
    assert result.candidates and all(
        public_url(candidate.url) for candidate in result.candidates
    )
    assert result.finder_report["status"] == "incomplete"
    assert result.finder_report["failures"][0]["row_index"] == 0
    assert "secret" not in repr(result.finder_report) + repr(result.next_tasks)


@pytest.mark.parametrize(
    "field,value,expected",
    [
        ("landingPage", 1, "https://records.test/distribution.csv"),
        ("slug", "../secret", "https://records.test/distribution.csv"),
        ("distribution", None, "https://records.test/landing"),
        ("distribution", {}, "https://records.test/landing"),
    ],
)
def test_data_gov_preserves_independent_urls(issuers, field, value, expected):
    row = {
        "title": "Building permits",
        "publisher": "City of Tulsa",
        "landingPage": "https://records.test/landing",
        "dcat": {
            "distribution": [{"accessURL": "https://records.test/distribution.csv"}]
        },
    }
    if field == "distribution":
        row["dcat"][field] = value
    else:
        if field == "slug":
            del row["landingPage"]
        row[field] = value
    result = DataGov(issuers, ["building"]).run(task(), fetcher({"results": [row]}))
    assert [candidate.url for candidate in result.candidates] == [expected]
    assert result.finder_report["status"] == "incomplete"
    [failure] = result.finder_report["failures"]
    assert failure["row_index"] == 0 and failure["field"] == field
    assert "secret" not in repr(result.finder_report) + repr(result.next_tasks)


def test_data_gov_dataset_without_urls_requires_review(issuers):
    result = DataGov(issuers, ["building"]).run(
        task(), fetcher({"results": [{"title": "Building permits"}]})
    )
    assert not result.candidates
    assert result.finder_report["status"] == "incomplete"
    [review] = result.next_tasks
    assert review.kind == "catalog_page_failure"


def test_data_gov_invalid_landing_preserves_usable_slug(issuers):
    row = {
        "title": "Building permits",
        "slug": "building-permits",
        "landingPage": "https://user:secret@records.test/private",
    }
    result = DataGov(issuers, ["building"]).run(task(), fetcher({"results": [row]}))
    assert [candidate.url for candidate in result.candidates] == [
        "https://catalog.data.gov/dataset/building-permits"
    ]
    assert result.finder_report["failures"] == [
        {
            "row_index": 0,
            "field": "landingPage",
            "reason": "Data.gov landing URL is invalid or nonpublic",
        }
    ]
    assert "secret" not in repr(result.finder_report) + repr(result.next_tasks)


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
