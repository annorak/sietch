"""Offline fixtures exercise the published seed shapes and identity rules."""

import io
import zipfile
from pathlib import Path

import pytest
from openpyxl import Workbook

from permits.discovery.issuers import (
    BPSIndex,
    BPSPlace,
    parse_bps,
    parse_census,
    parse_federal,
    parse_research,
    parse_tribes,
)

SEEDS = Path(__file__).parent / "fixtures" / "seeds"


def test_census_supported_types_fips_and_slugs():
    issuers = parse_census((SEEDS / "census-puf.csv").read_bytes(), "census:hash")
    assert [i.issuer_id for i in issuers[:3]] == [
        "us-ok-city-tulsa",
        "us-ct-town-tolland",
        "us-ok-county-tulsa",
    ]
    assert issuers[1].state_code == "CT"
    assert issuers[1].fips_county == "013"
    assert all(i.seed_source == "census:hash" for i in issuers)


def test_zip_workbook_real_census_layout():
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = "General Purpose"
    worksheet.append(
        [
            "CENSUS_ID_PID6",
            "UNIT_NAME",
            "UNIT_TYPE",
            "STATE",
            "FIPS_STATE",
            "FIPS_COUNTY",
            "FIPS_PLACE",
            "WEB_ADDRESS",
        ]
    )
    worksheet.append(
        [
            "000001",
            "CITY OF SAMPLE",
            "2 - MUNICIPAL",
            None,
            "09",
            "001",
            "00001",
            "contact@example.invalid",
        ]
    )
    workbook.create_sheet("School District").append(["irrelevant"])
    out = io.BytesIO()
    workbook.save(out)
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as zipped:
        zipped.writestr("Govt_Units_2025_Final.xlsx", out.getvalue())
        zipped.writestr("documentation.pdf", b"PDF")
    (issuer,) = parse_census(archive.getvalue(), "census:hash")
    assert (
        issuer.census_gov_id,
        issuer.fips_place,
        issuer.state_code,
        issuer.website,
    ) == ("000001", "00001", "CT", None)


def test_match_fips_first_then_name_and_state():
    issuers = parse_census((SEEDS / "census-puf.csv").read_bytes(), "seed")
    index = BPSIndex(issuers)
    places = parse_bps((SEEDS / "bps.csv").read_bytes())
    assert index.match(places[0]) == (issuers[0], "fips")
    assert index.match(places[1]) == (issuers[1], "name")
    assert index.match(places[2]) == (None, "unmatched")
    assert index.match(BPSPlace("Tulsa county", "OK", None, "143")) == (
        issuers[2],
        "fips",
    )
    assert index.match(
        BPSPlace("Tulsa County Unincorporated Area", "OK", None, "143")
    ) == (issuers[2], "fips")
    assert index.match(BPSPlace("Tulsa town", "OK", None, "143")) == (None, "unmatched")
    assert index.match(BPSPlace("Tulsa", "CA", "75000", "143")) == (None, "unmatched")


def test_st_saint_and_ambiguity_are_conservative():
    issuer = parse_census((SEEDS / "census-puf.csv").read_bytes(), "seed")[0]
    saint = issuer.model_copy(
        update={"name": "CITY OF SAINT CLOUD", "fips_place": "00001"}
    )
    assert BPSIndex([saint]).match(BPSPlace("St. Cloud", "OK", None, None))[0] == saint
    duplicate = saint.model_copy(update={"issuer_id": "other"})
    assert BPSIndex([saint, duplicate]).match(
        BPSPlace("St. Cloud", "OK", "00001", None)
    ) == (None, "ambiguous_fips")


def test_real_bps_two_header_rows():
    body = b"Survey,State,6-Digit,County,Census Place,FIPS Place,FIPS MCD,Pop,CSA,CBSA,Footnote,Central,Zip,Region,Division,Number of,Place\nDate,Code,ID,Code,Code,Code,Code,,,,,,,,,,Name\n \n2025,09,000001,013,1234,76290,00000,,,,,,,,,,Tolland town\n"
    assert parse_bps(body) == [BPSPlace("Tolland town", "CT", "76290", "013", "000001")]


def test_federal_workbook_and_unmapped_review():
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.append(["Environmental Review and Authorization Inventory"])
    worksheet.append(
        ["Permit/Review", "Responsible Agency", "Responsible Bureau/Department/Office"]
    )
    worksheet.append(["Clean Water Act", "EPA", None])
    worksheet.append(["Section 404 Clean Water Act", "US Army", "USACE ‐ Regulatory"])
    worksheet.append(
        ["Section 404 Clean Water Act", "United States Army Corps of Engineers", None]
    )
    worksheet.append(["Unknown title", "DOE", None])
    worksheet.append(["Complex authority", "Several federal and state agencies", None])
    body = io.BytesIO()
    workbook.save(body)
    parsed = parse_federal(
        body.getvalue(),
        "federal:hash",
        {
            "clean water act": ["npdes_discharge"],
            "Section 404 Clean Water Act": ["wetlands_404"],
        },
        {"npdes_discharge", "wetlands_404"},
    )
    army = next(
        i for i in parsed.issuers if i.issuer_id == "us-federal-agency-us-army-usace"
    )
    assert army.permit_types == ("wetlands_404",)
    corps = next(i for i in parsed.issuers if i.issuer_id == "us-federal-agency-usace")
    assert corps.permit_types == ("wetlands_404",)
    assert len(parsed.issuers) == 4
    assert parsed.issuers[0].permit_types == ("npdes_discharge",)
    assert parsed.unmapped_titles == {"Unknown title"}
    assert parsed.unresolved_authorities == {"Several federal and state agencies"}


def test_tribal_xml_not_notice_prose():
    issuers = parse_tribes((SEEDS / "tribes.xml").read_bytes(), "tribes:hash")
    assert [(i.name, i.state_code) for i in issuers] == [
        ("Example Nation", None),
        ("Example Native Village", "AK"),
    ]


def test_tribal_notes_do_not_change_identity_or_count_joint_entities_as_tribes():
    seed = b"""<NOTICE><HD>Native Entities Within the State of Alaska</HD>
      <FP>Arctic Village (See Native Village of Venetie Tribal Government)</FP>
      <FP>Native Village of Venetie Tribal Government (Arctic Village and Village of Venetie)</FP>
      <FP>Example Tribe (previously listed as Example Community)</FP></NOTICE>"""
    assert [(i.issuer_id, i.kind) for i in parse_tribes(seed, "notice")] == [
        ("us-tribe-arctic-village", "tribe"),
        ("us-tribe-native-village-of-venetie-tribal-government", "tribal_organization"),
        ("us-tribe-example-tribe", "tribe"),
    ]


def test_research_owners_and_types():
    (issuer,) = parse_research(SEEDS / "agencies")
    assert issuer.issuer_id == "us-ca-agency-example"
    assert issuer.permit_types == ("building",)
    assert issuer.seed_source.startswith("research:CA:sha256:")
    assert str(SEEDS) not in issuer.seed_source


@pytest.mark.parametrize(
    "parser,body",
    [
        (parse_census, b"name\nwrong"),
        (parse_census, b"<html>error</html>"),
        (parse_tribes, b"<NOTICE><P>not a list</P></NOTICE>"),
    ],
)
def test_malformed_seeds_are_rejected(parser, body):
    with pytest.raises(ValueError):
        parser(body, "seed")


def test_invalid_geographic_code_rejected():
    with pytest.raises(ValueError, match="geographic code"):
        parse_bps(b"name,state,fips_place\nExample,CA,not-fips\n")


def test_consolidated_city_county_name_match():
    issuers = parse_census((SEEDS / "census-puf.csv").read_bytes(), "seed")
    issuer, reason = BPSIndex(issuers).match(
        BPSPlace("San Francisco", "CA", None, "075")
    )
    assert issuer.issuer_id == "us-ca-city-san-francisco"
    assert reason == "name"
    assert BPSIndex(issuers).match(
        BPSPlace("San Francisco county", "CA", None, "075")
    ) == (None, "unmatched")


def test_malformed_published_bps_row_is_not_dropped():
    body = b"Survey,State,6-Digit\nDate,Code,ID\n2025,09\n"
    with pytest.raises(ValueError, match="row 3"):
        parse_bps(body)


def test_town_designation_survives_different_census_kind():
    issuer = parse_census((SEEDS / "census-puf.csv").read_bytes(), "seed")[1]
    town = issuer.model_copy(update={"kind": "municipality"})
    assert BPSIndex([town]).match(BPSPlace("Tolland township", "CT", None, "013")) == (
        None,
        "unmatched",
    )
    township = town.model_copy(
        update={"name": "TOLLAND TOWNSHIP", "issuer_id": "second"}
    )
    assert BPSIndex([town, township]).match(
        BPSPlace("Tolland township", "CT", None, "013")
    ) == (township, "name")


def test_name_fallback_cannot_override_conflicting_place_fips():
    issuer = parse_census((SEEDS / "census-puf.csv").read_bytes(), "seed")[0]
    assert BPSIndex([issuer]).match(BPSPlace("Tulsa", "OK", "00001", "143")) == (
        None,
        "unmatched",
    )
    missing_fips = issuer.model_copy(update={"fips_place": None})
    assert BPSIndex([missing_fips]).match(BPSPlace("Tulsa", "OK", "00001", "143")) == (
        missing_fips,
        "name",
    )
