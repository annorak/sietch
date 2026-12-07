"""Offline reviewed rule and taxonomy validation."""

from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import ValidationError

from permits.core.models import Issuer
from permits.core.yaml import parse_yaml
from permits.db.taxonomy import Taxonomy, load_taxonomy
from permits.discovery.rules import StateRules, expected_permit_types, load_rules


@pytest.fixture
def issuer():
    return Issuer(
        issuer_id="xx-city",
        level="local",
        kind="municipality",
        name="Example City",
        state_code="XX",
        census_gov_id=None,
        fips_place=None,
        fips_county=None,
        population=None,
        website=None,
        parent_issuer_id=None,
        seed_source="fixture",
        created_at=datetime.now(UTC),
    )


@pytest.fixture
def xx_rules():
    return StateRules.model_validate(
        {
            "state": "XX",
            "rules": [
                {
                    "when": {"kind": "municipality", "in_building_permit_survey": True},
                    "expect": ["building", "electrical"],
                },
                {
                    "when": {"name_contains": "EXAMPLE"},
                    "expect": ["zoning_permit"],
                    "note": "Reviewed https://example.test/authority",
                },
            ],
            "not_applicable": [
                {
                    "when": {"kind": "municipality"},
                    "permit_types": ["electrical"],
                }
            ],
        }
    )


def test_predicates_and_exclusion_precedence(issuer, xx_rules):
    assert expected_permit_types(issuer, xx_rules, in_building_permit_survey=True) == {
        "building",
        "zoning_permit",
    }
    assert expected_permit_types(issuer, xx_rules, in_building_permit_survey=False) == {
        "zoning_permit",
    }
    issuer = Issuer(**{**vars(issuer), "state_code": "YY"})
    assert (
        expected_permit_types(issuer, xx_rules, in_building_permit_survey=True) == set()
    )


@pytest.mark.parametrize(
    "predicate",
    [
        {},
        {"typo": "municipality"},
        {"kind": "city"},
        {"kind": None},
        {"in_building_permit_survey": "true"},
        {"name_contains": " "},
    ],
)
def test_invalid_predicates_rejected(predicate):
    with pytest.raises(ValidationError):
        StateRules.model_validate(
            {
                "state": "XX",
                "rules": [
                    {"when": predicate, "expect": ["building"]},
                ],
            }
        )


@pytest.mark.parametrize("codes", [["unknown"], ["building", "building"]])
def test_codes_checked_against_taxonomy(codes):
    rules = StateRules.model_validate(
        {
            "state": "XX",
            "rules": [
                {"when": {"kind": "municipality"}, "expect": codes},
            ],
        }
    )
    with pytest.raises(ValueError):
        rules.validate_codes({"building"})


def test_filename_state_and_templates(tmp_path, xx_rules):
    import yaml

    (tmp_path / "TEMPLATE.yaml.example").write_text("not a rules file")
    assert load_rules(tmp_path, {"building"}) == {}
    (tmp_path / "YY.yaml").write_text(
        yaml.safe_dump(xx_rules.model_dump(exclude_none=True))
    )
    with pytest.raises(ValueError, match="filename must match"):
        load_rules(tmp_path, {"building", "electrical", "zoning_permit"})


def test_existing_taxonomy_includes_federal_permit_types():
    taxonomy = load_taxonomy(Path("config/taxonomy.yaml"))
    assert len(taxonomy.codes) == 48
    assert {
        "liquor_premises",
        "alcohol_basic_permit",
        "marine_mammal_incidental_take",
        "eagle_take_permit",
        "offshore_development_plan",
    } <= taxonomy.codes
    assert taxonomy.version == 1


@pytest.mark.parametrize(
    "mutation", ["duplicate", "bad_code", "unknown", "version", "review"]
)
def test_taxonomy_rejects_invalid_data(mutation):
    data = load_taxonomy(Path("config/taxonomy.yaml")).model_dump()
    types = data["families"]["building_trades"]["permit_types"]
    if mutation == "duplicate":
        types.append(types[0])
    elif mutation == "bad_code":
        types[0]["code"] = "Building permit"
    elif mutation == "unknown":
        data["unrecognized"] = []
    elif mutation == "version":
        data["version"] = 2
    else:
        data["review"] = [{"name": "Unclear", "proposed_decision": " "}]
    with pytest.raises(ValidationError):
        Taxonomy.model_validate(data)


@pytest.mark.parametrize("version", [True, 1.0, "1", 0, 2])
def test_rules_version_is_strict(version):
    with pytest.raises(ValidationError):
        StateRules.model_validate({"state": "XX", "rules": [], "version": version})


@pytest.mark.parametrize(
    ("kind", "name", "in_bps", "expected"),
    [
        (
            "municipality",
            "Example City",
            True,
            {
                "building",
                "electrical",
                "plumbing",
                "mechanical",
                "demolition",
                "zoning_permit",
            },
        ),
        ("municipality", "Example City", False, set()),
        (
            "county",
            "Example County",
            True,
            {"building", "septic_onsite", "food_establishment"},
        ),
        ("county", "Example County", False, {"septic_onsite", "food_establishment"}),
        (
            "state_agency",
            "XX Department of Environmental Quality",
            False,
            {"npdes_discharge", "air_construction", "hazardous_waste_rcra"},
        ),
        ("state_agency", "XX Department of Agriculture", False, set()),
    ],
)
def test_project_section_10_3_example(issuer, kind, name, in_bps, expected):
    project = Path("PROJECT.md").read_text()
    section = project.split("### 10.3 Step 2:", 1)[1]
    example = section.split("```yaml\n", 1)[1].split("\n```", 1)[0]
    rules = StateRules.model_validate(parse_yaml(example.encode()))
    rules.validate_codes(load_taxonomy(Path("config/taxonomy.yaml")).codes)
    assert (
        expected_permit_types(
            replace(issuer, kind=kind, name=name),
            rules,
            in_building_permit_survey=in_bps,
        )
        == expected
    )


@pytest.mark.parametrize("body", ["state: XX\n", "state: XX\nrules: []\nrules: []\n"])
def test_truncated_or_duplicate_rules_are_not_an_empty_review(tmp_path, body):
    from yaml import YAMLError

    (tmp_path / "XX.yaml").write_text(body)
    with pytest.raises((ValidationError, YAMLError)):
        load_rules(tmp_path, {"building"})


def test_offline_validation_command_needs_no_settings_or_db(tmp_path):
    from typer.testing import CliRunner

    from permits.cli.cells import cells_app

    result = CliRunner().invoke(cells_app, ["validate", "--rules-dir", str(tmp_path)])
    assert result.exit_code == 0, result.output
    assert "48 permit types" in result.output
    (tmp_path / "XX.yaml").write_text("state: [malformed")
    result = CliRunner().invoke(cells_app, ["validate", "--rules-dir", str(tmp_path)])
    assert result.exit_code == 2, result.output


@pytest.fixture
def us_rules():
    return StateRules.model_validate(
        {
            "state": "US",
            "rules": [
                {
                    "when": {"in_building_permit_survey": True},
                    "expect": ["building"],
                    "note": "Census https://www.census.gov/construction/bps/about.html",
                }
            ],
        }
    )


def test_national_rules_apply_to_state_issuers(issuer, us_rules):
    assert expected_permit_types(issuer, us_rules, in_building_permit_survey=True) == {
        "building"
    }
    assert (
        expected_permit_types(issuer, us_rules, in_building_permit_survey=False)
        == set()
    )


@pytest.mark.parametrize("note", [None, "Research says no authority", " "])
def test_baseline_exclusion_requires_citation(tmp_path, us_rules, note):
    import yaml

    (tmp_path / "US.yaml").write_text(
        yaml.safe_dump(us_rules.model_dump(exclude_none=True))
    )
    (tmp_path / "XX.yaml").write_text(
        yaml.safe_dump(
            {
                "state": "XX",
                "rules": [],
                "not_applicable": [
                    {
                        "when": {"kind": "municipality"},
                        "permit_types": ["building"],
                        "note": note,
                    }
                ],
            }
        )
    )
    with pytest.raises(ValueError):
        load_rules(tmp_path, {"building"})


@pytest.mark.parametrize(
    "note",
    [
        "Zoning only https://example.test/authority",
        "Building permits belong to the county; statute: ORS 455.020",
    ],
)
def test_baseline_exclusion_accepts_url_or_statute(tmp_path, us_rules, note):
    import yaml

    (tmp_path / "US.yaml").write_text(
        yaml.safe_dump(us_rules.model_dump(exclude_none=True))
    )
    (tmp_path / "XX.yaml").write_text(
        yaml.safe_dump(
            {
                "state": "XX",
                "rules": [],
                "not_applicable": [
                    {
                        "when": {"kind": "municipality"},
                        "permit_types": ["building"],
                        "note": note,
                    }
                ],
            }
        )
    )
    assert set(load_rules(tmp_path, {"building"})) == {"US", "XX"}


def test_shipped_national_baseline_only_expects_building(issuer):
    rules = load_rules(
        Path("config/rules"), load_taxonomy(Path("config/taxonomy.yaml")).codes
    )
    assert expected_permit_types(
        issuer, rules["US"], in_building_permit_survey=True
    ) == {"building"}


def test_national_exclusions_also_need_evidence(tmp_path):
    (tmp_path / "US.yaml").write_text(
        "state: US\nrules: []\nnot_applicable:\n"
        "  - when: {kind: county}\n    permit_types: [building]\n"
    )
    with pytest.raises(ValueError, match="citation"):
        load_rules(tmp_path, {"building"})


@pytest.mark.parametrize(
    "note",
    [None, "Uncited national authority", "https://example.test/authority", "§abc"],
)
def test_national_expectations_require_reason_and_citation(tmp_path, us_rules, note):
    import yaml

    data = us_rules.model_dump(exclude_none=True)
    data["rules"][0]["note"] = note
    (tmp_path / "US.yaml").write_text(yaml.safe_dump(data))
    with pytest.raises(ValueError):
        load_rules(tmp_path, {"building"})
