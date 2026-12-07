"""Offline crt.sh shapes for exact reviewed public permit tenant hostnames."""

import copy
import io
import json
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import UUID

import pytest

from permits.core.discovery import FinderBudgetExceeded
from permits.core.models import Outcome, Source, Task
from permits.core.source_registry import RegistryEntry
from permits.discovery.finders.archive import ArchiveFinder
from permits.discovery.finders.certificates import CertificateFinder
from permits.discovery.fingerprints import load_fingerprints
from permits.fetch.errors import BlockedError, RateLimitedError
from permits.fetch.validators import check_content_type

pytestmark = pytest.mark.finder_fixture("finder-certificate-transparency")

HOSTNAME = "fixturetown.viewpointcloud.invalid"
FETCH_ID = UUID("00000000-0000-0000-0000-000000000123")
RULES = {
    "opengov": {
        "url_pattern": r"^https://[a-z0-9-]+\.(?:viewpointcloud\.invalid|portal\.opengov\.invalid)(?:/|$)"
    },
    "energov": {
        "url_pattern": r"^https://[a-z0-9-]+-energov(?:web|pub)\.tylerhost\.invalid/apps/selfservice(?:/|$)"
    },
    "accela": {"url_pattern": r"^https://aca-prod\.accela\.invalid/"},
}
CERTIFICATE = {
    "issuer_ca_id": 123,
    "issuer_name": "C=US, O=Fixture Certificate Authority, CN=Fixture Root CA",
    "common_name": HOSTNAME,
    "name_value": f"{HOSTNAME.upper()}.\nother.viewpointcloud.invalid",
    "id": 1001,
    "entry_timestamp": "2024-01-02T03:04:05.123",
    "not_before": "2024-01-01T00:00:00",
    "not_after": "2025-01-01T00:00:00",
    "serial_number": "000123",
    "result_count": 2,
}
CRT_RESPONSE = [
    CERTIFICATE,
    CERTIFICATE,
    {**CERTIFICATE, "id": 1002, "name_value": "*.viewpointcloud.invalid"},
    {**CERTIFICATE, "id": 1003, "name_value": HOSTNAME + ".attacker.invalid"},
    {**CERTIFICATE, "id": 1004, "not_after": "2021-01-01T00:00:00"},
]


def reviewed_entry(**changes):
    return RegistryEntry.model_validate(
        {
            "issuer_id": "fixture-town",
            "url": f"https://{HOSTNAME}/records?tab=permits",
            "platform": "opengov",
            "config": {"portal_setting": "retained"},
            "cells": [
                {"issuer_id": "fixture-town", "permit_type": "building"},
                {"issuer_id": "served-town", "permit_type": "electrical"},
            ],
            **changes,
        }
    )


def fixture_fetch(document=CRT_RESPONSE, *, content_type="application/json"):
    body = document if isinstance(document, bytes) else json.dumps(document).encode()
    fetch = Mock()

    def get(url, *, params, validate, expected_content_type):
        check_content_type(content_type, expected_content_type)
        stream = io.BytesIO(body)
        validate(stream)
        return SimpleNamespace(
            body=stream,
            final_url=url,
            fetch_id=FETCH_ID,
            sha256=sha256(body).hexdigest(),
            s3_key="raw/sha256/fixture",
        )

    fetch.get.side_effect = get
    return fetch


@pytest.mark.parametrize("finder_class", [CertificateFinder, ArchiveFinder])
def test_index_plans_reviewed_etrakit_publication(finder_class):
    entry = reviewed_entry(
        platform="etrakit", url="https://balh-trk.aspgov.com/eTRAKiT/"
    )
    finder = finder_class([entry], load_fingerprints())
    (spec,) = finder.plan(Mock(spec=Source))
    assert spec.kind == "index_publication"
    assert spec.params["publication"]["url"] == entry.url


def run(document=CRT_RESPONSE, **fetch_options):
    entry = reviewed_entry()
    finder = CertificateFinder([entry], RULES)
    fetch = fixture_fetch(document, **fetch_options)
    (spec,) = finder.plan(Mock(spec=Source))
    task = Mock(spec=Task, kind=spec.kind, params=spec.params)
    return finder.run(task, fetch), fetch


def test_exact_reviewed_hostname_retains_attribution_and_raw_evidence():
    result, fetch = run()
    entry = reviewed_entry()
    assert result.outcome == Outcome.DONE
    (candidate,) = result.candidates
    assert candidate.url == entry.url
    assert candidate.finder == CertificateFinder.platform
    assert candidate.issuer_id == entry.issuer_id
    assert candidate.platform_guess == entry.platform
    assert candidate.cells == [
        (cell.issuer_id, cell.permit_type) for cell in entry.cells
    ]
    assert candidate.config["portal_setting"] == "retained"
    assert candidate.config["discovery_evidence"] == {
        key: value
        for key, value in result.finder_report.items()
        if key != "observations"
    }
    assert (
        result.finder_report["observations"][0]["evidence_urls"]
        == candidate.evidence_urls
    )
    assert result.finder_report["certificate_ids"] == [1001, 1004]
    assert result.finder_report["fetch_id"] == str(FETCH_ID)
    assert (
        result.finder_report["sha256"]
        == sha256(json.dumps(CRT_RESPONSE).encode()).hexdigest()
    )
    assert result.finder_report["row_counts"] == {
        "matched": 2,
        "duplicate": 1,
        "wildcard_only": 1,
        "unrelated": 1,
    }
    assert result.finder_report["rows"] == 5
    assert result.finder_report["wildcard_names"] == ["*.viewpointcloud.invalid"]
    assert result.finder_report["query_url"] in candidate.evidence_urls
    fetch.get.assert_called_once()
    assert fetch.get.call_args.args == (CertificateFinder.endpoint,)
    assert fetch.get.call_args.kwargs["params"] == {
        "q": HOSTNAME,
        "match": "=",
        "output": "json",
    }


@pytest.mark.parametrize(
    "document",
    [[], [{**CERTIFICATE, "name_value": "*.viewpointcloud.invalid"}]],
)
def test_empty_and_wildcard_only_searches_keep_limitations_without_guesses(document):
    result, fetch = run(document)
    assert result.outcome == Outcome.DONE
    assert result.candidates == [] and result.next_tasks == []
    assert result.finder_report["certificate_ids"] == []
    assert "does not establish" in result.finder_report["limitations"][0]
    assert result.finder_report["fetch_id"] == str(FETCH_ID)
    fetch.get.assert_called_once()


def test_certificate_authority_and_common_name_do_not_establish_matching_identity():
    result, _ = run(
        [
            {
                **CERTIFICATE,
                "issuer_name": HOSTNAME,
                "common_name": HOSTNAME,
                "name_value": "unrelated.viewpointcloud.invalid",
            }
        ]
    )
    assert result.candidates == []
    assert result.finder_report["row_counts"]["unrelated"] == 1


def test_multiple_trailing_dots_are_not_an_exact_dns_identity():
    result, _ = run([{**CERTIFICATE, "name_value": HOSTNAME + ".."}])
    assert result.candidates == []
    assert result.finder_report["row_counts"]["unrelated"] == 1


@pytest.mark.parametrize(
    "document",
    [
        {"error": "database statement timeout"},
        b"<html><title>Service unavailable</title></html>",
        b"[",
        [None],
        [{"id": 1}],
        [{**CERTIFICATE, "id": True}],
        [{**CERTIFICATE, "id": "1"}],
        [{**CERTIFICATE, "id": -1}],
        [{**CERTIFICATE, "name_value": []}],
        [{**CERTIFICATE, "name_value": " "}],
        [CERTIFICATE, {"error": "partial result"}],
    ],
)
def test_invalid_service_json_never_becomes_an_empty_completed_search(document):
    result, _ = run(document)
    assert result.outcome == Outcome.BROKEN
    assert result.note and result.candidates == []


def test_wrong_content_type_is_rejected():
    result, _ = run(content_type="text/html")
    assert result.outcome == Outcome.BROKEN
    assert result.candidates == []


@pytest.mark.parametrize(
    ("error", "outcome"),
    [
        (FinderBudgetExceeded("request cap"), Outcome.CAPPED),
        (RateLimitedError("provider rate limit", retry_after_s=60), Outcome.RETRY),
        (BlockedError("provider challenge"), Outcome.BLOCKED),
    ],
)
def test_fetcher_failures_keep_shared_bounded_outcomes(error, outcome):
    finder = CertificateFinder([reviewed_entry()], RULES)
    (spec,) = finder.plan(Mock(spec=Source))
    fetch = Mock()
    fetch.get.side_effect = error
    result = finder.run(Mock(spec=Task, kind=spec.kind, params=spec.params), fetch)
    assert result.outcome == outcome
    assert result.candidates == []
    assert "Wildcard certificates" in result.finder_report["limitations"][0]
    fetch.get.assert_called_once()


def test_probe_queries_only_a_registered_reviewed_publication():
    entry = reviewed_entry()
    finder = CertificateFinder([entry], RULES)
    fetch = fixture_fetch()
    probe = finder.probe(entry.url, fetch)
    assert probe.ok and probe.reported_total == 2
    assert probe.issuer_hint is None
    fetch.get.assert_called_once()
    fetch.get.reset_mock()
    with pytest.raises(ValueError, match="reviewed"):
        finder.probe("https://unreviewed.viewpointcloud.invalid", fetch)
    fetch.get.assert_not_called()


def test_accela_shared_hosts_do_not_produce_tenant_corroboration():
    entry = reviewed_entry(
        platform="accela", url="https://aca-prod.accela.invalid/TOWN"
    )
    finder = CertificateFinder([entry], RULES)
    (spec,) = finder.plan(Mock(spec=Source))
    fetch = Mock(spec=[])
    result = finder.run(Mock(kind=spec.kind, params=spec.params), fetch)
    assert not result.candidates and result.finder_report["eligible_publications"] == 0
    assert result.finder_report["limitations"]


@pytest.mark.parametrize(
    ("platform", "url"),
    [
        ("iworq", "https://portal.iworq.net/FORTMYERSBEACH/permits/600"),
        (
            "citizenserve",
            "https://www6.citizenserve.com/Portal/PortalController?ctzPagePrefix=Portal_&Action=showHomePage&installationID=331",
        ),
        (
            "mygovernmentonline",
            "https://www.mgoconnect.org/cp/advanced-reporting/228/178?report=General+Permit+Search",
        ),
        ("bsaonline", "https://bsaonline.com/Home/MunicipalityHome?uid=728"),
    ],
)
def test_certificate_finder_does_not_query_shared_vendor_hosts(platform, url):
    entry = reviewed_entry(platform=platform, url=url)
    finder = CertificateFinder([entry], load_fingerprints())
    (spec,) = finder.plan(Mock(spec=Source))
    assert spec.kind == "index_skip"
    fetch = Mock(spec=[])
    result = finder.run(Mock(kind=spec.kind, params=spec.params), fetch)
    assert result.finder_report["eligible_publications"] == 0
    assert result.candidates == []


@pytest.mark.parametrize(
    "host", ["*.viewpointcloud.invalid", "%25.viewpointcloud.invalid"]
)
def test_reviewed_urls_cannot_introduce_wildcard_index_queries(host):
    entry = reviewed_entry(url=f"https://{host}/records")
    rules = copy.deepcopy(RULES)
    rules["opengov"]["url_pattern"] = r"^https://"
    finder = CertificateFinder([entry], rules)
    (spec,) = finder.plan(Mock(spec=Source))
    fetch = fixture_fetch()
    result = finder.run(Mock(spec=Task, kind=spec.kind, params=spec.params), fetch)
    assert result.outcome == Outcome.BROKEN
    fetch.get.assert_not_called()


# The labels describe each input independently of the hostname matcher. A dash
# means the certificate identities do not corroborate the reviewed publication.
MATCHING_HITS = """id|publication|identities|issuer|platform
c01|cedar|cedar.viewpointcloud.invalid|cedar-town|opengov
c02|cedar|CEDAR.VIEWPOINTCLOUD.INVALID|cedar-town|opengov
c03|cedar|cedar.viewpointcloud.invalid.|cedar-town|opengov
c04|cedar|extra.invalid;cedar.viewpointcloud.invalid|cedar-town|opengov
c05|cedar|*.viewpointcloud.invalid|-|-
c06|cedar|cedars.viewpointcloud.invalid|-|-
c07|cedar|child.cedar.viewpointcloud.invalid|-|-
c08|cedar|cedar.viewpointcloud.invalid.attacker.invalid|-|-
c09|cedar|https://cedar.viewpointcloud.invalid/|-|-
c10|cedar|maple.viewpointcloud.invalid|-|-
l01|lake|lake.portal.opengov.invalid|lake-county|opengov
l02|lake|LAKE.PORTAL.OPENGOV.INVALID|lake-county|opengov
l03|lake|lake.portal.opengov.invalid.|lake-county|opengov
l04|lake|*.portal.opengov.invalid;lake.portal.opengov.invalid|lake-county|opengov
l05|lake|*.portal.opengov.invalid|-|-
l06|lake|lakes.portal.opengov.invalid|-|-
l07|lake|child.lake.portal.opengov.invalid|-|-
l08|lake|lake.portal.opengov.invalid.attacker.invalid|-|-
l09|lake|lake.portal.opengov.invalid/records|-|-
l10|lake|willow.portal.opengov.invalid|-|-
o01|oak|oak-energovweb.tylerhost.invalid|oak-city|energov
o02|oak|OAK-ENERGOVWEB.TYLERHOST.INVALID|oak-city|energov
o03|oak|oak-energovweb.tylerhost.invalid.|oak-city|energov
o04|oak|oak-energovweb.tylerhost.invalid;other.invalid|oak-city|energov
o05|oak|*.tylerhost.invalid|-|-
o06|oak|oaks-energovweb.tylerhost.invalid|-|-
o07|oak|child.oak-energovweb.tylerhost.invalid|-|-
o08|oak|oak-energovweb.tylerhost.invalid.attacker.invalid|-|-
o09|oak|oak-energovweb.tylerhost.invalid:443|-|-
o10|oak|pine-energovpub.tylerhost.invalid|-|-
p01|pine|pine-energovpub.tylerhost.invalid|pine-county|energov
p02|pine|PINE-ENERGOVPUB.TYLERHOST.INVALID|pine-county|energov
p03|pine|pine-energovpub.tylerhost.invalid.|pine-county|energov
p04|pine|other.invalid;pine-energovpub.tylerhost.invalid|pine-county|energov
p05|pine|*.tylerhost.invalid|-|-
p06|pine|pines-energovpub.tylerhost.invalid|-|-
p07|pine|child.pine-energovpub.tylerhost.invalid|-|-
p08|pine|pine-energovpub.tylerhost.invalid.attacker.invalid|-|-
p09|pine|user@pine-energovpub.tylerhost.invalid|-|-
p10|pine|oak-energovweb.tylerhost.invalid|-|-
m01|maple|maple.viewpointcloud.invalid|maple-town|opengov
m02|maple|MAPLE.VIEWPOINTCLOUD.INVALID|maple-town|opengov
m03|maple|maple.viewpointcloud.invalid.|maple-town|opengov
m04|maple|maple.viewpointcloud.invalid;*.viewpointcloud.invalid|maple-town|opengov
m05|maple|*.viewpointcloud.invalid|-|-
m06|maple|maples.viewpointcloud.invalid|-|-
m07|maple|child.maple.viewpointcloud.invalid|-|-
m08|maple|maple.viewpointcloud.invalid.attacker.invalid|-|-
m09|maple|maple.viewpointcloud.invalid?certificate=1|-|-
m10|maple|cedar.viewpointcloud.invalid|-|-
w01|willow|willow.portal.opengov.invalid|willow-town|opengov
w02|willow|WILLOW.PORTAL.OPENGOV.INVALID|willow-town|opengov
w03|willow|willow.portal.opengov.invalid.|willow-town|opengov
w04|willow|extra.invalid;willow.portal.opengov.invalid;extra.invalid|willow-town|opengov
w05|willow|*.portal.opengov.invalid|-|-
w06|willow|willows.portal.opengov.invalid|-|-
w07|willow|child.willow.portal.opengov.invalid|-|-
w08|willow|willow.portal.opengov.invalid.attacker.invalid|-|-
w09|willow|willow.portal.opengov.invalid#records|-|-
w10|willow|lake.portal.opengov.invalid|-|-
"""


def matching_scores():
    from csv import DictReader

    from finder_matching import score_labels

    publications = {
        "cedar": (
            "cedar-town",
            "https://cedar.viewpointcloud.invalid/records",
            "opengov",
        ),
        "lake": (
            "lake-county",
            "https://lake.portal.opengov.invalid/records",
            "opengov",
        ),
        "oak": (
            "oak-city",
            "https://oak-energovweb.tylerhost.invalid/apps/selfservice",
            "energov",
        ),
        "pine": (
            "pine-county",
            "https://pine-energovpub.tylerhost.invalid/apps/selfservice",
            "energov",
        ),
        "maple": (
            "maple-town",
            "https://maple.viewpointcloud.invalid/records",
            "opengov",
        ),
        "willow": (
            "willow-town",
            "https://willow.portal.opengov.invalid/records",
            "opengov",
        ),
    }
    entries = {
        key: reviewed_entry(
            issuer_id=issuer_id,
            url=url,
            platform=platform,
            cells=[{"issuer_id": issuer_id, "permit_type": "building"}],
        )
        for key, (issuer_id, url, platform) in publications.items()
    }
    finder = CertificateFinder(list(entries.values()), RULES)
    expected = {"issuer": set(), "platform": set()}
    predicted = {"issuer": set(), "platform": set()}
    rows = list(DictReader(io.StringIO(MATCHING_HITS), delimiter="|"))
    ids = {row["id"] for row in rows}
    assert len(ids) == len(rows) and len(ids) >= 50
    for number, row in enumerate(rows, 1):
        entry = entries[row["publication"]]
        document = [
            {
                **CERTIFICATE,
                "id": number,
                "name_value": row["identities"].replace(";", "\n"),
            }
        ]
        result = finder.run(
            Mock(
                spec=Task,
                kind="index_publication",
                params={"publication": entry.model_dump(mode="json")},
            ),
            fixture_fetch(document),
        )
        assert result.outcome == Outcome.DONE, result.note
        for field, labels in expected.items():
            if row[field] != "-":
                labels.add((row["id"], row[field]))
        for candidate in result.candidates:
            predicted["issuer"].add((row["id"], candidate.issuer_id))
            predicted["platform"].add((row["id"], candidate.platform_guess))
    return score_labels(finder.platform, ids, expected, predicted)


def test_hand_labeled_certificate_matching_corpus():
    scores = matching_scores()
    assert "60 labeled hits" in scores
