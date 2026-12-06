"""Offline F5 provider contracts, rights-aware evidence and shared spending."""

import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from decimal import Decimal
from functools import partial
from threading import Barrier
from unittest.mock import Mock
from uuid import uuid4

import psycopg
import pytest
import respx
from pydantic import SecretStr, ValidationError
from robots_cache import mock_robots_hosts

from permits.core.config import SearchSettings, Settings
from permits.core.discovery import DiscoveryBudget, FinderBudgetExceeded
from permits.core.models import Outcome, Source, Task
from permits.db.discovery import insert_candidates
from permits.db.finder_spend import reserve_finder_send, set_finder_budget
from permits.discovery.finders.planned import (
    Classification,
    SearchLlmFinder,
)
from permits.discovery.issuers import Issuer
from permits.discovery.search_factory import build_search_finder
from permits.discovery.search_providers import (
    ANTHROPIC_ENDPOINT,
    BRAVE_ENDPOINT,
    HAIKU_MAX_DOLLARS,
    BraveSearch,
    HaikuClassifier,
)
from permits.fetch.fetcher import open_fetcher
from permits.storage.raw import RawStore
from permits.storage.staging import Staging

PLATFORM = "finder-search-llm"
URL = "https://city.example.test/building-permits"
PAGE = b"<html><h1>City of Example</h1><p>Search building permit records, permit number and issue date.</p></html>"
BRAVE_MARKER = "BRAVE SNIPPET MUST NEVER BE RETAINED"
CLASSIFICATION = {
    "is_permit_source": True,
    "issuer_match": True,
    "platform": "html_table",
    "confidence": 0.95,
    "reason": "Public permit records",
}
pytestmark = pytest.mark.finder_fixture(PLATFORM)
pytest_plugins = ("test_migrations",)


def issuer():
    return Issuer(
        issuer_id="city",
        name="City of Example",
        website="https://city.example.test/",
        kind="municipality",
        level="local",
        state_code="OK",
        seed_source="fixture",
    )


def settings(rights=False):
    return SearchSettings(
        storage_rights=rights,
        brave_api_key=SecretStr("brave-fixture-secret"),
        anthropic_api_key=SecretStr("anthropic-fixture-secret"),
    )


def worker(rights=False):
    cfg = settings(rights)
    return SearchLlmFinder(
        [issuer()], ["building"], BraveSearch(cfg), HaikuClassifier(cfg)
    )


def task():
    source = Mock(spec=Source, platform=PLATFORM, issuer_id=None)
    return Mock(
        spec=Task,
        task_id=1,
        source=source,
        source_id=PLATFORM,
        kind="issuer_search",
        params={"issuer_id": "city", "permit_type": "building"},
        host="api.search.brave.com",
        lane="discovery",
        claim_deadline=None,
    )


class Session:
    def __init__(self, router, *, rights=False, classification=None, hits=None):
        self.finder = worker(rights)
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
        self.charges = []
        self.brave = router.get(BRAVE_ENDPOINT).respond(
            json={
                "web": {
                    "results": hits
                    if hits is not None
                    else [
                        {"url": URL, "title": BRAVE_MARKER, "description": BRAVE_MARKER}
                    ]
                }
            }
        )
        self.page = router.get(URL).respond(
            content=PAGE, headers={"content-type": "text/html"}
        )
        with self.hosts.robots_cache("https://city.example.test") as cache:
            cache.store(b"User-agent: *\nAllow: /\n")
        self.model = router.post(ANTHROPIC_ENDPOINT).respond(
            json={
                "type": "message",
                "stop_reason": "end_turn",
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(
                            classification
                            if classification is not None
                            else CLASSIFICATION
                        ),
                    }
                ],
            }
        )

    def run(self, reserve=None):
        with open_fetcher(
            task(),
            "1",
            self.hosts,
            self.raw,
            self.staging,
            reserve_send=lambda: self.charges.append(Decimal(0)),
            reserve_priced_send=reserve or self.charges.append,
        ) as fetch:
            return self.finder.run(task(), fetch)


@pytest.mark.finder_check("raw")
@pytest.mark.parametrize("rights", [False, True])
def test_storage_rights_controls_search_raw_and_indirect_retention(rights):
    with respx.mock(assert_all_called=False) as router:
        session = Session(router, rights=rights)
        result = session.run()
        assert result.outcome == Outcome.DONE, result.note
        (candidate,) = result.candidates
        assert candidate.cells == [("city", "building")]
        assert candidate.confidence == 0.9 and candidate.status == "new"
        saved = [call.args[0] for call in session.staging.insert.call_args_list]
        assert len(saved) == (5 if rights else 4)
        assert all(session.objects[row.s3_key] for row in saved)
        search_saved = [
            row for row in saved if row.url == BRAVE_ENDPOINT and row.method == "GET"
        ]
        assert bool(search_saved) is rights
        evidence = candidate.config["discovery_evidence"]
        assert ("search_fetch_id" in evidence) is rights
        assert evidence["search_request"]["response_retained"] is rights
        assert str(saved[-1].fetch_id) == evidence["classifier_fetch_id"]
        if not rights:
            retained = (
                json.dumps([row.request_params for row in saved])
                + json.dumps(result.finder_report)
                + repr(session.objects)
            )
            assert BRAVE_MARKER not in retained
        params = saved[-1].request_params
        assert BRAVE_MARKER not in json.dumps(params)
        assert "City of Example" in json.dumps(params)
        assert "brave-fixture-secret" not in repr(saved)
        assert "anthropic-fixture-secret" not in repr(saved)
        assert (
            session.brave.calls[0].request.headers["X-Subscription-Token"]
            == "brave-fixture-secret"
        )
        assert (
            session.model.calls[0].request.headers["x-api-key"]
            == "anthropic-fixture-secret"
        )
        assert session.charges == [Decimal(".005"), Decimal(0), HAIKU_MAX_DOLLARS]


@pytest.mark.parametrize(
    "change",
    [
        {"confidence": 0.79},
        {"issuer_match": None},
        {"confidence": 0.2, "is_permit_source": False},
        {"confidence": 0.2, "issuer_match": False},
    ],
)
def test_uncertain_classification_goes_to_review(change):
    with respx.mock(assert_all_called=False) as router:
        session = Session(router, classification={**CLASSIFICATION, **change})
        result = session.run()
        assert result.outcome == Outcome.DONE
        assert result.candidates[0].status == "needs_review"


@pytest.mark.parametrize(
    "change",
    [
        {"confidence": "0.9"},
        {"confidence": 1.1},
        {"confidence": float("nan")},
        {"issuer_match": "true"},
        {"extra": True},
        {"platform": "invented"},
        {"reason": ""},
    ],
)
def test_fixed_schema_rejects_coercion_unknown_fields_and_invalid_values(change):
    with pytest.raises(ValidationError):
        Classification.model_validate({**CLASSIFICATION, **change})


def test_schema_failure_is_incomplete_and_preserves_archived_response():
    with respx.mock(assert_all_called=False) as router:
        session = Session(router, classification={**CLASSIFICATION, "extra": "invalid"})
        result = session.run()
        assert result.outcome == Outcome.RETRY
        assert not result.candidates
        assert "schema" in result.finder_report["failures"][0]["reason"]
        assert session.staging.insert.call_count == 3


def test_model_cannot_upgrade_weak_identity_or_missing_permit_scope():
    with respx.mock(assert_all_called=False) as router:
        session = Session(router)
        session.finder = SearchLlmFinder(
            [issuer().model_copy(update={"website": "https://another.example/"})],
            ["building"],
            session.finder.search,
            session.finder.classifier,
        )
        result = session.run()
        assert result.candidates[0].confidence == 0.7
        assert result.candidates[0].status == "needs_review"
    with respx.mock(assert_all_called=False) as router:
        session = Session(router)
        session.page.respond(
            content=b"<html>City of Example. Records search.</html>",
            headers={"content-type": "text/html"},
        )
        result = session.run()
        assert result.candidates[0].cells == []
        assert result.candidates[0].status == "needs_review"


def test_unknown_identity_is_reviewed_even_when_model_claims_match():
    with respx.mock(assert_all_called=False) as router:
        session = Session(router)
        session.finder = SearchLlmFinder(
            [issuer().model_copy(update={"website": None})],
            ["building"],
            session.finder.search,
            session.finder.classifier,
        )
        session.page.respond(
            content=b"<html>Building permit records</html>",
            headers={"content-type": "text/html"},
        )
        result = session.run()
        assert result.candidates[0].issuer_id is None
        assert result.candidates[0].status == "needs_review"


def test_missing_credentials_and_cell_scoped_plan(monkeypatch):
    finder = build_search_finder(Settings(_env_file=None), [issuer()], ["building"])
    assert finder.run(task(), Mock()).outcome == Outcome.BLOCKED
    finder = SearchLlmFinder(
        [issuer()], ["building", "electrical"], active_cells={"city": ["electrical"]}
    )
    (spec,) = finder.plan(Mock())
    assert spec.params == {"issuer_id": "city", "permit_type": "electrical"}
    assert spec.lane == "discovery" and spec.scope == "item"


@pytest.mark.finder_check("imports")
def test_f5_obeys_fetcher_import_boundary():
    from test_import_rules import ROOT, violations

    for name in ("planned.py",):
        path = ROOT / "discovery/finders" / name
        assert violations(path, path.read_text()) == []


@pytest.mark.finder_check("robots")
def test_robots_applies_to_independent_lead_pages():
    with respx.mock(assert_all_called=False) as router:
        session = Session(router)
        session.hosts = mock_robots_hosts()
        router.get("https://city.example.test/robots.txt").respond(
            content=b"User-agent: *\nDisallow: /\n"
        )
        result = session.run()
        assert result.outcome == Outcome.RETRY
        assert "robots" in result.finder_report["failures"][0]["reason"].lower()
        assert not session.model.called and not session.page.called


@pytest.mark.parametrize(
    "destination",
    ["http://127.0.0.1/private", "http://169.254.169.254/latest/meta-data/"],
)
def test_search_results_and_redirects_refuse_nonpublic_destinations(destination):
    with respx.mock(assert_all_called=False) as router:
        session = Session(
            router,
            hits=[{"url": destination, "title": "permit", "description": "records"}],
        )
        result = session.run()
        assert result.outcome == Outcome.DONE
        assert result.finder_report["counts"]["nonpublic_url"] == 1
        assert not result.candidates and not session.model.called
    with respx.mock(assert_all_called=False) as router:
        session = Session(router)
        session.page.respond(302, headers={"Location": destination})
        result = session.run()
        assert result.outcome == Outcome.RETRY
        assert not session.model.called


@pytest.mark.finder_check("requests")
def test_search_and_model_share_run_cap_and_keep_earlier_work(db):
    db.commit()
    run = uuid4()
    set_finder_budget(
        db, DiscoveryBudget(run, PLATFORM, 2, Decimal(1)), daily_dollar_limit=Decimal(1)
    )
    db.commit()
    with respx.mock(assert_all_called=False) as router:
        session = Session(router)
        reserve = partial(reserve_finder_send, db, run, PLATFORM)
        with open_fetcher(
            task(),
            "1",
            session.hosts,
            session.raw,
            session.staging,
            reserve_send=reserve,
            reserve_priced_send=lambda price: reserve(max_dollars=price),
        ) as fetch:
            result = session.finder.run(task(), fetch)
        assert result.outcome == Outcome.CAPPED
        assert "request cap" in result.note
        assert session.brave.called and session.page.called and not session.model.called
    assert db.execute(
        "SELECT requests_used,dollars_used FROM finder_budgets"
    ).fetchone() == (2, Decimal(".005"))


@pytest.mark.finder_check("dollars")
def test_daily_cap_is_atomic_across_runs_and_defaults_closed(db, database_url):
    runs = [uuid4(), uuid4()]
    for run in runs:
        set_finder_budget(
            db,
            DiscoveryBudget(run, PLATFORM, 10, Decimal(1)),
            daily_dollar_limit=Decimal(".01"),
        )
    db.commit()
    barrier = Barrier(2, timeout=10)

    def reserve(run):
        with psycopg.connect(database_url, autocommit=True) as connection:
            barrier.wait()
            try:
                reserve_finder_send(
                    connection, run, PLATFORM, max_dollars=Decimal(".01")
                )
                return "sent"
            except FinderBudgetExceeded:
                return "capped"

    with ThreadPoolExecutor(max_workers=2) as executor:
        assert sorted(executor.map(reserve, runs)) == ["capped", "sent"]
    assert db.execute(
        "SELECT sum(requests_used),sum(dollars_used) FROM finder_budgets"
    ).fetchone() == (1, Decimal(".01"))
    assert db.execute("SELECT dollars_used FROM finder_daily_spend").fetchone() == (
        Decimal(".01"),
    )
    db.rollback()
    run = uuid4()
    set_finder_budget(db, DiscoveryBudget(run, PLATFORM, 10, Decimal(1)))
    db.commit()
    with pytest.raises(FinderBudgetExceeded, match="daily dollar cap"):
        reserve_finder_send(db, run, PLATFORM, max_dollars=Decimal(".001"))


@pytest.mark.finder_check("dedupe")
def test_candidate_persistence_preserves_review_and_deduplicates(db):
    with respx.mock(assert_all_called=False) as router:
        session = Session(router, classification={**CLASSIFICATION, "confidence": 0.6})
        (candidate,) = session.run().candidates
    candidate = replace(candidate, cells=[])
    insert_candidates(db, [candidate, candidate])
    insert_candidates(db, [candidate])
    assert db.execute("SELECT status,count(*) OVER () FROM candidates").fetchall() == [
        ("needs_review", 1)
    ]


def test_exact_provider_cache_revalidates_and_keeps_original_fetch_ids():
    from datetime import UTC, datetime

    from permits.storage.raw import raw_key
    from permits.storage.staging import CachedGet

    with respx.mock(assert_all_called=False) as router:
        session = Session(router, rights=True)
        cached = {}

        def stage(record, *, cache_key=None):
            if cache_key:
                cached[cache_key] = CachedGet(
                    record.fetch_id,
                    datetime.now(UTC),
                    record.final_url,
                    record.status_code,
                    record.response_headers,
                    record.sha256,
                )

        session.staging.insert.side_effect = stage
        session.staging.cached_get.side_effect = lambda key, days: cached.get(key)
        session.raw.read = Mock(
            side_effect=lambda digest: session.objects[raw_key(digest)]
        )
        first = session.run()
        first_evidence = first.candidates[0].config["discovery_evidence"]
        charges = list(session.charges)
        second = session.run()
        second_evidence = second.candidates[0].config["discovery_evidence"]
        assert first_evidence["search_fetch_id"] == second_evidence["search_fetch_id"]
        assert (
            first_evidence["classifier_fetch_id"]
            == second_evidence["classifier_fetch_id"]
        )
        assert session.brave.call_count == session.model.call_count == 1
        assert session.page.call_count == 2
        assert session.charges == charges + [Decimal(0)]
        assert session.staging.record_cache_use.call_count == 2
        session.finder.classifier.request = replace(
            session.finder.classifier.request,
            classifier_version="different-model:prompt-v2",
        )
        session.run()
        assert session.brave.call_count == 1 and session.model.call_count == 2


def test_rights_off_never_reads_search_cache():
    with respx.mock(assert_all_called=False) as router:
        session = Session(router)
        session.run()
        session.run()
        assert session.brave.call_count == 2
        assert session.staging.cached_get.call_count == 2  # classifier cache only


def test_replay_reports_ephemeral_search_as_unavailable():
    from permits.fetch.errors import ShapeError
    from permits.fetch.replay import ReplayFetcher

    replay = ReplayFetcher([], Mock())
    with pytest.raises(ShapeError, match="ephemeral"):
        replay.provider_scope(BraveSearch(settings(False)).request)
    with (
        replay.provider_scope(BraveSearch(settings(True)).request),
        pytest.raises(ShapeError, match="No archived response"),
    ):
        replay.get(BRAVE_ENDPOINT)


def test_partial_cap_preserves_completed_candidate_and_classification():
    second_url = URL + "/next"
    hits = [
        {"url": url, "title": BRAVE_MARKER, "description": BRAVE_MARKER}
        for url in [URL, second_url]
    ]
    with respx.mock(assert_all_called=False) as router:
        session = Session(router, hits=hits)
        router.get(second_url).respond(
            content=PAGE, headers={"content-type": "text/html"}
        )
        count = 0

        def reserve(price):
            nonlocal count
            count += 1
            if count == 3:
                raise FinderBudgetExceeded("fixture dollar cap")

        result = session.run(reserve)
        assert result.outcome == Outcome.CAPPED
        assert len(result.candidates) == 1 and result.candidates[0].url == URL
        assert len(result.finder_report["classifications"]) == 1
        assert result.finder_report["failures"][0]["url"] == second_url


@pytest.mark.finder_check("matching")
def test_labeled_f5_matches(record_property):
    import csv
    import io
    from contextlib import nullcontext

    from finder_matching import FIXTURE, score_labels
    from test_catalog_finders import issuer as labeled_issuer

    from permits.core.models import Fetched
    from permits.discovery.finders.planned import (
        ClassificationResponse,
        SearchHit,
        SearchResponse,
    )

    issuers = [
        labeled_issuer("tulsa-city", "City of Tulsa", website="https://tulsa.example"),
        labeled_issuer("tulsa-county", "Tulsa County", "county"),
        labeled_issuer("springfield-il", "City of Springfield", state="IL"),
        labeled_issuer("springfield-mo", "City of Springfield", state="MO"),
        labeled_issuer("portland-or", "City of Portland", state="OR"),
        labeled_issuer("portland-me", "City of Portland", state="ME"),
        labeled_issuer("dane", "Dane County", "county", "WI", "https://dane.example"),
        labeled_issuer(
            "reno", "City of Reno", state="NV", website="https://reno.example"
        ),
    ]
    with FIXTURE.open() as stream:
        rows = list(csv.DictReader(stream, delimiter="|"))
    expected = {"issuer": set(), "platform": set()}
    predicted = {"issuer": set(), "platform": set()}
    for row in rows:
        target = row["target_gold"]
        url = f"https://{row['host']}/{row['id']}"
        response = Fetched(
            fetch_id=uuid4(),
            final_url=url,
            status_code=200,
            headers={},
            body=io.BytesIO(row["catalog_title"].encode()),
            sha256="a" * 64,
            s3_key="raw/fixture",
        )
        search = Mock(host="search.example", request=BraveSearch(settings()).request)
        search.search.return_value = SearchResponse(
            [SearchHit(url, "", "")], None, {"response_retained": False}
        )
        classifier = Mock(
            model="fixture",
            prompt_version="v1",
            request=HaikuClassifier(settings()).request,
        )
        classifier.classify.return_value = ClassificationResponse(
            {
                **CLASSIFICATION,
                "platform": None if target in {"-", "skip"} else target,
                "is_permit_source": target != "skip",
            },
            response,
        )
        fetch = Mock()
        fetch.provider_scope.side_effect = lambda request: nullcontext()
        fetch.with_policy.side_effect = lambda policy: nullcontext()
        fetch.get.return_value = response
        job = task()
        identifier = row["issuer_gold"] if row["issuer_gold"] != "-" else "tulsa-city"
        job.params = {"issuer_id": identifier, "permit_type": "building"}
        result = SearchLlmFinder(issuers, ["building"], search, classifier).run(
            job, fetch
        )
        assert result.outcome == Outcome.DONE, result.note
        if row["issuer_gold"] != "-" and target != "skip":
            expected["issuer"].add((row["id"], row["issuer_gold"]))
        if target not in {"-", "skip"}:
            expected["platform"].add((row["id"], target))
        for candidate in result.candidates:
            if candidate.issuer_id:
                predicted["issuer"].add((row["id"], candidate.issuer_id))
            if candidate.platform_guess:
                predicted["platform"].add((row["id"], candidate.platform_guess))
    evidence = score_labels(PLATFORM, {row["id"] for row in rows}, expected, predicted)
    record_property("matching", evidence)


@pytest.mark.parametrize("rights", [False, True])
def test_zero_results_keeps_our_own_raw_search_request(rights):
    with respx.mock(assert_all_called=False) as router:
        session = Session(router, rights=rights, hits=[])
        result = session.run()
        assert result.outcome == Outcome.DONE and not result.candidates
        records = [call.args[0] for call in session.staging.insert.call_args_list]
        (request,) = [record for record in records if record.method == "REQUEST"]
        evidence = json.loads(session.objects[request.s3_key])
        assert evidence["method"] == "GET" and "q=" in evidence["url"]
        assert "City" in evidence["url"]
        assert "subscription" not in json.dumps(evidence).lower()
        assert BRAVE_MARKER not in json.dumps(evidence)
        assert request.status_code is None
        assert len(records) == (2 if rights else 1)


def test_transport_retry_recharges_and_archives_each_provider_request():
    import httpx

    with respx.mock(assert_all_called=False) as router:
        session = Session(router, hits=[])
        session.brave.mock(
            side_effect=[
                httpx.ConnectError("transient"),
                httpx.Response(200, json={"web": {"results": []}}),
            ]
        )
        result = session.run()
        assert result.outcome == Outcome.DONE
        assert session.charges == [Decimal(".005"), Decimal(".005")]
        records = [call.args[0] for call in session.staging.insert.call_args_list]
        assert len(records) == 2 and all(row.method == "REQUEST" for row in records)
        assert records[0].sha256 == records[1].sha256
        assert records[0].fetch_id != records[1].fetch_id


def test_malformed_classifier_cache_hit_is_not_reused():
    from datetime import UTC, datetime
    from hashlib import sha256

    from permits.storage.staging import CachedGet

    with respx.mock(assert_all_called=False) as router:
        session = Session(router)
        contents = json.dumps(
            {
                "type": "message",
                "stop_reason": "end_turn",
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps({**CLASSIFICATION, "confidence": "invalid"}),
                    }
                ],
            }
        ).encode()
        cached = CachedGet(
            uuid4(),
            datetime.now(UTC),
            ANTHROPIC_ENDPOINT,
            200,
            {"content-type": "application/json"},
            sha256(contents).hexdigest(),
        )
        session.staging.cached_get.return_value = cached
        session.raw.read = Mock(return_value=contents)
        result = session.run()
        assert result.outcome == Outcome.DONE
        assert session.model.call_count == 1
        session.staging.record_cache_use.assert_not_called()
