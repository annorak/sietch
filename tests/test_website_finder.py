"""Offline official-site crawl fixtures and bounded recovery behavior."""

import asyncio
import io
import socket
from hashlib import sha256
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
import respx
from robots_cache import mock_robots_hosts

from permits.cli.planning import get_source
from permits.core.discovery import FinderBudgetExceeded
from permits.core.models import Candidate, Fetched, Outcome, Params, Source, Task
from permits.db.queue import Queue
from permits.discovery.finders.website import MAX_PAGES, WebsiteCrawlFinder
from permits.discovery.fingerprints import load_fingerprints
from permits.discovery.issuers import Issuer
from permits.fetch.errors import BlockedError, GoneError, ShapeError, TemporaryError
from permits.fetch.fetcher import open_fetcher
from permits.storage.raw import RawObject, RawStore
from permits.storage.staging import Staging

PLATFORM = "finder-website-crawl"
HOMEPAGE = "https://city.example.test/"
PORTAL = "https://tenant.vendor.test/portal?view=search#permits"
RULES: Params = {
    "energov": {"url_pattern": r"^https://tenant\.vendor\.test/portal(?:[/?#]|$)"},
    "pdf_listing": {"permit_pdf_links": True},
    "html_table": {"page_markers": ["<th>Permit number</th>", "<th>Permit ID</th>"]},
}
pytestmark = pytest.mark.finder_fixture(PLATFORM)
pytest_plugins = ("test_migrations",)


def issuer(
    identifier="city", name="City of Example", website=HOMEPAGE, kind="municipality"
):
    return Issuer(
        issuer_id=identifier,
        name=name,
        website=website,
        kind=kind,
        level="local",
        state_code="OK",
        seed_source="fixture",
    )


def finder(issuers=None):
    return WebsiteCrawlFinder(issuers or [issuer()], ["building", "electrical"], RULES)


def test_failures_at_ten_websites_leave_the_next_issuer_runnable(db):
    sites = [
        issuer(f"city-{i}", f"City {i}", f"https://city-{i}.example.test/")
        for i in range(11)
    ]
    worker = finder(sites)
    db.execute(
        "INSERT INTO sources(source_id,platform,config) VALUES (%s,%s,'{}')",
        (PLATFORM, PLATFORM),
    )
    db.commit()
    db.autocommit = True
    queue = Queue(db, max_claim_seconds=600)
    source = get_source(db, PLATFORM)
    queue.enqueue(source, worker.plan(source), finder_run_id=uuid4())
    fetch = fetcher(
        {
            site.website: BlockedError("Issuer disallows crawling", "robots")
            for site in sites
        }
    )
    task_ids = db.execute(
        "SELECT task_id FROM tasks WHERE source_id=%s ORDER BY task_id", (PLATFORM,)
    ).fetchall()
    for (task_id,) in task_ids[:-1]:
        claimed = queue.claim("discovery", "fixture", task_id=task_id)
        result = worker.run(claimed, fetch)
        assert result.outcome == Outcome.BLOCKED
        assert queue.finish(claimed, result)
    assert db.execute(
        "SELECT status FROM sources WHERE source_id=%s", (PLATFORM,)
    ).fetchone() == ("active",)
    assert db.execute(
        "SELECT count(*) FROM tasks WHERE source_id=%s AND status='dead' "
        "AND finder_report->>'status'='incomplete'",
        (PLATFORM,),
    ).fetchone() == (10,)
    assert queue.claim("discovery", "fixture", task_id=task_ids[-1][0]) is not None


def task(params=None, *, attempts=1, max_attempts=3):
    return Mock(
        spec=Task,
        kind="issuer_search",
        params=params or {"issuer_id": "city"},
        host="city.example.test",
        attempts=attempts,
        max_attempts=max_attempts,
    )


def fetcher(pages, *, redirects=None):
    fetch = Mock()
    fetch.responses = []

    def get(url, *, validate, expected_content_type):
        document = pages[url]
        if isinstance(document, Exception):
            raise document
        body = document.encode() if isinstance(document, str) else document
        stream = io.BytesIO(body)
        validate(stream)
        stream.seek(0)
        digest = sha256(body).hexdigest()
        response = Fetched(
            fetch_id=uuid4(),
            final_url=(redirects or {}).get(url, url),
            status_code=200,
            headers={"content-type": "text/html"},
            body=stream,
            sha256=digest,
            s3_key=f"raw/sha256/{digest[:2]}/{digest}",
        )
        fetch.responses.append(response)
        return response

    fetch.get.side_effect = get
    return fetch


def run_crawl(worker, fetch, params=None):
    results = []
    result = worker.run(task(params), fetch)
    results.append(result)
    while result.next_tasks:
        assert len(result.next_tasks) == 1
        spec = result.next_tasks[0]
        assert spec.host == "city.example.test"
        assert spec.scope == "item" and spec.lane == "discovery"
        result = worker.run(task(spec.params), fetch)
        results.append(result)
    return results


def test_plan_uses_one_actual_host_per_issuer_with_a_homepage():
    worker = finder(
        [
            issuer(),
            issuer(
                "county", "Example County", "https://county.example.test/", "county"
            ),
            issuer("missing", website=None),
        ]
    )
    roots = worker.plan(Mock(spec=Source))
    assert [(root.params, root.host) for root in roots] == [
        ({"issuer_id": "city"}, "city.example.test"),
        ({"issuer_id": "county"}, "county.example.test"),
    ]
    assert all(root.scope == "item" and root.lane == "discovery" for root in roots)
    assert worker.host == "localhost"
    assert worker.issuer_host("missing") == "localhost"


@pytest.mark.parametrize(
    "website", ["not-a-url", "http://localhost/permits", "http://127.0.0.1/permits"]
)
def test_national_plan_retains_invalid_supplied_homepage_for_local_validation(website):
    worker = finder([issuer(website=website)])
    (root,) = worker.plan(Mock(spec=Source))
    assert root.host == "localhost"
    fetch = Mock()
    result = worker.run(task(root.params), fetch)
    assert result.outcome is Outcome.BROKEN
    assert "homepage is not a public HTTP URL" in result.note
    fetch.get.assert_not_called()


def test_official_link_discovers_etrakit():
    portal = "https://pine-trk.aspgov.com/eTRAKiT/Search/permit.aspx"
    worker = WebsiteCrawlFinder([issuer()], ["building"], load_fingerprints())
    fetch = fetcher(
        {
            HOMEPAGE: f'<h1>Building permits</h1><a href="{portal}">Search building permits</a>'
        }
    )
    result = worker.run(task(), fetch)
    assert [(item.url, item.platform_guess) for item in result.candidates] == [
        (portal, "etrakit")
    ]


@pytest.mark.parametrize(
    ("portal", "platform"),
    [
        (
            "https://panamacitybeach.portal.iworq.net/PANAMACITYBEACH/permits/602",
            "iworq",
        ),
        (
            "https://www.citizenserve.com/Portal/PortalController?Action=showPortalReports&installationID=363",
            "citizenserve",
        ),
        (
            "https://www.mgoconnect.org/cp/advanced-reporting/228/178?report=General+Permit+Search",
            "mygovernmentonline",
        ),
        ("https://bsaonline.com/Home/MunicipalityHome?uid=804", "bsaonline"),
    ],
)
def test_official_issuer_link_records_review_only_vendor_without_fetching_it(
    portal, platform
):
    worker = WebsiteCrawlFinder([issuer()], ["building"], load_fingerprints())
    fetch = fetcher(
        {
            HOMEPAGE: f'<h1>Building permits</h1><a href="{portal}">Search building permits</a>'
        }
    )
    result = worker.run(task(), fetch)
    assert [
        (candidate.url, candidate.platform_guess) for candidate in result.candidates
    ] == [(portal, platform)]
    assert fetch.get.call_count == 1
    assert fetch.get.call_args.args == (HOMEPAGE,)


def test_official_two_level_link_retains_exact_portal_and_page_provenance():
    fetch = fetcher(
        {
            HOMEPAGE: '<html><title>City of Example</title><a href="/departments/building">Building department</a></html>',
            HOMEPAGE
            + "departments/building": '<html><h1>Building permits</h1><a href="/permit-records">Search permit records</a></html>',
            HOMEPAGE
            + "permit-records": f'<html><h1>Building permit records</h1><a href="{PORTAL}">Search building permit records</a><a href="{PORTAL}">Search building permits</a><a href="/login">Staff login</a></html>',
        }
    )
    results = run_crawl(
        finder(), fetch, {"issuer_id": "city", "rediscovery_id": "episode"}
    )
    assert all(result.outcome is Outcome.DONE for result in results)
    (candidate,) = results[-1].candidates
    assert candidate.url == PORTAL and candidate.platform_guess == "energov"
    assert candidate.issuer_id == "city" and candidate.cells == [("city", "building")]
    assert candidate.confidence == 0.9
    evidence = candidate.config["discovery_evidence"]
    assert evidence["fetch_id"] == str(fetch.responses[-1].fetch_id)
    assert evidence["referring_url"] == HOMEPAGE + "departments/building"
    assert evidence["page_url"] == HOMEPAGE + "permit-records"
    assert evidence["sha256"] == fetch.responses[-1].sha256
    assert evidence["s3_key"] == fetch.responses[-1].s3_key
    assert results[0].next_tasks[0].params["rediscovery_id"] == "episode"
    report = results[-1].finder_report
    assert report["status"] == "complete"
    assert report["crawl"]["skipped"] == {"duplicate_candidate": 1, "access_link": 1}
    assert len(report["crawl"]["visited"]) == 3
    assert fetch.get.call_count == 3


@pytest.mark.parametrize(
    "types", [("building", "electrical"), ("electrical", "building")]
)
def test_repeated_portal_on_one_page_merges_proposed_types(types):
    fetch = fetcher(
        {
            HOMEPAGE: "<html><title>City of Example</title>"
            + "".join(f'<a href="{PORTAL}">{kind} permits</a>' for kind in types)
            + "</html>"
        }
    )
    result = finder().run(task(), fetch)
    (candidate,) = result.candidates
    assert candidate.cells == [("city", "building"), ("city", "electrical")]
    assert all(
        f"{kind} permits" in candidate.config["discovery_evidence"]["title"]
        for kind in types
    )
    (observation,) = result.finder_report["page"]["observations"]
    assert observation["url"] == PORTAL
    assert observation["permit_types"] == ["building", "electrical"]
    assert result.finder_report["crawl"]["skipped"] == {"duplicate_candidate": 1}


def test_later_portal_observation_retains_types_without_delaying_first_candidate():
    fetch = fetcher(
        {
            HOMEPAGE: '<html><a href="/permit-a">Permit records</a><a href="/permit-b">Permit records</a><a href="/permit-c">Permit records</a></html>',
            HOMEPAGE
            + "permit-a": f'<html><h1>Building permits</h1><a href="{PORTAL}">Search records</a></html>',
            HOMEPAGE
            + "permit-b": f'<html><h1>Electrical permits</h1><a href="{PORTAL}">Search records</a></html>',
            HOMEPAGE + "permit-c": GoneError("missing"),
        }
    )
    results = run_crawl(finder(), fetch)
    assert results[1].candidates[0].cells == [("city", "building")]
    assert results[1].finder_report["crawl"]["candidate_types"][PORTAL] == ["building"]
    assert results[1].next_tasks
    assert len(results[2].candidates) == 1
    assert results[2].candidates[0].cells == [("city", "electrical")]
    assert results[2].finder_report["crawl"]["candidate_types"][PORTAL] == [
        "building",
        "electrical",
    ]
    for index, kind in [(1, "building"), (2, "electrical")]:
        page = results[index].finder_report["page"]
        (observation,) = page["observations"]
        assert observation["url"] == PORTAL
        assert observation["permit_types"] == [kind]
        assert page["page_url"] == HOMEPAGE + f"permit-{'a' if index == 1 else 'b'}"
        assert page["referring_url"] == HOMEPAGE
        assert page["fetch_id"] == str(fetch.responses[index].fetch_id)
    assert results[-1].outcome is Outcome.BROKEN
    assert results[-1].finder_report["crawl"]["referrers"][PORTAL] == [
        HOMEPAGE + "permit-a",
        HOMEPAGE + "permit-b",
    ]


def test_legacy_crawl_state_records_only_its_first_new_type():
    legacy_state = {
        "homepage": HOMEPAGE,
        "frontier": [
            {
                "url": HOMEPAGE + "permit-b",
                "depth": 1,
                "referrer": HOMEPAGE,
                "context": "",
            }
        ],
        "visited": [HOMEPAGE, HOMEPAGE + "permit-a"],
        "candidates": [PORTAL],
    }
    fetch = fetcher(
        {
            HOMEPAGE
            + "permit-b": f'<html><h1>Electrical permits</h1><a href="{PORTAL}">Search records</a></html>'
        }
    )

    result = finder().run(task({"issuer_id": "city", "crawl": legacy_state}), fetch)

    assert [candidate.cells for candidate in result.candidates] == [
        [("city", "electrical")]
    ]
    assert result.finder_report["crawl"]["candidate_types"] == {PORTAL: ["electrical"]}


def test_repeated_candidate_respects_issuer_search_target():
    worker = finder()
    worker._candidate = Mock(
        return_value=Candidate(
            url=PORTAL,
            finder=PLATFORM,
            issuer_id="another-city",
            platform_guess="energov",
            confidence=0.9,
            cells=[("another-city", "electrical")],
        )
    )
    state = {
        "homepage": HOMEPAGE,
        "frontier": [
            {
                "url": HOMEPAGE + "permit-b",
                "depth": 1,
                "referrer": HOMEPAGE,
                "context": "",
            }
        ],
        "visited": [HOMEPAGE, HOMEPAGE + "permit-a"],
        "candidates": [PORTAL],
        "candidate_types": {PORTAL: ["building"]},
    }
    fetch = fetcher(
        {
            HOMEPAGE
            + "permit-b": f'<html><h1>Electrical permits</h1><a href="{PORTAL}">Search records</a></html>'
        }
    )

    result = worker.run(task({"issuer_id": "city", "crawl": state}), fetch)

    assert result.candidates == []
    assert result.finder_report["crawl"]["candidate_types"][PORTAL] == ["building"]
    assert result.finder_report["crawl"]["skipped"] == {"mismatched_issuer": 1}


@pytest.mark.parametrize(
    "platform,body",
    [
        (
            "pdf_listing",
            "<h1>Building permits issued</h1>"
            + "".join(
                f'<a href="{n}.pdf">Building permits report {n}</a>' for n in range(3)
            ),
        ),
        (
            "html_table",
            "<h1>Building permit records</h1><table><tr><th>Permit number</th><th>Issue date</th></tr><tr><td>B-1</td><td>2020-01-01</td></tr></table>",
        ),
    ],
)
def test_pdf_and_table_pages_become_candidates_without_downloading_records(
    platform, body
):
    fetch = fetcher({HOMEPAGE: "<html>" + body + "</html>"})
    result = finder().run(task(), fetch)
    (candidate,) = result.candidates
    assert candidate.platform_guess == platform and candidate.url == HOMEPAGE
    assert candidate.cells == [("city", "building")]
    assert candidate.evidence_urls == [HOMEPAGE]
    assert fetch.get.call_count == 1
    if platform == "pdf_listing":
        assert candidate.config["discovery_evidence"]["report_urls"] == [
            HOMEPAGE + f"{number}.pdf" for number in range(3)
        ]


@pytest.mark.parametrize(
    "body",
    [
        '<h1>Building permits</h1><a href="one.pdf">Building permits report</a><a href="one.pdf#again">Building permits report</a><a href="one.pdf">Building permits report</a>',
        "<h1>Building permit records</h1><th>Permit number</th><p>No record table</p>",
        "<h1>Building permit records</h1><table><tr><th>Permit number</th></tr></table>",
        "<h1>Building permit records</h1><table><tr><th>Permit number</th></tr><tr><td>No records found</td></tr></table>",
        '<h1>Building permit search</h1><a href="https://search.example.test/?q=building+permits">Search building permits on the web</a>',
        '<h1>City news</h1><a href="https://tenant.vendor.test/portal">Events calendar</a>',
    ],
)
def test_duplicate_pdfs_spoofed_tables_and_search_only_links_are_not_candidates(body):
    result = finder().run(task(), fetcher({HOMEPAGE: "<html>" + body + "</html>"}))
    assert result.candidates == []


def test_root_robots_denial_keeps_blocked_reason():
    result = finder().run(
        task(), fetcher({HOMEPAGE: BlockedError("robots.txt disallows /", "robots")})
    )
    assert result.outcome is Outcome.BLOCKED
    assert "robots" in result.note


@pytest.mark.parametrize(
    "body,kind",
    [
        ("<html>Sign in to continue</html>", "login_required"),
        ("<html>Please verify you are human</html>", "captcha"),
        (
            '<html><table><tr><td>Sign in</td><td><input type="password"></td></tr></table></html>',
            "login_required",
        ),
        (
            '<html><div class="g-recaptcha"></div><p>Permit records</p></html>',
            "captcha",
        ),
    ],
)
def test_text_only_access_barriers_cannot_complete_the_crawl(body, kind):
    result = finder().run(task(), fetcher({HOMEPAGE: body}))
    assert result.outcome is Outcome.BLOCKED
    assert kind in result.note


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/permits",
        "http://[::1]/permits",
        "http://169.254.169.254/permits",
        "http://10.0.0.1/permits",
        "http://localhost/permits",
        "http://intranet/permits",
    ],
)
def test_nonpublic_literal_targets_are_counted_without_following(url):
    fetch = fetcher(
        {HOMEPAGE: f'<html><a href="{url}">Building permit records</a></html>'}
    )
    result = finder().run(task(), fetch)
    assert result.candidates == [] and result.next_tasks == []
    assert result.finder_report["crawl"]["skipped"] == {"nonpublic_url": 1}
    assert fetch.get.call_count == 1


def test_large_frontier_is_ranked_bounded_and_omissions_retain_raw_page():
    body = (
        "<html>"
        + "".join(
            f'<a href="/building-{number:04}">Building department {number}</a>'
            for number in range(2000)
        )
        + '<a href="/permit-records">Search building permit records</a></html>'
    )
    fetch = fetcher({HOMEPAGE: body})
    result = finder().run(task(), fetch)
    state = result.finder_report["crawl"]
    assert len(state["frontier"]) == MAX_PAGES - 1
    assert len(state["referrers"]) == MAX_PAGES - 1
    assert state["frontier"][0]["url"] == HOMEPAGE + "permit-records"
    assert state["skipped"]["page_limit"] == 1952
    assert result.finder_report["page"]["fetch_id"] == str(fetch.responses[0].fetch_id)


def test_forms_budget_documents_and_unrelated_external_links_do_not_become_records():
    body = (
        "<html><h1>Building permit applications</h1>"
        + "".join(
            f'<a href="{n}.pdf">Building permit application form {n}</a>'
            for n in range(3)
        )
        + '<a href="https://other.test/budget.pdf">Annual budget report</a><a href="javascript:alert(1)">Building permits</a><a href="mailto:permits@example.test">Email permits</a></html>'
    )
    result = finder().run(task(), fetcher({HOMEPAGE: body}))
    assert result.candidates == [] and result.next_tasks == []
    assert result.finder_report["crawl"]["skipped"]["document_link"] == 3
    assert result.finder_report["crawl"]["skipped"]["nonpublic_url"] == 2


def test_cycles_fragments_referrers_and_scoring_survive_sequential_tasks():
    fetch = fetcher(
        {
            HOMEPAGE: '<html><h1>City of Example</h1><a href="/building">Building department</a><a href="/permits">Search building permit records</a><a href="/permits#again">Permit records duplicate</a><a href="#home">Building home</a></html>',
            HOMEPAGE
            + "permits": '<html><h1>Building permits</h1><a href="/building">Building department</a></html>',
            HOMEPAGE
            + "building": '<html><h1>Building department</h1><a href="/permits">Permit records</a></html>',
        }
    )
    results = run_crawl(finder(), fetch)
    assert [call.args[0] for call in fetch.get.call_args_list] == [
        HOMEPAGE,
        HOMEPAGE + "permits",
        HOMEPAGE + "building",
    ]
    final = results[-1].finder_report["crawl"]
    assert final["referrers"][HOMEPAGE + "building"] == [HOMEPAGE, HOMEPAGE + "permits"]
    assert final["skipped"]["duplicate_page"] == 4


def test_depth_truncation_is_capped_and_keeps_the_unfetched_lead():
    fetch = fetcher(
        {
            HOMEPAGE: '<html><a href="/building">Building department</a></html>',
            HOMEPAGE
            + "building": '<html><a href="/permits">Building permits</a></html>',
            HOMEPAGE
            + "permits": '<html><a href="/archive">Building permit records archive</a></html>',
        }
    )
    results = run_crawl(finder(), fetch)
    assert results[-1].outcome is Outcome.CAPPED
    assert results[-1].finder_report["crawl"]["skipped"]["depth_limit"] == 1
    assert results[-1].candidates == []
    assert fetch.get.call_count == 3


def test_fifty_page_cap_includes_home_and_keeps_frontier_and_last_candidate():
    pages = {
        HOMEPAGE: "<html>"
        + "".join(
            f'<a href="/permit-records-{n:02}">Building permit records {n}</a>'
            for n in range(MAX_PAGES + 5)
        )
        + "</html>"
    }
    pages.update(
        {
            HOMEPAGE
            + f"permit-records-{n:02}": f'<html><h1>Building permits</h1><a href="{PORTAL}#{n}">Search building permits</a></html>'
            for n in range(MAX_PAGES + 5)
        }
    )
    fetch = fetcher(pages)
    results = run_crawl(finder(), fetch)
    final = results[-1]
    assert final.outcome is Outcome.CAPPED and final.candidates
    assert len(final.finder_report["crawl"]["visited"]) == MAX_PAGES
    assert final.finder_report["crawl"]["frontier"] == []
    assert final.finder_report["crawl"]["skipped"]["page_limit"] == 6
    assert fetch.get.call_count == MAX_PAGES


@pytest.mark.parametrize(
    "failure",
    [
        GoneError("missing"),
        BlockedError("disallowed", "robots"),
        ShapeError("broken HTML"),
    ],
)
def test_a_failed_page_is_recorded_and_remaining_pages_continue(failure):
    fetch = fetcher(
        {
            HOMEPAGE: '<html><a href="/permit-a">Building permit records</a><a href="/permit-b">Building permit reports</a></html>',
            HOMEPAGE + "permit-a": failure,
            HOMEPAGE
            + "permit-b": f'<html><a href="{PORTAL}">Search building permits</a></html>',
        }
    )
    results = run_crawl(finder(), fetch)
    assert results[1].outcome is Outcome.SPLIT
    assert results[-1].outcome is (
        Outcome.BLOCKED if isinstance(failure, BlockedError) else Outcome.BROKEN
    )
    assert results[-1].candidates[0].url == PORTAL
    assert (
        results[-1].finder_report["crawl"]["failures"][0]["url"]
        == HOMEPAGE + "permit-a"
    )


def test_temporary_failure_retries_then_retains_an_exhausted_failure():
    worker = finder()
    fetch = fetcher({HOMEPAGE: TemporaryError("busy", 15)})
    retry = worker.run(task(), fetch)
    assert retry.outcome is Outcome.RETRY and retry.retry_after_s == 15
    exhausted = worker.run(task(attempts=3), fetch)
    assert exhausted.outcome is Outcome.BROKEN
    assert exhausted.finder_report["crawl"]["failures"][0]["kind"] == "retry_exhausted"


def test_spending_cap_keeps_current_frontier_unvisited():
    result = finder().run(
        task(), fetcher({HOMEPAGE: FinderBudgetExceeded("request cap")})
    )
    assert result.outcome is Outcome.CAPPED and result.next_tasks == []
    assert result.finder_report["crawl"]["visited"] == []
    assert result.finder_report["crawl"]["frontier"][0]["url"] == HOMEPAGE


def test_missing_homepage_has_explicit_skip_and_no_requests():
    fetch = Mock()
    result = finder([issuer(website=None)]).run(task(), fetch)
    assert result.outcome is Outcome.DONE
    assert result.finder_report == {
        "issuer_id": "city",
        "status": "skipped",
        "reason": "missing_homepage",
    }
    fetch.get.assert_not_called()


def test_official_redirect_to_vendor_is_a_lead_without_crawling_vendor_links():
    fetch = fetcher(
        {
            HOMEPAGE: '<html><h1>Building permits</h1><a href="/permit-history">Building permit records</a></html>'
        },
        redirects={HOMEPAGE: PORTAL},
    )
    result = finder().run(task(), fetch)
    assert result.candidates[0].url == PORTAL and result.next_tasks == []
    assert result.finder_report["crawl"]["skipped"] == {"external_redirect": 1}


def test_malformed_link_does_not_hide_a_valid_vendor_lead():
    body = f'<html><h1>Building permits</h1><a href="http://[">Invalid building permits</a><a href="{PORTAL}">Search building permits</a></html>'
    result = finder().run(task(), fetcher({HOMEPAGE: body}))
    assert result.outcome is Outcome.DONE
    assert result.candidates[0].url == PORTAL
    assert result.finder_report["crawl"]["skipped"] == {"invalid_url": 1}


def test_ambiguous_record_platform_keeps_lead_for_review():
    body = (
        "<html><h1>Building permits issued</h1><table><tr><th>Permit number</th></tr><tr><td>B1</td></tr></table>"
        + "".join(f'<a href="{n}.pdf">Building permit report {n}</a>' for n in range(3))
        + "</html>"
    )
    result = finder().run(task(), fetcher({HOMEPAGE: body}))
    (candidate,) = result.candidates
    assert candidate.platform_guess is None and candidate.confidence == 0.7
    assert candidate.config["discovery_evidence"]["platform_matches"] == [
        "pdf_listing",
        "html_table",
    ]


def matching_scores() -> str:
    from finder_matching import score_labels

    expected: dict[str, set[tuple[str, str]]] = {
        "issuer": set(),
        "platform": set(),
        "permit_type": set(),
    }
    predicted: dict[str, set[tuple[str, str]]] = {
        "issuer": set(),
        "platform": set(),
        "permit_type": set(),
    }
    ids: set[str] = set()
    for number in range(12):
        identifier = f"issuer-{number}"
        name = f"Example {number} County" if number % 2 else f"City of Example {number}"
        kind = "county" if number % 2 else "municipality"
        homepage = f"https://issuer-{number}.example.test/"
        worker = finder([issuer(identifier, name, homepage, kind)])
        cases = {
            "vendor": (
                f'<h1>{name}</h1><a href="{PORTAL}">Search building permit records</a>',
                {(identifier, "building")},
            ),
            "electrical-table": (
                f"<h1>{name} electrical permit records</h1><table><tr><th>Permit number</th></tr><tr><td>E1</td></tr></table>",
                {(identifier, "electrical")},
            ),
            "permit-pdfs": (
                f"<h1>{name} building permits issued</h1>"
                + "".join(
                    f'<a href="{n}.pdf">Building permit report {n}</a>'
                    for n in range(3)
                ),
                {(identifier, "building")},
            ),
            "budget-pdfs": (
                f"<h1>{name} budget reports</h1>"
                + "".join(f'<a href="{n}.pdf">Budget report {n}</a>' for n in range(3)),
                set(),
            ),
            "application-pdfs": (
                f"<h1>{name} building permits</h1>"
                + "".join(
                    f'<a href="{n}.pdf">Building permit application form {n}</a>'
                    for n in range(3)
                ),
                set(),
            ),
            "ambiguous-link": (
                f'<h1>{name}</h1><a href="{PORTAL}">Permit portal</a>',
                set(),
            ),
        }
        for label, (body, cells) in cases.items():
            case_id = f"{identifier}-{label}"
            ids.add(case_id)
            platforms = {
                "vendor": "energov",
                "electrical-table": "html_table",
                "permit-pdfs": "pdf_listing",
                "ambiguous-link": "energov",
            }
            if label in platforms:
                expected["issuer"].add((case_id, identifier))
                expected["platform"].add((case_id, platforms[label]))
            expected["permit_type"].update((case_id, code) for _, code in cells)
            result = worker.run(
                task({"issuer_id": identifier}),
                fetcher({homepage: "<html>" + body + "</html>"}),
            )
            assert result.outcome is Outcome.DONE
            for candidate in result.candidates:
                if candidate.issuer_id is not None:
                    predicted["issuer"].add((case_id, candidate.issuer_id))
                if candidate.platform_guess is not None:
                    predicted["platform"].add((case_id, candidate.platform_guess))
                predicted["permit_type"].update(
                    (case_id, code) for _, code in candidate.cells
                )
    return score_labels(PLATFORM, ids, expected, predicted)


def test_matching_precision_and_recall(record_property):
    scores = matching_scores()
    record_property("matching", scores)
    assert "72 labeled hits" in scores


@pytest.fixture
def real_fetch_scope(monkeypatch):
    monkeypatch.setenv("USER_AGENT", "PermitsTest/1.0 (+https://agent.example/contact)")
    monkeypatch.setenv("CRAWLER_CONTACT_URL", "https://agent.example/contact")
    job = task()
    job.task_id = 37
    job.source = Mock(
        spec=Source, source_id=PLATFORM, platform=PLATFORM, issuer_id=None
    )
    job.source_id = PLATFORM
    job.lane = "discovery"
    job.claim_deadline = None
    hosts = mock_robots_hosts()
    raw = Mock(spec=RawStore)

    def store(body, **kwargs):
        content = body.read()
        digest = sha256(content).hexdigest()
        return RawObject(digest, f"raw/sha256/{digest[:2]}/{digest}", len(content))

    raw.put.side_effect = store
    return job, hosts, raw, Mock(spec=Staging)


@pytest.mark.parametrize(
    "target",
    [
        "http://127.0.0.1/permits",
        "http://[::1]/permits",
        "http://169.254.169.254/permits",
        "http://localhost/permits",
        "http://intranet/permits",
    ],
)
def test_real_fetcher_blocks_private_content_redirect_before_any_private_send(
    real_fetch_scope, target
):
    from urllib.parse import urlsplit

    job, hosts, raw, staging = real_fetch_scope
    origin = target.rsplit("/", 1)[0]
    with (
        respx.mock(assert_all_called=False) as router,
        open_fetcher(job, "1", hosts, raw, staging) as fetch,
    ):
        router.get(HOMEPAGE + "robots.txt").respond(404)
        router.get(HOMEPAGE).respond(302, headers={"Location": target})
        private_policy = router.get(origin + "/robots.txt").respond(404)
        private_page = router.get(target).respond(
            200, html="<html>Public permit records</html>"
        )
        result = finder().run(job, fetch)
        assert result.outcome is Outcome.BLOCKED
        assert result.finder_report["status"] == "incomplete"
        assert "nonpublic" in result.note
        assert private_policy.call_count == private_page.call_count == 0
        assert all(
            call.request.url.host != urlsplit(target).hostname for call in router.calls
        )


def test_f4_uses_no_proxy_selection_and_does_not_bypass_selected_proxy(
    real_fetch_scope, monkeypatch
):
    job, hosts, raw, staging = real_fetch_scope
    for name in (
        "HTTP_PROXY",
        "http_proxy",
        "HTTPS_PROXY",
        "https_proxy",
        "ALL_PROXY",
        "all_proxy",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example.test:8080")
    monkeypatch.setenv("https_proxy", "http://proxy.example.test:8080")
    monkeypatch.setenv("NO_PROXY", "city.example.test")
    monkeypatch.setenv("no_proxy", "city.example.test")
    mirror = "https://mirror.example.test/permits"

    with (
        respx.mock(assert_all_called=False) as router,
        open_fetcher(job, "1", hosts, raw, staging) as fetch,
    ):
        homepage_policy = router.get(HOMEPAGE + "robots.txt").respond(404)
        homepage = router.get(HOMEPAGE).respond(302, headers={"Location": mirror})
        mirror_policy = router.get("https://mirror.example.test/robots.txt").respond(
            404
        )
        mirror_page = router.get(mirror).respond(
            200, html="<html>Permit records</html>"
        )
        result = finder().run(job, fetch)

    assert result.outcome is Outcome.BLOCKED
    assert homepage_policy.call_count == homepage.call_count == 1
    assert mirror_policy.call_count == mirror_page.call_count == 0


@pytest.mark.parametrize(
    ("address", "address_family"),
    [
        ("10.1.2.3", socket.AF_INET),
        ("224.0.0.1", socket.AF_INET),
        ("fec0::1", socket.AF_INET6),
    ],
)
def test_pinned_network_backend_rejects_private_and_multicast_dns_results(
    monkeypatch, address, address_family
):
    from permits.fetch.public_network import PinnedNetworkBackend

    def getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
        sockaddr = (
            (address, port)
            if address_family == socket.AF_INET
            else (address, port, 0, 0)
        )
        return [
            (
                address_family,
                socket.SOCK_STREAM,
                socket.IPPROTO_TCP,
                "",
                sockaddr,
            )
        ]

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    dialer = Mock()
    dialer.connect_tcp = AsyncMock(return_value=object())
    backend = PinnedNetworkBackend(dialer)

    with pytest.raises(BlockedError, match="nonpublic"):
        asyncio.run(backend.connect_tcp("private.example.test", 443))

    dialer.connect_tcp.assert_not_awaited()


def test_pinned_network_backend_dials_only_the_approved_numeric_address(monkeypatch):
    from permits.fetch.public_network import PinnedNetworkBackend

    def getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
        return [
            (
                socket.AF_INET,
                socket.SOCK_STREAM,
                socket.IPPROTO_TCP,
                "",
                ("93.184.216.34", port),
            )
        ]

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)

    dialer = Mock()
    dialer.connect_tcp = AsyncMock(return_value=object())
    backend = PinnedNetworkBackend(dialer)

    asyncio.run(
        backend.connect_tcp("city.example.test", 443, timeout=3, local_address=None)
    )

    dialer.connect_tcp.assert_awaited_once_with(
        host="93.184.216.34",
        port=443,
        timeout=3,
        local_address=None,
        socket_options=None,
    )


def test_f4_installs_pinned_backend_for_robots_and_content(
    real_fetch_scope, monkeypatch
):
    from permits.fetch import fetcher as fetcher_module
    from permits.fetch.public_network import PinnedNetworkBackend

    job, hosts, raw, staging = real_fetch_scope
    clients = []
    install = fetcher_module._ensure_public_address_backend

    def observe(client):
        install(client)
        clients.append(client)

    monkeypatch.setattr(fetcher_module, "_ensure_public_address_backend", observe)
    with (
        respx.mock() as router,
        open_fetcher(job, "1", hosts, raw, staging) as fetch,
    ):
        router.get(HOMEPAGE + "robots.txt").respond(404)
        router.get(HOMEPAGE).respond(200, html="<html>Permit records</html>")
        result = finder().run(job, fetch)

    assert result.outcome is Outcome.DONE
    assert len({id(client) for client in clients}) == 2
    assert all(
        isinstance(client._transport._pool._network_backend, PinnedNetworkBackend)
        for client in clients
    )


@pytest.mark.parametrize(
    "target",
    [
        "http://127.0.0.1/robots.txt",
        "http://[::1]/robots.txt",
        "http://localhost/robots.txt",
        "http://intranet/robots.txt",
    ],
)
def test_real_fetcher_blocks_private_robots_redirect_before_sending(
    real_fetch_scope, target
):
    job, hosts, raw, staging = real_fetch_scope
    with (
        respx.mock(assert_all_called=False) as router,
        open_fetcher(job, "1", hosts, raw, staging) as fetch,
    ):
        policy = router.get(HOMEPAGE + "robots.txt").respond(
            302, headers={"Location": target}
        )
        private_policy = router.get(target).respond(text="User-agent: *\nAllow: /\n")
        homepage = router.get(HOMEPAGE).respond(200, html="<html>Permit records</html>")
        result = finder().run(job, fetch)
        assert result.outcome is Outcome.BLOCKED
        assert result.finder_report["status"] == "incomplete"
        assert "nonpublic" in result.note
        assert policy.call_count == 1
        assert private_policy.call_count == homepage.call_count == 0


def test_real_fetcher_keeps_public_content_and_robots_redirects(real_fetch_scope):
    job, hosts, raw, staging = real_fetch_scope
    mirror = "https://mirror.example.test/permits"
    with respx.mock() as router, open_fetcher(job, "1", hosts, raw, staging) as fetch:
        router.get(HOMEPAGE + "robots.txt").respond(
            302, headers={"Location": "https://policy.example.test/robots.txt"}
        )
        router.get("https://policy.example.test/robots.txt").respond(
            text="User-agent: *\nAllow: /\n"
        )
        router.get(HOMEPAGE).respond(302, headers={"Location": mirror})
        router.get("https://mirror.example.test/robots.txt").respond(404)
        router.get(mirror).respond(
            200,
            html="<html><h1>Building permit records</h1><table><tr><th>Permit number</th></tr><tr><td>B1</td></tr></table></html>",
        )
        result = finder().run(job, fetch)
        assert result.outcome is Outcome.DONE
        assert result.candidates[0].url == mirror
        assert len(router.calls) == 5


def test_ordinary_collection_redirect_policy_is_unchanged(real_fetch_scope):
    job, hosts, raw, staging = real_fetch_scope
    job.source.platform = "html_table"
    target = "http://localhost/permits"
    with respx.mock() as router, open_fetcher(job, "1", hosts, raw, staging) as fetch:
        router.get(HOMEPAGE + "robots.txt").respond(404)
        router.get(HOMEPAGE).respond(302, headers={"Location": target})
        router.get("http://localhost/robots.txt").respond(404)
        private_page = router.get(target).respond(
            200, html="<html>Fixture collection page</html>"
        )
        response = fetch.get(HOMEPAGE, validate=lambda body: None)
        assert response.final_url == target
        assert private_page.call_count == 1
