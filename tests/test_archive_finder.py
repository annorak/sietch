"""Common Crawl discovery uses reviewed publications and offline API shapes."""

import io
import json
from hashlib import sha256
from unittest.mock import Mock
from uuid import UUID

import pytest

from permits.core.models import Fetched, Outcome, Source, Task
from permits.core.source_registry import RegistryEntry
from permits.discovery.finders.archive import MAX_PAGES, ArchiveFinder
from permits.discovery.fingerprints import load_fingerprints
from permits.fetch.errors import BlockedError, GoneError, RateLimitedError
from permits.fetch.validators import ValidateNotFound, check_content_type

pytestmark = pytest.mark.finder_fixture("finder-common-crawl")
COLLECTION = "CC-MAIN-2026-43"
RULES = {
    "accela": {
        "url_pattern": r"^https://aca-prod\.accela\.invalid/[a-z0-9_-]+(?:[/#?]|$)"
    }
}
FETCH_ID = UUID("00000000-0000-0000-0000-000000000001")


@pytest.fixture
def entry():
    return RegistryEntry(
        issuer_id="test-city",
        platform="accela",
        url="https://aca-prod.accela.invalid/TESTCITY",
        config={},
        cells=[{"issuer_id": "test-city", "permit_type": "building"}],
    )


@pytest.fixture
def finder(entry):
    return ArchiveFinder([entry], RULES)


def task(entry, **params):
    return Mock(
        spec=Task,
        kind="index_publication",
        params={"publication": entry.model_dump(mode="json"), **params},
    )


def capture(url, **values):
    return {
        "url": url,
        "timestamp": "20261201000000",
        "status": "200",
        "mime": "text/html",
        **values,
    }


def fetcher(document, content_type="application/json"):
    body = document if isinstance(document, bytes) else json.dumps(document).encode()
    fetch = Mock()

    def get(url, *, params=None, validate=None, expected_content_type=None):
        check_content_type(content_type, expected_content_type)
        stream = io.BytesIO(body)
        if isinstance(validate, ValidateNotFound):
            validate.check(stream, 200, url)
        else:
            validate(stream)
        stream.seek(0)
        return Fetched(
            fetch_id=FETCH_ID,
            final_url=url,
            status_code=200,
            headers={},
            body=stream,
            sha256=sha256(body).hexdigest(),
            s3_key="raw/fixture",
        )

    fetch.get.side_effect = get
    return fetch


def collections(*identifiers):
    return [
        {
            "id": identifier,
            "cdx-api": f"https://index.commoncrawl.org/{identifier}-index",
        }
        for identifier in identifiers
    ]


def rows(*values):
    return b"\n".join(json.dumps(value).encode() for value in values) + b"\n"


def test_latest_two_collections_are_frozen_and_rediscovery_context_survives(
    finder, entry
):
    fetch = fetcher(collections("CC-MAIN-2026-38", "CC-MAIN-2025-51", COLLECTION))
    result = finder.run(task(entry, episode_id="fixture-episode"), fetch)
    assert result.outcome == Outcome.DONE
    assert not result.candidates
    assert [spec.params["collection"] for spec in result.next_tasks] == [
        COLLECTION,
        "CC-MAIN-2026-38",
    ]
    assert all(
        spec.params["episode_id"] == "fixture-episode" for spec in result.next_tasks
    )
    assert all(
        spec.params["publication"]["url"] == entry.url for spec in result.next_tasks
    )
    assert all(
        spec.host == finder.host and spec.kind == "index_publication"
        for spec in result.next_tasks
    )
    assert fetch.get.call_args.args == (finder.endpoint,)


@pytest.mark.parametrize(
    "document",
    [
        [],
        {},
        [{"id": COLLECTION}],
        collections(COLLECTION, COLLECTION),
        collections(COLLECTION, "../other"),
        [
            *collections(COLLECTION),
            {"id": "CC-MAIN-2026-38", "cdx-api": "https://untrusted.invalid/index"},
        ],
    ],
)
def test_invalid_collection_metadata_is_broken(finder, entry, document):
    result = finder.run(task(entry), fetcher(document))
    assert result.outcome == Outcome.BROKEN
    assert not result.next_tasks and not result.candidates


def test_count_uses_only_the_reviewed_publication_prefix(finder, entry):
    fetch = fetcher({"pages": 2, "pageSize": 1, "blocks": 2})
    result = finder.run(task(entry, collection=COLLECTION), fetch)
    assert result.outcome == Outcome.DONE
    assert fetch.get.call_args.kwargs["params"] == {
        "url": entry.url,
        "matchType": "prefix",
        "output": "json",
        "pageSize": 1,
        "showNumPages": "true",
    }
    (continuation,) = result.next_tasks
    assert continuation.params["collection"] == COLLECTION
    assert continuation.params["pages"] == 2 and continuation.params["page"] == 0


def test_zero_page_count_completes_empty(finder, entry):
    result = finder.run(
        task(entry, collection=COLLECTION),
        fetcher({"pages": 0, "pageSize": 1, "blocks": 0}),
    )
    assert result.outcome == Outcome.DONE
    assert not result.candidates and not result.next_tasks


@pytest.mark.parametrize(
    "document",
    [
        {"pages": True, "blocks": 1, "pageSize": 1},
        {"pages": -1, "blocks": 1, "pageSize": 1},
        {"pages": 1, "blocks": 1, "pageSize": 5},
        {"pages": 0, "blocks": 1, "pageSize": 1},
        {"pages": 0, "blocks": 0, "pageSize": 1, "error": "provider failure"},
        {"error": "No Captures found for: fixture"},
        [],
    ],
)
def test_invalid_count_never_becomes_empty_success(finder, entry, document):
    result = finder.run(task(entry, collection=COLLECTION), fetcher(document))
    assert result.outcome == Outcome.BROKEN


def test_capture_urls_and_reviewed_service_area_are_preserved(finder, entry):
    url = entry.url + "/BuildingPermits/issued.csv"
    first = capture(url, mime="text/csv")
    second = capture(url, timestamp="20261101000000", mime="text/csv")
    fetch = fetcher(rows(first, second))
    result = finder.run(task(entry, collection=COLLECTION, pages=2, page=0), fetch)
    assert result.outcome == Outcome.DONE
    (candidate,) = result.candidates
    assert candidate.url == url
    assert candidate.issuer_id == entry.issuer_id
    assert candidate.cells == []
    assert candidate.platform_guess is None and candidate.confidence is None
    evidence = candidate.config["discovery_evidence"]
    assert evidence["publication"] == entry.url
    assert evidence["capture"] == first
    assert evidence["capture_count"] == 2
    assert evidence["agency_code"] == "TESTCITY"
    assert evidence["fetch_id"] == str(FETCH_ID)
    assert url in candidate.evidence_urls
    (continuation,) = result.next_tasks
    assert continuation.params["page"] == 1 and continuation.params["pages"] == 2
    assert fetch.get.call_args.kwargs["params"]["page"] == 0


def test_review_only_vendor_link_uses_exact_cdx_query_and_preserves_fragment_attribution():
    publication_url = "https://portal.iworq.net/FORTMYERSBEACH/permits/600#record"
    capture_url = publication_url.split("#", 1)[0]
    entry = RegistryEntry(
        issuer_id="fort-myers-beach",
        platform="iworq",
        url=publication_url,
        config={},
        cells=[{"issuer_id": "fort-myers-beach", "permit_type": "building"}],
    )
    finder = ArchiveFinder([entry], load_fingerprints())
    fetch = fetcher(
        rows(
            capture(capture_url),
            capture(capture_url + "/documents/1", mime="application/pdf"),
        )
    )
    result = finder.run(task(entry, collection=COLLECTION, pages=1, page=0), fetch)
    assert result.outcome == Outcome.DONE
    assert fetch.get.call_args.args == (
        f"https://index.commoncrawl.org/{COLLECTION}-index",
    )
    assert fetch.get.call_args.kwargs["params"] == {
        "url": capture_url,
        "matchType": "exact",
        "output": "json",
        "pageSize": 1,
        "page": 0,
    }
    (candidate,) = result.candidates
    assert candidate.url == publication_url
    assert candidate.issuer_id == entry.issuer_id
    assert candidate.cells == [(entry.issuer_id, "building")]
    assert candidate.config["discovery_evidence"]["capture"]["url"] == capture_url
    assert result.finder_report["counts"]["outside_publication"] == 1


@pytest.mark.parametrize(
    "outside",
    [
        "https://aca-prod.accela.invalid/OTHER/permits",
        "https://aca-prod.accela.invalid/TESTCITY2/permits",
        "https://aca.accela.invalid/TESTCITY/permits",
        "https://aca-prod.accela.invalid.evil.invalid/TESTCITY/permits",
        "https://aca-prod.accela.invalid/TESTCITY/../OTHER/permits",
        "https://aca-prod.accela.invalid/TESTCITY/%2e%2e/OTHER/permits",
        "https://aca-prod.accela.invalid/TESTCITY%5c..%5cOTHER/permits",
        "https://aca-prod.accela.invalid:1234/TESTCITY/permits",
        "https://user:password@aca-prod.accela.invalid/TESTCITY/permits",
        "https://aca-prod.accela.invalid/TESTCITY/permits?token=secret",
    ],
)
def test_archive_rows_cannot_escape_the_reviewed_publication(finder, entry, outside):
    result = finder.run(
        task(entry, collection=COLLECTION, pages=1, page=0),
        fetcher(rows(capture(outside))),
    )
    assert result.outcome == Outcome.DONE
    assert not result.candidates and not result.next_tasks
    assert result.finder_report["counts"]["outside_publication"] == 1


def test_non_success_and_duplicate_captures_are_counted(finder, entry):
    url = entry.url + "/permits"
    result = finder.run(
        task(entry, collection=COLLECTION, pages=1, page=0),
        fetcher(
            rows(
                capture(url),
                capture(url),
                capture(url, status="404"),
                capture(url, status="-"),
            )
        ),
    )
    assert len(result.candidates) == 1
    assert result.finder_report["counts"] == {
        "observed": 4,
        "non_success_capture": 2,
        "outside_publication": 0,
        "not_permit_publication": 0,
        "duplicate_url": 1,
    }


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"\n",
        b"<html>unavailable</html>",
        b"[]\n",
        rows({"error": "No Captures found for: fixture"}),
        rows({"timestamp": "20261101000000", "status": "200"}),
        rows(
            capture(
                "https://aca-prod.accela.invalid/TESTCITY", timestamp="20260230000000"
            )
        ),
        rows(capture("https://aca-prod.accela.invalid/TESTCITY", timestamp="2026")),
        rows(capture("https://aca-prod.accela.invalid/TESTCITY", status=200)),
        rows(capture("https://aca-prod.accela.invalid/TESTCITY")) + b'{"url":',
    ],
)
def test_malformed_capture_pages_are_broken(finder, entry, body):
    result = finder.run(
        task(entry, collection=COLLECTION, pages=1, page=0), fetcher(body)
    )
    assert result.outcome == Outcome.BROKEN
    assert not result.candidates


@pytest.mark.parametrize(
    "phase",
    [{}, {"collection": COLLECTION}, {"collection": COLLECTION, "pages": 1, "page": 0}],
)
def test_uninspectable_404_remains_incomplete(finder, entry, phase):
    fetch = Mock()
    fetch.get.side_effect = GoneError("HTTP 404", status_code=404)
    result = finder.run(task(entry, **phase), fetch)
    assert result.outcome == Outcome.BROKEN
    assert "cannot prove no captures" in result.note
    assert not result.candidates


@pytest.mark.parametrize(
    ("error", "outcome"),
    [
        (RateLimitedError("slow down", 17), Outcome.RETRY),
        (BlockedError("CAPTCHA", "captcha"), Outcome.BLOCKED),
    ],
)
def test_provider_failures_use_finder_failure_policy(finder, entry, error, outcome):
    fetch = Mock()
    fetch.get.side_effect = error
    result = finder.run(task(entry, collection=COLLECTION), fetch)
    assert result.outcome == outcome


def test_safety_cap_retains_candidates_and_incomplete_outcome(finder, entry):
    result = finder.run(
        task(entry, collection=COLLECTION, pages=MAX_PAGES + 1, page=MAX_PAGES - 1),
        fetcher(rows(capture(entry.url + "/permits"))),
    )
    assert result.outcome == Outcome.CAPPED
    assert result.candidates and not result.next_tasks
    assert "incomplete" in result.note


def test_reviewed_query_context_cannot_expand_to_a_different_account(entry):
    entry = entry.model_copy(update={"url": entry.url + "?account=reviewed"})
    finder = ArchiveFinder([entry], RULES)
    result = finder.run(
        task(entry, collection=COLLECTION, pages=1, page=0),
        fetcher(rows(capture(entry.url.replace("reviewed", "other")))),
    )
    assert result.outcome == Outcome.DONE
    assert not result.candidates


def test_changed_queued_declaration_cannot_trigger_a_provider_lookup(finder, entry):
    changed = entry.model_copy(update={"url": entry.url + "?account=other"})
    fetch = Mock()
    result = finder.run(task(changed), fetch)
    assert result.outcome == Outcome.BROKEN
    fetch.get.assert_not_called()


@pytest.mark.parametrize(
    "params",
    [
        {"collection": "../other"},
        {"collection": COLLECTION, "pages": 1, "page": 1},
        {"collection": COLLECTION, "pages": True, "page": 0},
        {"collection": COLLECTION, "pages": 1, "page": -1},
    ],
)
def test_invalid_continuation_never_sends(finder, entry, params):
    fetch = Mock()
    result = finder.run(task(entry, **params), fetch)
    assert result.outcome == Outcome.BROKEN
    fetch.get.assert_not_called()


def test_unknown_issuer_request_does_not_invent_an_agency(finder):
    fetch = Mock()
    result = finder.run(
        Mock(spec=Task, kind="issuer_search", params={"issuer_id": "unknown"}), fetch
    )
    assert result.outcome == Outcome.DONE
    assert not result.candidates and not result.next_tasks
    fetch.get.assert_not_called()


def test_probe_checks_only_provider_metadata(finder):
    fetch = fetcher(collections(COLLECTION, "CC-MAIN-2026-38"))
    result = finder.probe("https://ignored.invalid", fetch)
    assert result.ok
    assert fetch.get.call_count == 1
    assert fetch.get.call_args.args == (finder.endpoint,)


def test_plan_contains_only_reviewed_publication(finder, entry):
    (planned,) = finder.plan(Mock(spec=Source))
    assert planned.params == {"publication": entry.model_dump(mode="json")}


def matching_scores():
    from finder_matching import score_labels

    publications = [
        ("springfield-city", "accela", "https://aca.example.invalid/SPRINGFIELD"),
        (
            "springfield-county",
            "accela",
            "https://aca.example.invalid/SPRINGFIELDCOUNTY",
        ),
        ("lake-city", "opengov", "https://lake-city.example.invalid/public/permits"),
        (
            "lake-county",
            "energov",
            "https://lake-county.example.invalid/apps/selfservice",
        ),
    ]
    rules = {
        "accela": {"url_pattern": r"^https?://aca\.example\.invalid/[A-Z]+(?:/|$)"},
        "opengov": {
            "url_pattern": r"^https?://lake-city\.example\.invalid/public/permits(?:/|$)"
        },
        "energov": {
            "url_pattern": r"^https?://lake-county\.example\.invalid/apps/selfservice(?:/|$)"
        },
    }
    expected = {"issuer": set(), "platform": set()}
    predicted = {"issuer": set(), "platform": set()}
    identifiers = set()
    for publisher, platform, url in publications:
        entry = RegistryEntry(
            issuer_id=publisher,
            platform=platform,
            url=url,
            config={},
            cells=[{"issuer_id": publisher, "permit_type": "building"}],
        )
        finder = ArchiveFinder([entry], rules)
        labeled = [
            ("root", url, "200", True),
            ("trailing-slash", url + "/permits/", "200", True),
            ("report", url + "/building-permits/issued.csv", "200", True),
            ("query", url + "?module=Building", "200", False),
            (
                "http",
                url.replace("https://", "http://") + "/building-permits",
                "200",
                True,
            ),
            ("sibling-prefix", url + "OTHER/permits", "200", False),
            (
                "different-host",
                url.replace(".example.invalid", ".other.invalid"),
                "200",
                False,
            ),
            (
                "suffix-host",
                url.replace(".example.invalid", ".example.invalid.evil.invalid"),
                "200",
                False,
            ),
            ("parent-path", url.rsplit("/", 1)[0] + "/other", "200", False),
            ("parent-traversal", url + "/../other", "200", False),
            ("encoded-traversal", url + "/%2e%2e/other", "200", False),
            (
                "credential",
                url.replace("https://", "https://fake:password@"),
                "200",
                False,
            ),
            ("private-key", url + "/reports?api_key=fake", "200", False),
            ("redirect", url + "/redirect", "302", False),
            ("missing", url + "/missing", "404", False),
            ("revisit", url + "/revisit", "-", False),
        ]
        for label, archived, status, accepted in labeled:
            hit = f"{publisher}-{label}"
            identifiers.add(hit)
            result = finder.run(
                task(entry, collection=COLLECTION, pages=1, page=0),
                fetcher(
                    rows(
                        capture(
                            archived,
                            status=status,
                            publisher="Unrelated County",
                            mime="text/csv" if label == "report" else "text/html",
                        )
                    )
                ),
            )
            assert result.outcome == Outcome.DONE, result.note
            if accepted:
                expected["issuer"].add((hit, publisher))
                if label == "root":
                    expected["platform"].add((hit, platform))
            for candidate in result.candidates:
                if candidate.issuer_id is not None:
                    predicted["issuer"].add((hit, candidate.issuer_id))
                if candidate.platform_guess is not None:
                    predicted["platform"].add((hit, candidate.platform_guess))
    return score_labels(ArchiveFinder.platform, identifiers, expected, predicted)


def test_labeled_archive_hits(record_property):
    record_property("matching", matching_scores())


def test_historical_collection_ids_do_not_break_current_selection(finder, entry):
    result = finder.run(
        task(entry),
        fetcher(
            collections(
                "CC-MAIN-2012",
                "CC-MAIN-2009-2010",
                "CC-MAIN-2008-2009",
                "CC-MAIN-2026-38",
                COLLECTION,
            )
        ),
    )
    assert result.outcome == Outcome.DONE
    assert [spec.params["collection"] for spec in result.next_tasks] == [
        COLLECTION,
        "CC-MAIN-2026-38",
    ]


@pytest.mark.parametrize(
    ("path", "mime"),
    [
        ("/assets/permits.js", "application/javascript"),
        ("/permits/logo.png", "image/png"),
        ("/permits/login", "text/html"),
        ("/permits/help", "text/html"),
        ("/permits/admin/reports.csv", "text/csv"),
        ("/reports/logo.pdf", "application/pdf"),
        ("/building-permits.csv", "text/html"),
        ("/building-permits.csv?sessionid=fake", "text/csv"),
        ("/building-permits.csv?id=123", "text/csv"),
        ("/building-permits.csv", ""),
    ],
)
def test_assets_auth_and_dynamic_urls_are_not_permit_candidates(
    finder, entry, path, mime
):
    result = finder.run(
        task(entry, collection=COLLECTION, pages=1, page=0),
        fetcher(rows(capture(entry.url + path, mime=mime))),
    )
    assert result.outcome == Outcome.DONE
    assert not result.candidates
    assert result.finder_report["counts"]["not_permit_publication"] == 1


def test_changed_target_drops_selectors_and_unreviewed_scope(finder, entry):
    entry.config = {"reviewed": True, "link_selector": "a.old-listing"}
    url = entry.url + "/building-permits.pdf"
    source = capture(url, mime="application/pdf", arbitrary="x" * 10_000)
    result = finder.run(
        task(entry, collection=COLLECTION, pages=1, page=0), fetcher(rows(source))
    )
    (candidate,) = result.candidates
    assert set(candidate.config) == {"discovery_evidence"}
    assert candidate.cells == [] and candidate.confidence is None
    assert candidate.platform_guess is None
    evidence = candidate.config["discovery_evidence"]
    assert evidence["capture"] == {
        key: source[key] for key in ("url", "timestamp", "status", "mime")
    }
    assert evidence["fetch_id"] == str(FETCH_ID)


def test_identical_publication_keeps_its_reviewed_configuration(finder, entry):
    entry.config = {"reviewed": True, "link_selector": "a.reviewed-listing"}
    result = finder.run(
        task(entry, collection=COLLECTION, pages=1, page=0),
        fetcher(rows(capture(entry.url, mime="text/html"))),
    )
    (candidate,) = result.candidates
    assert candidate.config["reviewed"] is True
    assert candidate.config["link_selector"] == "a.reviewed-listing"
    assert candidate.cells == [("test-city", "building")]
    assert candidate.confidence == 1.0 and candidate.platform_guess == "accela"


@pytest.mark.parametrize(
    "content_type", ["application/json", "application/x-ndjson", "text/x-ndjson"]
)
def test_count_and_capture_accept_provider_json_media_types(
    finder, entry, content_type
):
    counted = finder.run(
        task(entry, collection=COLLECTION),
        fetcher({"pages": 1, "blocks": 1, "pageSize": 1}, content_type),
    )
    assert counted.outcome == Outcome.DONE and counted.next_tasks
    result = finder.run(
        task(entry, collection=COLLECTION, pages=1, page=0),
        fetcher(rows(capture(entry.url)), content_type),
    )
    assert result.outcome == Outcome.DONE and result.candidates
