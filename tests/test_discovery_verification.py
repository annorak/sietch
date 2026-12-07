"""Offline realistic platform responses, candidate isolation and identity checks."""

import io
import json
from contextlib import contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from permits.connectors import arcgis, ckan, opengov, pdf_listing, socrata
from permits.core.models import Fetched, Outcome
from permits.discovery.fingerprints import (
    fetch_fingerprint,
    load_fingerprints,
    match_platform,
)
from permits.discovery.verify import VerifyConnector, issuer_matches
from permits.fetch.errors import BlockedError, GoneError, ShapeError, TemporaryError
from permits.fetch.policy import policy_for_platform
from permits.fetch.validators import validate_content

BASE = "https://data.example.gov"
META = BASE + "/api/views/abcd-1234.json"
RECORDS = BASE + "/resource/abcd-1234.json"
METADATA = {
    "id": "abcd-1234",
    "name": "Building permits issued",
    "attribution": "City of Example",
    "columns": [{"fieldName": "permit_number", "name": "Permit number"}],
}


def fetched(url, content, content_type="application/json"):
    body = content if isinstance(content, bytes) else json.dumps(content).encode()
    return Fetched(
        fetch_id=uuid4(),
        final_url=url,
        status_code=200,
        headers={"content-type": content_type},
        body=io.BytesIO(body),
        sha256="a" * 64,
        s3_key="raw/test",
    )


class FixtureFetcher:
    """Run the supplied validators as the real saved-response boundary does."""

    def __init__(self, responses):
        self.responses = responses
        self.calls = []
        self.saved = []
        self.policy = "crawl"
        self.request_policies = []

    @contextmanager
    def with_policy(self, policy):
        previous = self.policy
        self.policy = policy
        try:
            yield
        finally:
            self.policy = previous

    def form_session(self):
        return nullcontext()

    def get(self, url, *, params=None, validate=None, expected_content_type=None):
        self.calls.append((url, params))
        self.request_policies.append(self.policy)
        key = (url, json.dumps(params, sort_keys=True))
        value = self.responses[key] if key in self.responses else self.responses[url]
        if isinstance(value, Exception):
            raise value
        page = value
        page.body.seek(0)
        validate_content(
            page.body,
            content_type=page.headers["content-type"],
            final_url=page.final_url,
            expected_content_type=expected_content_type,
            validate=validate,
        )
        self.saved.append(page.final_url)
        return page


def fetcher(metadata=None, records=None):
    return FixtureFetcher(
        {
            META: fetched(META, metadata if metadata is not None else METADATA),
            (
                RECORDS,
                json.dumps({"$select": "count(*) AS total"}, sort_keys=True),
            ): fetched(RECORDS, [{"total": "1"}]),
            RECORDS: fetched(
                RECORDS,
                records if records is not None else [{"permit_number": "P-001"}],
            ),
        }
    )


def task(**params):
    return SimpleNamespace(
        params={
            "url": META,
            "issuer_id": "example",
            "issuer_name": "City of Example",
            "issuer_kind": "municipality",
            "platform_guess": "socrata",
            "cells": [["example", "building"]],
            **params,
        }
    )


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://bournema.viewpointcloud.com/", "opengov"),
        ("https://countyoflakeca.portal.opengov.com/", "opengov"),
        ("https://townofwarrenton.portal.opengov.com/search", "opengov"),
        ("https://tulsaok-energovweb.tylerhost.net/apps/selfservice/", "energov"),
        ("https://aca-prod.accela.com/MANTECA/", "accela"),
        ("https://aca.accela.com/agency/", "accela"),
        ("https://data.cityofnewyork.us/resource/ipu4-2q9a.json", "socrata"),
        (
            "https://services3.arcgis.com/example/arcgis/rest/services/Permits/FeatureServer/0",
            "arcgis",
        ),
        (
            "https://gis.example.gov/arcgis/rest/services/Permits/FeatureServer/0",
            "arcgis",
        ),
        ("https://catalog.data.gov/api/3/action/package_search?q=permits", "ckan"),
        (
            "https://portal.iworq.net/FORTMYERSBEACH/permits/600",
            "iworq",
        ),
        (
            "https://www6.citizenserve.com/Portal/PortalController?Action=showHomePage&ctzPagePrefix=Portal_&installationID=331",
            "citizenserve",
        ),
        (
            "https://www.citizenserve.com/Portal/PortalController?installationID=165&Action=showPortalReports",
            "citizenserve",
        ),
        (
            "https://www.mgoconnect.org/cp/advanced-reporting/228/178?report=General+Permit+Search",
            "mygovernmentonline",
        ),
        (
            "https://bsaonline.com/Home/MunicipalityHome?uid=728",
            "bsaonline",
        ),
        (
            "https://bsaonline.com/Home/MunicipalityHome?uid=804",
            "bsaonline",
        ),
        ("http://portal.test/", "mock"),
        ("https://bournema.viewpointcloud.com.attacker.test/", None),
        ("https://example.portal.opengov.com.attacker.test/", None),
        ("https://example.workflow.opengov.com/", None),
        ("https://aca-prod.accela.com.attacker.test/MANTECA", None),
        ("https://portal.iworq.net.attacker.test/ACME/permits/1", None),
        ("https://portal.iworq.net/ACME/permits/login", None),
        (
            "https://www6.citizenserve.com/Portal/PortalController?Action=showHomePage&ctzPagePrefix=Portal_&installationID=x",
            None,
        ),
        (
            "https://www.citizenserve.com/Portal/PortalController?installationID=12&Action=login",
            None,
        ),
        ("https://www.mgoconnect.org/cp/advanced-reporting/12/login", None),
        ("https://www.mgoconnect.org/cp/custom-reports?JID=43", "mygovernmentonline"),
        ("https://www.mgoconnect.org/cp/custom-reports", None),
        ("https://www.mgoconnect.org/cp/portal", None),
        ("https://www.mgoconnect.org.attacker.test/cp/advanced-reporting/12/34", None),
        ("https://bsaonline.com/Home/MunicipalityHome?uid=not-a-number", None),
        ("https://bsaonline.com.attacker.test/Home/MunicipalityHome?uid=123", None),
        ("https://example.gov/resource/anything.json", None),
    ],
)
def test_reviewed_fingerprints_on_real_url_shapes(url, expected):
    assert match_platform(url, None, load_fingerprints()) == expected


@pytest.mark.parametrize(
    ("url", "platform"),
    [
        ("https://www.mgoconnect.org/cp/custom-reports?JID=43", "mygovernmentonline"),
        ("https://portal.iworq.net/FORTMYERSBEACH/permits/600", "iworq"),
        (
            "https://www6.citizenserve.com/Portal/PortalController?Action=showHomePage&ctzPagePrefix=Portal_&installationID=331",
            "citizenserve",
        ),
        (
            "https://www.mgoconnect.org/cp/advanced-reporting/228/178?report=General+Permit+Search",
            "mygovernmentonline",
        ),
        (
            "https://bsaonline.com/Home/MunicipalityHome?uid=728",
            "bsaonline",
        ),
    ],
)
def test_vendor_review_candidates_do_not_request_the_vendor(url, platform):
    fetch = FixtureFetcher({})
    result = VerifyConnector().run(task(url=url, platform_guess=platform), fetch)
    assert result.verification.status == "needs_review"
    assert result.verification.platform == platform
    assert fetch.calls == []


def test_pdf_fingerprint_requires_three_permit_links_and_preserves_stream():
    page = fetched(
        "https://example.gov/reports",
        b'<html><a href="a.pdf">Permits January</a><a href="b.pdf">Permits February</a><a href="c.pdf">Permits March</a></html>',
        "text/html",
    )
    page.body.seek(4)
    assert match_platform(page.final_url, page, load_fingerprints()) == "pdf_listing"
    assert page.body.tell() == 4
    page = fetched(
        page.final_url, b'<html><a href="a.pdf">Budget</a></html>', "text/html"
    )
    assert match_platform(page.final_url, page, load_fingerprints()) is None


def test_socrata_verifies_independent_publisher_and_public_rows_without_duplicate_get():
    fetch = fetcher()
    result = VerifyConnector().run(task(), fetch)
    assert result.outcome == Outcome.DONE
    assert result.verification.status == "verified"
    assert result.verification.final_url == META
    assert result.verification.config["dataset_id"] == "abcd-1234"
    assert result.verification.earliest_date is None
    assert fetch.calls == [
        (META, None),
        (RECORDS, {"$limit": 1}),
        (RECORDS, {"$select": "count(*) AS total"}),
    ]


@pytest.mark.parametrize(
    "metadata,records",
    [
        ({key: value for key, value in METADATA.items() if key != "attribution"}, None),
        (
            {**METADATA, "columns": [{"fieldName": "month"}, {"fieldName": "count"}]},
            None,
        ),
        (METADATA, []),
        ({**METADATA, "id": "wrong-id"}, None),
    ],
)
def test_inconclusive_dataset_cannot_promote(metadata, records):
    result = VerifyConnector().run(
        task(config={"publisher": "City of Example"}), fetcher(metadata, records)
    )
    assert result.outcome in {Outcome.DONE, Outcome.BROKEN}
    assert result.verification.status == "needs_review"


@pytest.mark.parametrize(
    "failure,status,blocked",
    [
        (GoneError("HTTP 404"), "rejected", False),
        (BlockedError("CAPTCHA"), "needs_review", True),
        (ShapeError("invalid dataset"), "needs_review", False),
    ],
)
def test_candidate_failures_do_not_poison_shared_verifier(failure, status, blocked):
    verifier = VerifyConnector()
    result = verifier.run(task(), FixtureFetcher({META: failure}))
    expected = {
        GoneError: Outcome.GONE,
        BlockedError: Outcome.BLOCKED,
        ShapeError: Outcome.BROKEN,
    }
    assert result.outcome == expected[type(failure)]
    assert result.note
    assert result.verification.status == status
    assert result.verification.blocked == blocked
    assert verifier.run(task(), fetcher()).verification.status == "verified"


def test_transient_errors_retry_instead_of_rejecting_candidate():
    with pytest.raises(TemporaryError):
        VerifyConnector().run(task(), FixtureFetcher({META: TemporaryError("timeout")}))


def test_private_rows_block_even_when_metadata_is_public():
    fetch = fetcher()
    fetch.responses[RECORDS] = BlockedError("HTTP 401")
    result = VerifyConnector().run(task(), fetch)
    assert result.verification.blocked
    assert result.verification.status == "needs_review"


def test_unknown_platform_and_platform_disagreement_require_review():
    url = "https://example.gov/permits"
    fetch = FixtureFetcher(
        {
            url: fetched(
                url, b"<html><h1>City of Example permits</h1></html>", "text/html"
            )
        }
    )
    unknown = VerifyConnector().run(task(url=url), fetch)
    assert unknown.outcome == Outcome.DONE
    assert unknown.verification.status == "needs_review"
    assert fetch.saved == [url]
    assert (
        VerifyConnector()
        .run(task(platform_guess="arcgis"), fetcher())
        .verification.status
        == "needs_review"
    )


def test_empty_fingerprint_page_reports_a_shape_failure():
    url = "https://example.gov/permits"
    fetch = FixtureFetcher(
        {url: fetched(url, b"<html><body></body></html>", "text/html")}
    )
    result = VerifyConnector().run(task(url=url, platform_guess=None), fetch)
    assert result.outcome == Outcome.BROKEN
    assert result.verification.status == "needs_review"


def test_unknown_login_page_with_a_permit_heading_is_blocked():
    url = "https://example.gov/permits"
    page = b'<h1>Building permits</h1><form>Log in<input type="password"></form>'
    fetch = FixtureFetcher({url: fetched(url, page, "text/html")})
    result = VerifyConnector().run(task(url=url, platform_guess=None), fetch)
    assert result.outcome == Outcome.BLOCKED
    assert fetch.saved == []


def test_observed_county_is_not_city_even_with_same_place_name():
    assert not issuer_matches("Example", "municipality", "Example County")
    assert not issuer_matches("City of Example", "municipality", "County of Example")
    assert not issuer_matches(
        "City of Example", "municipality", "City of Other and Example"
    )
    assert issuer_matches(
        "City of Example", "municipality", "Building permits | City of Example"
    )


def test_arcgis_public_layer_queries_actual_feature_records():
    url = "https://gis.example.gov/arcgis/rest/services/Permits/FeatureServer/0"
    fetch = FixtureFetcher(
        {
            url: fetched(
                url,
                {
                    "currentVersion": 11.1,
                    "type": "Feature Layer",
                    "name": "Building permits",
                    "capabilities": "Query",
                    "copyrightText": "City of Example",
                    "fields": [{"name": "PERMIT_NUMBER"}],
                },
            ),
            url + "/query": fetched(
                url + "/query", {"features": [{"attributes": {"PERMIT_NUMBER": "P-1"}}]}
            ),
        }
    )
    probe = arcgis.probe(url, fetch)
    assert probe.ok and probe.issuer_hint == "City of Example"
    assert fetch.calls[1][1]["resultRecordCount"] == 1


def test_ckan_organization_is_observed_but_link_alone_does_not_prove_records():
    url = "https://catalog.example.gov/api/3/action/package_show?id=building-permits"
    endpoint = "https://catalog.example.gov/api/3/action/package_show"
    fetch = FixtureFetcher(
        {
            endpoint: fetched(
                endpoint,
                {
                    "success": True,
                    "result": {
                        "title": "Building permits",
                        "organization": {"title": "City of Example"},
                        "resources": [
                            {"url": "https://example.gov/permits.csv", "format": "CSV"}
                        ],
                    },
                },
            )
        }
    )
    probe = ckan.probe(url, fetch)
    assert not probe.ok
    assert probe.issuer_hint == "City of Example"


def test_vendor_shell_does_not_establish_public_records():
    url = "https://bournema.viewpointcloud.com/"
    fetch = FixtureFetcher(
        {
            url: fetched(
                url,
                b"<html><title>Town of Bourne</title><div id='app'></div></html>",
                "text/html",
            )
        }
    )
    assert not opengov.probe(url, fetch).ok


def test_summary_pdf_page_is_identified_but_never_promoted_as_records():
    url = "https://example.gov/reports"
    fetch = FixtureFetcher(
        {
            url: fetched(
                url,
                b'<html><title>City of Example</title><a href="a.pdf">Permits January</a><a href="b.pdf">Permits February</a><a href="c.pdf">Permits March</a></html>',
                "text/html",
            )
        }
    )
    assert not pdf_listing.probe(url, fetch).ok


def test_reviewed_f5_listing_probes_the_selected_report():
    url = "https://example.gov/reports"
    report = "https://example.gov/issued.pdf"
    fetch = FixtureFetcher(
        {
            url: fetched(
                url,
                b'<html><title>City of Example</title><a class="issued" href="issued.pdf">Issued permits</a></html>',
                "text/html",
            ),
            report: fetched(report, b"%PDF-1.7\nfixture\n%%EOF", "application/pdf"),
        }
    )
    result = VerifyConnector().run(
        task(
            url=url,
            platform_guess="pdf_listing",
            finder="finder-search-llm",
            review_revision="signed-revision",
            config={"url": url, "link_selector": "a.issued"},
        ),
        fetch,
    )
    assert result.verification.status == "verified", result.verification.reason
    assert report in fetch.saved


def test_malformed_fingerprint_config_fails_startup(tmp_path: Path):
    path = tmp_path / "fingerprints.yaml"
    path.write_text("socrata: invalid")
    with pytest.raises(TypeError):
        VerifyConnector(fingerprints_path=path)


def test_clear_publisher_mismatch_is_rejected():
    result = VerifyConnector().run(
        task(), fetcher({**METADATA, "attribution": "Example County"})
    )
    assert result.verification.status == "rejected"


def test_publisher_name_order_and_f1_reviewed_config():
    assert issuer_matches("Lake County", "county", "County of Lake")
    assert issuer_matches("County of Lake", "county", "Lake County")
    result = VerifyConnector().run(
        task(
            finder="finder-registry",
            config={"page_size": 500, "date_field": "issued", "dataset_id": "wrong"},
        ),
        fetcher(),
    )
    assert result.verification.status == "verified"
    assert result.verification.config["page_size"] == 500
    assert result.verification.config.get("date_field") is None
    assert "snapshot" in result.verification.reason
    assert result.verification.config["dataset_id"] == "abcd-1234"


def test_unknown_issuer_needs_review_without_poisoning_verifier():
    result = VerifyConnector().run(task(issuer_name=None), fetcher())
    assert result.outcome == Outcome.DONE
    assert result.verification.status == "needs_review"


@pytest.mark.parametrize("layer_id", [3, 12])
def test_arcgis_service_root_uses_evidenced_layer_not_assumed_zero(layer_id):
    url = "https://services3.arcgis.com/example/arcgis/rest/services/Permits/FeatureServer"
    layer = url + f"/{layer_id}"
    fetch = FixtureFetcher(
        {
            url: fetched(
                url,
                {
                    "layers": [
                        {"id": 0, "name": "Roads"},
                        {"id": layer_id, "name": "Building permits"},
                    ]
                },
            ),
            layer: fetched(
                layer,
                {
                    "type": "Feature Layer",
                    "name": "Building permits",
                    "capabilities": "Query",
                    "copyrightText": "City of Example",
                    "fields": [{"name": "PERMIT_NUMBER"}],
                },
            ),
            layer + "/query": fetched(
                layer + "/query",
                {"features": [{"attributes": {"PERMIT_NUMBER": "P-1"}}]},
            ),
        }
    )
    probe = arcgis.probe(url, fetch)
    assert probe.ok
    assert probe.config["layer_url"] == layer


def test_arcgis_ambiguous_layers_require_review():
    url = "https://services3.arcgis.com/example/arcgis/rest/services/Permits/FeatureServer"
    fetch = FixtureFetcher(
        {
            url: fetched(
                url,
                {
                    "layers": [
                        {"id": 2, "name": "Building permits"},
                        {"id": 7, "name": "Electrical permits"},
                    ]
                },
            )
        }
    )
    result = VerifyConnector().run(task(url=url, platform_guess="arcgis"), fetch)
    assert result.outcome == Outcome.BROKEN
    assert result.verification.status == "needs_review"
    assert len(fetch.calls) == 1


@pytest.mark.parametrize(
    "records,expected",
    [
        ("", False),
        ("<tr><td>P-001</td><td>2020-03-31</td></tr>", True),
    ],
)
def test_vendor_table_requires_actual_record_rows(records, expected, monkeypatch):
    monkeypatch.setenv("BACKFILL_AS_OF", "2020-03-31")
    url, fetch = opengov_search(records)
    assert opengov.probe(url, fetch).ok is expected


@pytest.mark.parametrize(
    "expected,observed,kind,match",
    [
        ("City of North", "City of North Bay", "municipality", False),
        ("City of North Bay", "North Day City", "municipality", False),
        ("City of Example", "Example City", "municipality", True),
        ("County of Lake", "Lake County", "county", True),
        ("City of San José", "San Jose City", "municipality", True),
        ("City of Example", "Example County", "municipality", False),
        ("EPA", "US EPA", "federal_agency", True),
        ("DOI: BOEM", "Bureau of Ocean Energy Management", "federal_agency", True),
        ("DOI: BOEM", "Department of the Interior", "federal_agency", False),
        ("EPA", "Illinois EPA", "federal_agency", False),
    ],
)
def test_scored_normalized_identity_avoids_prefix_and_kind_collisions(
    expected, observed, kind, match
):
    from permits.discovery.verify import issuer_match_score

    assert issuer_matches(expected, kind, observed) is match
    score = issuer_match_score(expected, kind, observed)
    assert 0.0 <= score <= 1.0
    if match:
        assert score == 1.0


def test_positive_and_negative_identity_evidence_is_persistable():
    positive = VerifyConnector().run(task(), fetcher()).verification
    assert positive.config["issuer_match_score"] == 1.0
    assert positive.config["observed_issuer"] == "City of Example"
    negative = (
        VerifyConnector()
        .run(task(), fetcher({**METADATA, "attribution": "City of Other"}))
        .verification
    )
    assert negative.status == "rejected"
    assert "issuer_match_score=" in negative.reason
    assert "City of Other" in negative.reason


def test_f2_cannot_promote_uncorroborated_types_or_other_issuers():
    # Broad description mentions electrical, but public record title is building permits.
    metadata = {**METADATA, "description": "This site also links to electrical permits"}
    result = VerifyConnector().run(
        task(cells=[["example", "electrical"]]), fetcher(metadata)
    )
    assert result.verification.status == "needs_review"
    result = VerifyConnector().run(task(cells=[["other-city", "building"]]), fetcher())
    assert result.verification.status == "needs_review"
    result = VerifyConnector().run(
        task(finder="finder-registry", cells=[["other-city", "building"]]), fetcher()
    )
    assert result.verification.status == "verified"


def test_socrata_reported_count_and_explicit_issue_date_are_not_sample_extrema():
    metadata = {
        **METADATA,
        "columns": [
            *METADATA["columns"],
            {"fieldName": "issued_date", "dataTypeName": "floating_timestamp"},
        ],
    }
    fetch = fetcher(metadata)
    select = "count(*) AS total, min(issued_date) AS earliest"
    fetch.responses[(RECORDS, json.dumps({"$select": select}, sort_keys=True))] = (
        fetched(RECORDS, [{"total": "135", "earliest": "1999-01-02T00:00:00.000"}])
    )
    result = VerifyConnector().run(task(), fetch)
    assert result.verification.reported_total == 135
    assert result.verification.earliest_date == "1999-01-02"
    assert result.verification.config["date_field"] == "issued_date"


def test_optional_aggregate_failure_retains_public_record_evidence():
    fetch = fetcher()
    fetch.responses[
        (RECORDS, json.dumps({"$select": "count(*) AS total"}, sort_keys=True))
    ] = ShapeError("Aggregate not supported")
    verification = VerifyConnector().run(task(), fetch).verification
    assert verification.status == "verified"
    assert verification.reported_total is None
    assert verification.config["coverage_note"] == "Aggregate not supported"


@pytest.mark.parametrize(
    "dates,chosen",
    [
        (
            ["application_filed_at", "permit_final_on", "permit_issuance_dt"],
            "permit_issuance_dt",
        ),
        (["permit_applied_on", "approved_at"], "approved_at"),
        (["applicationFiledOn", "last_modified"], "applicationFiledOn"),
        (["issued_on", "permit_issue_dt", "approved_on"], None),
        (["last_modified"], None),
    ],
)
def test_socrata_probe_records_ranked_dates_or_snapshot(dates, chosen):
    columns = [
        *METADATA["columns"],
        {"fieldName": "issue_text", "dataTypeName": "text"},
        *({"fieldName": name, "dataTypeName": "calendar_date"} for name in dates),
    ]
    fetch = fetcher({**METADATA, "columns": columns})
    probe = socrata.probe(META, fetch)
    assert probe.config.get("date_field") == chosen
    assert all(name in probe.notes for name in dates), probe.notes
    assert ("snapshot" in probe.notes.lower()) == (chosen is None)
    assert "issue_text" not in probe.notes


def test_optional_aggregate_auth_failure_still_blocks_access():
    fetch = fetcher()
    fetch.responses[
        (RECORDS, json.dumps({"$select": "count(*) AS total"}, sort_keys=True))
    ] = BlockedError("Authentication required")
    result = VerifyConnector().run(task(), fetch)
    assert result.outcome == Outcome.BLOCKED
    assert result.verification.blocked


def test_sample_must_contain_the_record_keys_the_schema_claims():
    result = VerifyConnector().run(
        task(), fetcher(records=[{"error": "unexpected response"}])
    )
    assert result.verification.status == "needs_review"
    assert result.outcome == Outcome.BROKEN


def test_ckan_datastore_public_record_sample_reports_total():
    url = "https://catalog.example.gov/api/3/action/package_show?id=building-permits"
    base = "https://catalog.example.gov/api/3/action/"
    fetch = FixtureFetcher(
        {
            base + "package_show": fetched(
                base + "package_show",
                {
                    "success": True,
                    "result": {
                        "title": "Building permits",
                        "organization": {"title": "City of Example"},
                        "resources": [{"id": "resource-1", "datastore_active": True}],
                    },
                },
            ),
            base + "datastore_search": fetched(
                base + "datastore_search",
                {
                    "success": True,
                    "result": {
                        "fields": [{"id": "permit_number", "type": "text"}],
                        "records": [{"permit_number": "P-1"}],
                        "total": 30,
                    },
                },
            ),
        }
    )
    probe = ckan.probe(url, fetch)
    assert probe.ok and probe.reported_total == 30
    assert probe.config["resource_id"] == "resource-1"


def opengov_search(records):
    url = "https://synthetic.viewpointcloud.com/"
    body = f"""<html><title>Town of Bourne | Building permits</title>
        <h1>Town of <span>Bourne</span></h1>
        <form><input type="date" name="from_date"><input type="date" name="to_date"></form>
        <p>1 record</p><table><tr><th>Permit number</th><th>Issue date</th></tr>
        {records}</table></html>""".encode()
    return url, FixtureFetcher({url: fetched(url, body, "text/html")})


def test_html_publisher_uses_one_complete_heading_not_duplicate_title_fragments(
    monkeypatch,
):
    monkeypatch.setenv("BACKFILL_AS_OF", "2020-03-31")
    url, fetch = opengov_search("<tr><td>P-1</td><td>2020-03-31</td></tr>")
    probe = opengov.probe(url, fetch)
    assert probe.ok
    assert probe.issuer_hint == "Town of Bourne"
    assert issuer_matches("Town of Bourne", "municipality", probe.issuer_hint)


@pytest.mark.parametrize(
    "media_type", ["application/json", "text/plain; charset=utf-8"]
)
def test_arcgis_json_wire_response_allows_plain_text_only_for_arcgis(media_type):
    url = "https://gis.example.gov/arcgis/rest/services/Permits/FeatureServer/0"
    fetch = FixtureFetcher(
        {
            url: fetched(
                url,
                {
                    "type": "Feature Layer",
                    "name": "Building permits",
                    "capabilities": "Query",
                    "copyrightText": "City of Example",
                    "fields": [{"name": "PERMIT_NUMBER"}],
                },
                media_type,
            ),
            url + "/query": fetched(
                url + "/query",
                {"features": [{"attributes": {"PERMIT_NUMBER": "P-1"}}]},
                media_type,
            ),
            (
                url + "/query",
                json.dumps(
                    {"where": "1=1", "returnCountOnly": True, "f": "json"},
                    sort_keys=True,
                ),
            ): fetched(url + "/query", {"count": 12}, media_type),
        }
    )
    probe = arcgis.probe(url, fetch)
    assert probe.ok and probe.reported_total == 12
    # Socrata retains its application/json requirement.
    other = fetcher()
    other.responses[META] = fetched(META, METADATA, "text/plain")
    result = VerifyConnector().run(task(), other)
    assert result.outcome is Outcome.BROKEN
    assert "content type" in result.note


@pytest.mark.parametrize(
    "content", [b"not JSON", b'{"error":{"code":499,"message":"Token required"}}']
)
def test_arcgis_plain_text_still_validates_json_and_access(content):
    url = "https://gis.example.gov/arcgis/rest/services/Permits/FeatureServer/0"
    fetch = FixtureFetcher({url: fetched(url, content, "text/plain; charset=utf-8")})
    result = VerifyConnector().run(task(url=url, platform_guess="arcgis"), fetch)
    assert result.outcome == (Outcome.BLOCKED if b"499" in content else Outcome.BROKEN)
    assert result.verification.status == "needs_review"


@pytest.mark.parametrize(
    "url,platform",
    [
        ("https://example.gov/records.zip", None),
        ("https://example.gov/archive.CSV?download=1", None),
        ("https://example.gov/export", "bulk_file"),
        ("https://example.gov/reports.pdf", None),
    ],
)
def test_direct_bulk_candidates_need_review_without_downloading_body(url, platform):
    fetch = FixtureFetcher({})
    result = VerifyConnector().run(
        task(url=url, platform_guess=platform, finder="finder-registry"), fetch
    )
    assert result.verification.status == "needs_review"
    assert "not downloaded" in result.verification.reason
    assert fetch.calls == []


@pytest.mark.parametrize(
    "content",
    [
        "socrata: {url_pattern: x}\nsocrata: {url_pattern: y}\n",
        "socrata:\n  url_pattern: x\n  url_pattern: y\n",
        "socrata: {url_pattern: '['}\n",
        "socrata: {page_markers: ['']}\n",
        "socrata: {permit_pdf_links: 'yes'}\n",
        "socrata: {}\n",
        "socrata: {url_patern: wrong}\n",
    ],
)
def test_fingerprints_reject_duplicates_and_invalid_selectors(tmp_path, content):
    path = tmp_path / "fingerprints.yaml"
    path.write_text(content)
    with pytest.raises(ValueError):
        load_fingerprints(path)


@pytest.mark.parametrize(
    "name,other",
    [
        ("City of Kansas City", "City of Kansas"),
        ("City of Oklahoma City", "City of Oklahoma"),
    ],
)
def test_jurisdiction_labels_inside_place_names_are_preserved(name, other):
    assert issuer_matches(name, "municipality", name)
    assert not issuer_matches(name, "municipality", other)
    assert not issuer_matches(other, "municipality", name)


@pytest.mark.parametrize(
    ("policy", "platforms"),
    [
        (
            "crawl",
            [
                "accela",
                "energov",
                "opengov",
                "pdf_listing",
                "html_table",
                "directory_index",
                "mock",
                "finder-registry",
                "finder-website-crawl",
                "discovery-verify",
                "a-future-platform",
            ],
        ),
        (
            "published_data",
            [
                "socrata",
                "arcgis",
                "ckan",
                "bulk_file",
                "finder-socrata-catalog",
                "finder-arcgis-online",
                "finder-arcgis-hub",
                "finder-data-gov",
            ],
        ),
    ],
)
def test_platform_fetch_policies(policy, platforms):
    for platform in platforms:
        assert policy_for_platform(platform) == policy, platform


def test_short_link_probes_observed_final_dataset_url():
    short = "https://short.example.gov/permits"
    fetch = fetcher()
    fetch.responses[short] = fetched(META, METADATA)
    result = VerifyConnector().run(task(url=short), fetch)
    assert result.verification.status == "verified"
    assert result.verification.final_url == META
    assert fetch.calls[0] == (short, None)
    assert fetch.calls[1] == (META, None)
    assert fetch.request_policies[0] == "crawl"
    assert set(fetch.request_policies[1:]) == {"published_data"}


@pytest.mark.parametrize(
    ("body", "error"),
    [
        (b"<html><body></body></html>", ShapeError),
        (
            b'<script src="https://www.google.com/recaptcha/api.js?render=site-key"></script>',
            ShapeError,
        ),
        (b'<form>Log in<input type="password"></form>', BlockedError),
    ],
)
def test_short_link_to_a_known_platform_requires_public_content(body, error):
    short = "https://short.example.gov/permits"
    fetch = FixtureFetcher({short: fetched(META, body, "text/html")})
    with pytest.raises(error):
        fetch_fingerprint(short, fetch, load_fingerprints())
    assert fetch.saved == []


def test_self_hosted_portal_redirect_uses_saved_final_page_marker():
    short = "https://short.example.gov/portal"
    final = "https://permits.example.gov/citizen/Cap/CapHome.aspx?module=Building"
    search = b"""<html><title>City of Example Building Permits</title><h1>City of Example</h1>
        <p>Accela Citizen Access</p><form><input name="txtGSStartDate"><input name="txtGSEndDate">
        <a href="javascript:__doPostBack('btnNewSearch','')">Search</a></form></html>"""

    class PortalFetcher(FixtureFetcher):
        def post(self, url, *, data, validate, expected_content_type):
            assert url == final and data["__EVENTTARGET"] == "btnNewSearch"
            # No reported history on this form. Verification still identifies the public search.
            result = fetched(url, b"<html>No records found</html>", "text/html")
            validate(result.body)
            return result

    fetch = PortalFetcher(
        {
            short: fetched(final, search, "text/html"),
            final: fetched(final, search, "text/html"),
        }
    )
    result = VerifyConnector().run(task(url=short, platform_guess="accela"), fetch)
    assert result.verification.status == "verified", result.verification.reason
    assert result.verification.final_url == final
    assert [url for url, params in fetch.calls] == [short, final]


def test_branded_login_on_a_short_link_still_blocks_its_public_probe():
    short = "https://short.example.gov/permits"
    final = "https://permits.example.gov/public/Cap/CapHome.aspx"
    page = fetched(
        final,
        b'<title>Accela Citizen Access</title><form>Staff login<input type="password"></form>',
        "text/html",
    )
    fetch = FixtureFetcher({short: page, final: page})
    result = VerifyConnector().run(task(url=short, platform_guess=None), fetch)
    assert result.outcome == Outcome.BLOCKED
    assert result.verification.blocked
    assert result.verification.platform == "accela"
    assert [url for url, _ in fetch.calls] == [short, final]


def bulk_task(**overrides):
    return task(
        url=BASE + "/records.zip",
        platform_guess="bulk_file",
        finder=overrides.pop("finder", "finder-registry"),
        config=overrides.pop(
            "config",
            {
                "format": "zip",
                "urls": [BASE + "/records.zip", BASE + "/second.zip"],
                "bulk_review": {
                    "publisher": "City of Example",
                    "evidence_url": BASE + "/documentation",
                    "scope": "Permit IDs, types and issue dates in the documented archive",
                    "date_coverage": "Earliest complete year unknown",
                },
            },
        ),
        **overrides,
    )


def zip_body():
    from zipfile import ZipFile

    body = io.BytesIO()
    with ZipFile(body, "w") as archive:
        archive.writestr("permits.csv", "permit_id,issued_date\nP-1,2020-01-01\n")
    return body.getvalue()


@pytest.mark.parametrize("finder", ["finder-registry", "operator-declaration"])
def test_reviewed_bulk_validates_one_file_and_preserves_full_inventory(finder):
    declaration = bulk_task(finder=finder)
    url = declaration.params["url"]
    fetch = FixtureFetcher({url: fetched(url, zip_body(), "application/zip")})
    result = VerifyConnector().run(declaration, fetch)
    assert result.verification.status == "verified"
    assert result.verification.config == declaration.params["config"]
    assert len(result.verification.config["urls"]) == 2
    assert result.verification.earliest_date is None
    assert fetch.calls == [(url, None)]
    assert fetch.request_policies == ["published_data"]


@pytest.mark.parametrize("reviewed", [True, False])
def test_direct_pdf_requires_reviewed_publisher_and_scope(reviewed):
    declaration = bulk_task(
        finder="operator-declaration" if reviewed else "finder-socrata-catalog"
    )
    url = BASE + "/signed-decision.pdf"
    declaration.params["url"] = url
    declaration.params["config"].update(format="pdf", urls=[url])
    fetch = FixtureFetcher(
        {url: fetched(url, b"%PDF-1.7\nSigned certification\n%%EOF", "application/pdf")}
    )
    result = VerifyConnector().run(declaration, fetch)
    assert result.verification.status == ("verified" if reviewed else "needs_review")
    assert fetch.calls == ([(url, None)] if reviewed else [])
    if reviewed:
        assert result.verification.earliest_date is None
        assert fetch.request_policies == ["published_data"]


@pytest.mark.parametrize(
    "change",
    [
        {"publisher": "County of Elsewhere"},
        {"scope": ""},
        {"evidence_url": "file:///evidence"},
        {"publisher": None},
    ],
)
def test_bulk_review_requires_identity_scope_and_public_evidence(change):
    declaration = bulk_task()
    declaration.params["config"]["bulk_review"].update(change)
    fetch = FixtureFetcher({})
    result = VerifyConnector().run(declaration, fetch)
    assert result.verification.status == "needs_review"
    assert fetch.calls == []


def test_discovered_bulk_cannot_claim_a_review_marker():
    declaration = bulk_task(finder="finder-socrata-catalog")
    fetch = FixtureFetcher({})
    result = VerifyConnector().run(declaration, fetch)
    assert result.verification.status == "needs_review"
    assert fetch.calls == []


@pytest.mark.parametrize("body", [b"not a ZIP", b"<html>Maintenance</html>"])
def test_reviewed_bulk_still_rejects_invalid_file_envelope(body):
    declaration = bulk_task()
    url = declaration.params["url"]
    fetch = FixtureFetcher({url: fetched(url, body, "application/zip")})
    result = VerifyConnector().run(declaration, fetch)
    assert result.outcome == Outcome.BROKEN
    assert result.verification.status == "needs_review"


def test_bulk_review_is_bound_to_first_declared_url():
    declaration = bulk_task()
    declaration.params["config"]["urls"][0] = BASE + "/other.zip"
    fetch = FixtureFetcher({})
    assert (
        VerifyConnector().run(declaration, fetch).verification.status == "needs_review"
    )
    assert fetch.calls == []


def test_operator_declared_mock_probes_local_host_and_confirms_identity():
    url = "http://127.0.0.1:8123"
    fetch = FixtureFetcher(
        {
            url + "/search": fetched(
                url + "/search",
                {
                    "platform": "mock",
                    "total": 1,
                    "max_results": 10,
                    "records": [{"permit_id": "P-1", "permit_type": "building"}],
                    "issuer": "City of Example",
                    "earliest_date": "2020-01-01",
                },
            )
        }
    )
    result = VerifyConnector().run(
        task(
            url=url,
            platform_guess="mock",
            finder="operator-declaration",
        ),
        fetch,
    )
    assert result.verification.status == "verified"
    assert result.verification.config["base_url"] == url
    assert result.verification.earliest_date == "2020-01-01"
    assert len(fetch.calls) == 1


@pytest.mark.parametrize(
    "start,end",
    [
        ("2020-01-01", None),
        (None, "2026-11-30"),
        ("invalid", "2026-11-30"),
        ("2027-01-01", "2020-01-01"),
        ("2020-01-01", "2026-11-29"),
        ("2026-12-01", "2027-01-01"),
    ],
)
def test_reviewed_bulk_rejects_incomplete_or_insufficient_bounds(
    monkeypatch, start, end
):
    monkeypatch.setenv("BACKFILL_AS_OF", "2026-11-30")
    declaration = bulk_task()
    declaration.params["config"]["bulk_review"].update(date_from=start, date_to=end)
    fetch = FixtureFetcher({})
    result = VerifyConnector().run(declaration, fetch)
    assert result.verification.status == "needs_review"
    assert result.verification.earliest_date is None
    assert fetch.calls == []


def test_reviewed_bulk_exposes_only_explicit_coverage_start(monkeypatch):
    monkeypatch.setenv("BACKFILL_AS_OF", "2024-06-30")
    declaration = bulk_task()
    declaration.params["config"]["bulk_review"].update(
        date_from="2010-01-01",
        date_to="2024-06-30",
    )
    url = declaration.params["url"]
    fetch = FixtureFetcher({url: fetched(url, zip_body(), "application/zip")})
    result = VerifyConnector().run(declaration, fetch)
    assert result.verification.status == "verified"
    assert result.verification.earliest_date == "2010-01-01"


def test_reviewed_partial_bulk_preserves_its_actual_end(monkeypatch):
    monkeypatch.setenv("BACKFILL_AS_OF", "2024-06-30")
    declaration = bulk_task()
    declaration.params["config"]["bulk_review"].update(
        date_from="2024-01-01",
        date_to="2024-06-28",
        history_gap="Last two days have not been published",
    )
    url = declaration.params["url"]
    fetch = FixtureFetcher({url: fetched(url, zip_body(), "application/zip")})
    verified = VerifyConnector().run(declaration, fetch).verification
    assert verified.status == "verified"
    assert verified.latest_date.isoformat() == "2024-06-28"


def test_reviewed_bulk_infers_single_file_extension():
    declaration = bulk_task()
    declaration.params["config"].pop("format")
    declaration.params["config"].pop("urls")
    url = declaration.params["url"]
    declaration.params["config"]["url"] = url
    fetch = FixtureFetcher({url: fetched(url, zip_body(), "application/zip")})
    assert VerifyConnector().run(declaration, fetch).verification.status == "verified"


@pytest.fixture
def disabled_vendors(monkeypatch):
    """Exercise the shared policy without requiring production infrastructure."""
    from importlib import import_module

    policy = SimpleNamespace(
        disabled_platforms=frozenset({"accela", "energov", "opengov"}),
    )

    def disabled(settings, connectors):
        return policy.disabled_platforms.intersection(c.platform for c in connectors)

    for module in ("permits.discovery.verify", "permits.connectors.registry"):
        monkeypatch.setattr(import_module(module), "disabled_platforms", disabled)
    return policy


@pytest.mark.parametrize(
    "platform,url,guess",
    [
        ("accela", "https://aca-prod.accela.com/EXAMPLE/", None),
        ("accela", "https://aca.accela.com/EXAMPLE/permits.csv", None),
        ("energov", "https://example-energovweb.tylerhost.net/apps/selfservice/", None),
        ("opengov", "https://example.viewpointcloud.com/", None),
        ("opengov", "https://example.portal.opengov.com/", None),
        ("accela", "https://permits.example.gov/", "accela"),
        ("energov", "https://permits.example.gov/", "energov"),
        ("opengov", "https://permits.example.gov/", "opengov"),
    ],
)
def test_disabled_vendor_short_circuits_before_http(
    disabled_vendors, platform, url, guess
):
    fetch = FixtureFetcher({})
    result = VerifyConnector().run(task(url=url, platform_guess=guess), fetch)
    assert result.verification.status == "needs_review"
    assert result.verification.platform == platform
    assert "disabled" in result.verification.reason
    assert fetch.calls == []


@pytest.mark.parametrize(
    "platform,marker", [("accela", "Accela Citizen Access"), ("energov", "EnerGov")]
)
def test_disabled_self_hosted_fingerprint_never_probes_injected_connector(
    disabled_vendors, platform, marker
):
    from unittest.mock import Mock

    url = "https://permits.example.gov/"
    connector = Mock(platform=platform)
    fetch = FixtureFetcher({url: fetched(url, marker.encode(), "text/html")})
    result = VerifyConnector(connectors={platform: connector}).run(
        task(url=url, platform_guess=None), fetch
    )
    assert result.verification.status == "needs_review"
    assert result.verification.platform == platform
    assert "disabled" in result.verification.reason
    assert fetch.calls == [(url, None)]
    connector.probe.assert_not_called()


def test_fingerprint_accepts_staff_login_next_to_a_public_listing(disabled_vendors):
    url = "https://example.gov/building"
    page = b"""<html><header><form><input type="password"></form></header>
        <p>Accela Citizen Access</p>
        <a href="/permits/2020">Published building permits</a></html>"""
    fetch = FixtureFetcher({url: fetched(url, page, "text/html")})
    result = VerifyConnector().run(task(url=url, platform_guess=None), fetch)
    assert result.verification.platform == "accela"
    assert "disabled" in result.verification.reason


def test_disabled_policy_preserves_ambiguous_page_decision(disabled_vendors):
    url = "https://permits.example.gov/"
    fetch = FixtureFetcher(
        {url: fetched(url, b"EnerGov Accela Citizen Access", "text/html")}
    )
    result = VerifyConnector().run(task(url=url, platform_guess=None), fetch)
    assert result.outcome == Outcome.DONE
    assert result.verification.status == "needs_review"
    assert result.verification.reason == "No unambiguous platform fingerprint"
    assert fetch.calls == [(url, None)]
    assert fetch.saved == [url]


@pytest.mark.parametrize("platform", ["accela", "energov", "opengov"])
def test_exported_verify_respects_disabled_policy(disabled_vendors, platform):
    from unittest.mock import Mock

    from permits.discovery.verify import verify

    connector = Mock(platform=platform)
    result = verify(
        SimpleNamespace(url="https://permits.example.gov/"), None, connector, None
    )
    assert not result.ok
    assert result.platform == platform
    assert "disabled" in result.notes
    connector.probe.assert_not_called()


def test_disabled_policy_keeps_nonvendor_verification(disabled_vendors):
    result = VerifyConnector().run(task(), fetcher())
    assert result.verification.status == "verified"
    assert result.verification.platform == "socrata"


def test_registry_filters_disabled_default_and_injected_connectors(disabled_vendors):
    from permits.connectors import accela, energov
    from permits.connectors.mock import MockConnector
    from permits.connectors.registry import build_registry

    registry = build_registry()
    assert not disabled_vendors.disabled_platforms.intersection(registry)
    assert {"mock", "bulk_file", "socrata", "arcgis", "ckan"} <= registry.keys()
    assert build_registry([accela, energov, opengov, MockConnector()]).keys() == {
        "mock"
    }
    with pytest.raises(ValueError, match="Duplicate connector platform: accela"):
        build_registry([accela, accela])


def test_empty_policy_keeps_vendors_available(disabled_vendors):
    from permits.connectors.registry import build_registry

    disabled_vendors.disabled_platforms = frozenset()
    assert {"accela", "energov", "opengov"} <= build_registry().keys()


def test_injected_vendor_cannot_bypass_policy_under_another_mapping_key(
    disabled_vendors,
):
    from unittest.mock import Mock

    connector = Mock(platform="accela")
    fetch = FixtureFetcher({})
    result = VerifyConnector(connectors={"socrata": connector}).run(task(), fetch)
    assert result.verification.status == "needs_review"
    assert result.verification.platform == "accela"
    assert fetch.calls == []
    connector.probe.assert_not_called()
