import csv
import io

import pytest

from permits.discovery.websites import match_websites


def registry(*rows):
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(
        [
            "Domain name",
            "Domain type",
            "Organization name",
            "Suborganization name",
            "City",
            "State",
            "Security contact email",
        ]
    )
    writer.writerows(rows)
    return output.getvalue().encode()


def city(identifier="city", name="City of Example", state="CA", website=None):
    return identifier, "local", "municipality", state, name, website


def domain(name="example.gov", organization="Example", locality="Example", state="CA"):
    return name, "City", organization, "", locality, state, ""


def test_matches_city_name_state_and_kind():
    issuers = [
        city(),
        city("other-state", state="TX"),
        ("county", "local", "county", "CA", "Example County", None),
    ]
    assert match_websites(issuers, registry(domain())) == {
        "city": "https://example.gov"
    }


def test_preserves_existing_websites():
    assert (
        match_websites([city(website="https://original.test")], registry(domain()))
        == {}
    )


def test_incomplete_identity_skips_only_that_row():
    data = registry(
        domain(),
        domain("missingstate.gov", state=""),
        domain("missingorg.gov", organization=""),
        domain("missingcity.gov", locality=""),
    )
    assert match_websites([city()], data) == {"city": "https://example.gov"}


@pytest.mark.parametrize(
    "rows",
    [
        [domain(), domain("examplecity.gov")],
        [domain(locality="Elsewhere")],
        [domain(organization="Example Water Authority")],
    ],
)
def test_does_not_guess(rows):
    assert match_websites([city()], registry(*rows)) == {}


def test_duplicate_rows_are_harmless_but_duplicate_issuers_are_ambiguous():
    data = registry(domain(), domain())
    assert match_websites([city()], data) == {"city": "https://example.gov"}
    assert match_websites([city(), city("duplicate")], data) == {}


def test_ambiguous_domain_owner_is_not_attached():
    assert (
        match_websites(
            [city()],
            registry(domain(), domain(organization="Elsewhere", locality="Elsewhere")),
        )
        == {}
    )


def test_suborganization_does_not_become_the_city_site():
    assert (
        match_websites(
            [city()],
            registry(
                (
                    "example.gov",
                    "City",
                    "Example",
                    "Water Department",
                    "Example",
                    "CA",
                    "",
                )
            ),
        )
        == {}
    )


def test_federal_agency_and_state_suborganization():
    issuers = [
        (
            "epa",
            "federal",
            "federal_agency",
            None,
            "Environmental Protection Agency",
            None,
        ),
        ("water", "state", "state_agency", "CA", "Water Board", None),
    ]
    data = registry(
        (
            "epa.gov",
            "Federal - Executive",
            "Environmental Protection Agency",
            "",
            "Washington",
            "DC",
            "",
        ),
        (
            "water.gov",
            "State or territory",
            "State of California",
            "Water Board",
            "Sacramento",
            "CA",
            "",
        ),
    )
    assert match_websites(issuers, data) == {
        "epa": "https://epa.gov",
        "water": "https://water.gov",
    }


@pytest.mark.parametrize(
    "data",
    [
        b"not,cisa\n",
        b"",
        registry(domain()) + b'"unclosed',
        registry(domain("https://example.gov")),
        registry(domain(state="California")),
        registry(domain()) + b"extra,columns\n",
    ],
)
def test_rejects_malformed_csv(data):
    with pytest.raises(ValueError):
        match_websites([city()], data)
