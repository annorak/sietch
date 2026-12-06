"""Real Postgres behavior for durable expected cell generation."""

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import psycopg
import pytest
import typer
from pydantic import SecretStr
from typer.testing import CliRunner

from permits.cli.cells import cells_app, generate_cells, report_cells
from permits.db.taxonomy import upsert_permit_types
from permits.discovery.rules import StateRules

pytest_plugins = ("test_migrations", "test_rules")
FINAL = [
    "covered",
    "partial",
    "blocked",
    "no_online_source",
    "requested",
    "received",
    "not_public",
    "not_applicable",
]


@pytest.fixture
def registry(db, database_url):
    db.execute(
        "UPDATE issuers SET state_code='XX', name='Example City' WHERE issuer_id='city'"
    )
    db.execute("INSERT INTO issuer_bps VALUES ('city', %s)", ("a" * 64,))
    db.commit()
    upsert_permit_types(Path("config/taxonomy.yaml"), database_url)
    return db


def test_generation_idempotent_retirement_and_reintroduction(registry, xx_rules):
    assert generate_cells(registry, {"XX": xx_rules}) == {
        "added": 2,
        "reactivated": 0,
        "retired": 0,
    }
    before = registry.execute("SELECT * FROM cells ORDER BY permit_type").fetchall()
    assert generate_cells(registry, {"XX": xx_rules}) == {
        "added": 0,
        "reactivated": 0,
        "retired": 0,
    }
    assert (
        registry.execute("SELECT * FROM cells ORDER BY permit_type").fetchall()
        == before
    )
    # Missing file is uncertainty and preserves all progress.
    generate_cells(registry, {})
    assert (
        registry.execute("SELECT * FROM cells ORDER BY permit_type").fetchall()
        == before
    )
    empty = StateRules(state="XX", rules=[])
    assert generate_cells(registry, {"XX": empty})["retired"] == 2
    retired = registry.execute("SELECT evidence FROM cells").fetchall()
    assert "https://example.test/authority" in json.dumps(retired)
    assert generate_cells(registry, {"XX": xx_rules})["reactivated"] == 2
    assert registry.execute(
        "SELECT count(*) FROM cells WHERE retired_at IS NULL"
    ).fetchone() == (2,)


@pytest.mark.parametrize("status", FINAL)
def test_all_final_statuses_evidence_and_timestamps_untouched(
    registry, xx_rules, status
):
    generate_cells(registry, {"XX": xx_rules})
    registry.execute(
        "UPDATE cells SET status=%s, reason='reviewed', "
        "covered_from='2000-01-01', covered_to='2020-01-01', "
        'evidence=evidence || \'{"source":"https://example.test"}\'::jsonb',
        (status,),
    )
    before = registry.execute("SELECT * FROM cells ORDER BY permit_type").fetchall()
    generate_cells(registry, {"XX": StateRules(state="XX", rules=[])})
    generate_cells(registry, {"XX": xx_rules})
    assert (
        registry.execute("SELECT * FROM cells ORDER BY permit_type").fetchall()
        == before
    )


def test_explicit_assignments_generate_and_retire_without_rules(registry):
    registry.execute(
        "INSERT INTO issuer_permit_types VALUES ('city', 'building', 'fixture')"
    )
    assert generate_cells(registry, {})["added"] == 1
    registry.execute("DELETE FROM issuer_permit_types")
    assert generate_cells(registry, {})["retired"] == 1
    registry.execute(
        "INSERT INTO issuer_permit_types VALUES ('city', 'building', 'fixture')"
    )
    assert generate_cells(registry, {})["reactivated"] == 1


def test_explicit_authority_overrides_broad_negative(registry, xx_rules):
    registry.execute(
        "INSERT INTO issuer_permit_types VALUES ('city', 'electrical', 'fixture')"
    )
    assert generate_cells(registry, {"XX": xx_rules})["added"] == 3


def test_manual_nonfinal_cells_are_never_retired(registry):
    registry.execute(
        "INSERT INTO cells (issuer_id,permit_type) VALUES ('city','building')"
    )
    assert (
        generate_cells(registry, {"XX": StateRules(state="XX", rules=[])})["retired"]
        == 0
    )


def test_two_generators_are_idempotent(registry, database_url, xx_rules):
    registry.commit()

    def run():
        with psycopg.connect(database_url) as connection:
            return generate_cells(connection, {"XX": xx_rules})

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda _: run(), range(2)))
    assert sum(result["added"] for result in results) == 2
    assert registry.execute("SELECT count(*) FROM cells").fetchone() == (2,)


def test_sample_report_and_invalid_options(registry, database_url, xx_rules):
    generate_cells(registry, {"XX": xx_rules})
    registry.commit()
    app = typer.Typer()
    app.add_typer(cells_app, name="cells")
    app.command("report")(report_cells)
    runner = CliRunner()
    settings = SimpleNamespace(database_url=SecretStr(database_url))
    sampled = runner.invoke(app, ["cells", "sample", "--n", "1"], obj=settings)
    assert sampled.exit_code == 0, sampled.output
    assert len(json.loads(sampled.output)) == 1
    report = runner.invoke(
        app, ["report", "--by", "level", "--by", "state"], obj=settings
    )
    assert report.exit_code == 0, report.output
    assert json.loads(report.output) == [
        {"level": "local", "state": "XX", "status": "expected", "count": 2},
    ]
    assert (
        runner.invoke(app, ["cells", "sample", "--n", "0"], obj=settings).exit_code == 2
    )
    assert runner.invoke(app, ["report", "--by", "typo"], obj=settings).exit_code == 2
    generate_cells(registry, {"XX": StateRules(state="XX", rules=[])})
    registry.commit()
    assert (
        json.loads(runner.invoke(app, ["cells", "sample"], obj=settings).output) == []
    )
    assert json.loads(runner.invoke(app, ["report"], obj=settings).output) == []


def test_changed_authority_updates_proof_and_retains_unrelated_evidence(
    registry, xx_rules
):
    generate_cells(registry, {"XX": xx_rules})
    registry.execute(
        'UPDATE cells SET evidence=evidence || \'{"source":"https://example.test/kept"}\'::jsonb'
    )
    changed = xx_rules.model_copy(deep=True)
    changed.rules[1].note = "Revised https://example.test/revised"
    generate_cells(registry, {"XX": changed})
    evidence = registry.execute(
        "SELECT evidence FROM cells WHERE permit_type='zoning_permit'"
    ).fetchone()[0]
    assert evidence["source"] == "https://example.test/kept"
    assert "https://example.test/revised" in json.dumps(evidence["generation"])


def test_concurrent_finalization_prevents_retirement(registry, database_url, xx_rules):
    from threading import Event

    generate_cells(registry, {"XX": xx_rules})
    registry.commit()
    registry.execute("UPDATE cells SET status='covered'")
    before = registry.execute("SELECT * FROM cells ORDER BY permit_type").fetchall()
    started = Event()

    def regenerate():
        with psycopg.connect(database_url) as peer:
            started.set()
            return generate_cells(peer, {"XX": StateRules(state="XX", rules=[])})

    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(regenerate)
        assert started.wait(5)
        registry.commit()
        assert future.result(timeout=10)["retired"] == 0
    assert (
        registry.execute("SELECT * FROM cells ORDER BY permit_type").fetchall()
        == before
    )


def test_missing_file_preserves_rule_proof_when_assignment_also_exists(
    registry, xx_rules
):
    registry.execute(
        "INSERT INTO issuer_permit_types VALUES ('city','building','fixture')"
    )
    generate_cells(registry, {"XX": xx_rules})
    generate_cells(registry, {})
    registry.execute("DELETE FROM issuer_permit_types")
    assert generate_cells(registry, {})["retired"] == 0
    evidence = registry.execute(
        "SELECT evidence FROM cells WHERE permit_type='building'"
    ).fetchone()[0]
    assert evidence["generation"]["rules"][0]["expect"] == ["building", "electrical"]


def test_assignment_sources_are_independently_retained(registry):
    registry.execute(
        "INSERT INTO issuer_permit_types VALUES "
        "('city','building','inventory'),('city','building','research')"
    )
    assert generate_cells(registry, {})["added"] == 1
    registry.execute("DELETE FROM issuer_permit_types WHERE seed_source='inventory'")
    assert generate_cells(registry, {})["retired"] == 0
    evidence = registry.execute("SELECT evidence FROM cells").fetchone()[0]
    assert evidence["generation"]["assignment_sources"] == ["research"]


def test_national_rules_and_unknown_state_reporting(registry, database_url):
    registry.execute("UPDATE issuers SET level='tribal',kind='tribe',state_code=NULL")
    rules = StateRules.model_validate(
        {
            "state": "US",
            "rules": [
                {"when": {"kind": "tribe"}, "expect": ["building"]},
            ],
        }
    )
    assert generate_cells(registry, {"US": rules})["added"] == 1
    registry.commit()
    app = typer.Typer()
    app.command()(report_cells)
    runner = CliRunner()
    settings = SimpleNamespace(database_url=SecretStr(database_url))
    report = runner.invoke(app, ["--by", "state"], obj=settings)
    assert json.loads(report.output)[0]["state"] is None
    registry.execute("UPDATE issuers SET level='federal',kind='federal_agency'")
    registry.commit()
    report = runner.invoke(app, ["--by", "state"], obj=settings)
    assert json.loads(report.output)[0]["state"] == "US"


def test_national_baseline_real_cli_multistate(
    registry, database_url, tmp_path, us_rules
):
    import yaml

    from permits.discovery.issuers import STATE_FIPS

    registry.execute("DELETE FROM issuer_bps")
    jurisdictions = sorted(STATE_FIPS.values())
    kinds = ["municipality", "county", "township"]
    with registry.cursor() as cursor:
        cursor.executemany(
            "INSERT INTO issuers(issuer_id,level,kind,name,state_code,seed_source) "
            "VALUES (%s,'local',%s,%s,%s,'fixture')",
            [
                (state.lower(), kinds[index % 3], f"Fixture {state}", state)
                for index, state in enumerate(jurisdictions)
            ],
        )
        cursor.executemany(
            "INSERT INTO issuer_bps VALUES (%s,%s)",
            [(state.lower(), "b" * 64) for state in jurisdictions],
        )
    registry.commit()
    (tmp_path / "US.yaml").write_text(
        yaml.safe_dump(us_rules.model_dump(exclude_none=True))
    )
    settings = SimpleNamespace(database_url=SecretStr(database_url))
    runner = CliRunner()
    first = runner.invoke(
        cells_app, ["generate", "--rules-dir", str(tmp_path)], obj=settings
    )
    assert first.exit_code == 0, first.output
    assert json.loads(first.output) == {"added": 56, "retired": 0, "reactivated": 0}
    before = registry.execute("SELECT * FROM cells ORDER BY issuer_id").fetchall()
    registry.commit()
    second = runner.invoke(
        cells_app, ["generate", "--rules-dir", str(tmp_path)], obj=settings
    )
    assert second.exit_code == 0, second.output
    assert json.loads(second.output) == {"added": 0, "retired": 0, "reactivated": 0}
    assert (
        registry.execute("SELECT * FROM cells ORDER BY issuer_id").fetchall() == before
    )
    assert {row[0] for row in before} == {state.lower() for state in jurisdictions}


def test_state_exclusion_removes_national_but_explicit_assignment_wins(
    registry, us_rules
):
    negative = StateRules.model_validate(
        {
            "state": "XX",
            "rules": [],
            "not_applicable": [
                {
                    "when": {"kind": "municipality"},
                    "permit_types": ["building"],
                    "note": "Zoning-only office https://example.test/authority",
                }
            ],
        }
    )
    assert generate_cells(registry, {"US": us_rules})["added"] == 1
    assert generate_cells(registry, {"US": us_rules, "XX": negative})["retired"] == 1
    registry.execute(
        "INSERT INTO issuer_permit_types VALUES ('city','building','authority')"
    )
    assert (
        generate_cells(registry, {"US": us_rules, "XX": negative})["reactivated"] == 1
    )


def test_bps_removal_retires_national_only_in_unruled_state(registry, us_rules):
    generate_cells(registry, {"US": us_rules})
    registry.execute("DELETE FROM issuer_bps")
    assert generate_cells(registry, {"US": us_rules})["retired"] == 1
    registry.execute("INSERT INTO issuer_bps VALUES ('city',%s)", ("d" * 64,))
    assert generate_cells(registry, {"US": us_rules})["reactivated"] == 1


def test_missing_state_proof_survives_national_regeneration_and_bps_removal(
    registry, xx_rules, us_rules
):
    generate_cells(registry, {"XX": xx_rules})
    generate_cells(registry, {"US": us_rules})
    registry.execute("DELETE FROM issuer_bps")
    assert generate_cells(registry, {"US": us_rules})["retired"] == 0
    rows = dict(
        registry.execute(
            "SELECT permit_type,evidence FROM cells WHERE retired_at IS NULL"
        ).fetchall()
    )
    assert set(rows) == {"building", "zoning_permit"}
    assert "https://example.test/authority" in json.dumps(rows["zoning_permit"])
    assert rows["building"]["generation"]["rules"][0]["expect"] == [
        "building",
        "electrical",
    ]
    assert (
        generate_cells(
            registry, {"US": us_rules, "XX": StateRules(state="XX", rules=[])}
        )["retired"]
        == 2
    )


@pytest.mark.parametrize("status", FINAL)
def test_national_changes_preserve_final_cells(registry, us_rules, status):
    assert generate_cells(registry, {"US": us_rules})["added"] == 1
    registry.execute("UPDATE cells SET status=%s,reason='reviewed'", (status,))
    before = registry.execute("SELECT * FROM cells").fetchall()
    registry.execute("DELETE FROM issuer_bps")
    generate_cells(registry, {"US": us_rules})
    assert registry.execute("SELECT * FROM cells").fetchall() == before


def test_missing_national_file_preserves_proof_through_state_assignment(
    registry, xx_rules, us_rules
):
    assert generate_cells(registry, {"US": us_rules})["added"] == 1
    generate_cells(registry, {"XX": xx_rules})
    evidence = registry.execute(
        "SELECT evidence FROM cells WHERE permit_type='building'"
    ).fetchone()[0]
    assert evidence["generation"]["national_rules"][0]["expect"] == ["building"]
    assert (
        generate_cells(registry, {"XX": StateRules(state="XX", rules=[])})["retired"]
        == 1
    )
    assert registry.execute(
        "SELECT permit_type FROM cells WHERE retired_at IS NULL"
    ).fetchall() == [("building",)]
    assert (
        generate_cells(
            registry,
            {
                "US": StateRules(state="US", rules=[]),
                "XX": StateRules(state="XX", rules=[]),
            },
        )["retired"]
        == 1
    )


def test_changed_national_rules_retire_unruled_state(registry, us_rules):
    assert generate_cells(registry, {"US": us_rules})["added"] == 1
    assert (
        generate_cells(registry, {"US": StateRules(state="US", rules=[])})["retired"]
        == 1
    )
    assert generate_cells(registry, {"US": us_rules})["reactivated"] == 1


def test_excluded_authority_not_recorded_as_explicit_assignment_proof(
    registry, xx_rules, us_rules
):
    negative = StateRules.model_validate(
        {
            "state": "XX",
            "rules": [{"when": {"kind": "municipality"}, "expect": ["building"]}],
            "not_applicable": [
                {
                    "when": {"kind": "municipality"},
                    "permit_types": ["building"],
                    "note": "Zoning office https://example.test/authority",
                }
            ],
        }
    )
    registry.execute(
        "INSERT INTO issuer_permit_types VALUES ('city','building','authority')"
    )
    generate_cells(registry, {"US": us_rules, "XX": negative})
    evidence = registry.execute(
        "SELECT evidence FROM cells WHERE permit_type='building'"
    ).fetchone()[0]
    assert evidence["generation"]["rules"] == []
    assert evidence["generation"]["national_rules"] == []
    generate_cells(registry, {})
    registry.execute("DELETE FROM issuer_permit_types")
    assert generate_cells(registry, {})["retired"] == 1


def test_reactivation_does_not_restore_withdrawn_missing_state_proof(
    registry, xx_rules, us_rules
):
    generate_cells(registry, {"XX": xx_rules})
    generate_cells(registry, {"XX": StateRules(state="XX", rules=[])})
    assert generate_cells(registry, {"US": us_rules})["reactivated"] == 1
    registry.execute("DELETE FROM issuer_bps")
    assert generate_cells(registry, {"US": us_rules})["retired"] == 1


def test_withdrawn_national_proof_does_not_survive_missing_state_file(
    registry, xx_rules, us_rules
):
    generate_cells(registry, {"US": us_rules, "XX": xx_rules})
    registry.execute("DELETE FROM issuer_bps")
    assert generate_cells(registry, {"US": us_rules})["retired"] == 0
    assert (
        generate_cells(registry, {"XX": StateRules(state="XX", rules=[])})["retired"]
        == 2
    )


def test_withdrawn_state_proof_does_not_survive_missing_national_file(
    registry, xx_rules, us_rules
):
    generate_cells(registry, {"US": us_rules, "XX": xx_rules})
    assert (
        generate_cells(registry, {"XX": StateRules(state="XX", rules=[])})["retired"]
        == 1
    )
    registry.execute("DELETE FROM issuer_bps")
    assert generate_cells(registry, {"US": us_rules})["retired"] == 1


def test_state_only_exclusion_retires_previous_national_authority(registry, us_rules):
    generate_cells(registry, {"US": us_rules})
    negative = StateRules.model_validate(
        {
            "state": "XX",
            "rules": [],
            "not_applicable": [
                {
                    "when": {"kind": "municipality"},
                    "permit_types": ["building"],
                    "note": "Zoning office https://example.test/authority",
                }
            ],
        }
    )
    assert generate_cells(registry, {"XX": negative})["retired"] == 1


def test_carried_missing_scope_proof_recomputes_explicit_assignment_sources(
    registry, xx_rules, us_rules
):
    registry.execute(
        "INSERT INTO issuer_permit_types VALUES ('city','building','authority')"
    )
    generate_cells(registry, {"US": us_rules, "XX": xx_rules})
    registry.execute("DELETE FROM issuer_permit_types")
    registry.execute("DELETE FROM issuer_bps")
    generate_cells(registry, {"US": us_rules})
    evidence = registry.execute(
        "SELECT evidence FROM cells WHERE permit_type='building'"
    ).fetchone()[0]
    assert evidence["generation"]["explicit"] is False
    assert evidence["generation"]["assignment_sources"] == []
    assert evidence["generation"]["national_rules"] == []
    assert evidence["generation"]["rules"]


def test_state_only_uncited_withdrawal_of_carried_baseline_rolls_back(
    registry, database_url, tmp_path, us_rules
):
    import yaml

    generate_cells(registry, {"US": us_rules})
    registry.commit()
    before = registry.execute("SELECT * FROM cells").fetchall()
    registry.commit()
    data = {
        "state": "XX",
        "rules": [],
        "not_applicable": [
            {
                "when": {"kind": "municipality"},
                "permit_types": ["building"],
                "note": "Uncited claim about authority",
            }
        ],
    }
    path = tmp_path / "XX.yaml"
    path.write_text(yaml.safe_dump(data))
    settings = SimpleNamespace(database_url=SecretStr(database_url))
    result = CliRunner().invoke(
        cells_app, ["generate", "--rules-dir", str(tmp_path)], obj=settings
    )
    assert result.exit_code == 2, result.output
    assert "explanatory note" in result.output
    assert registry.execute("SELECT * FROM cells").fetchall() == before
    registry.commit()
    data["not_applicable"][0]["note"] = "County issues buildings; statute: ORS 455.020"
    path.write_text(yaml.safe_dump(data))
    result = CliRunner().invoke(
        cells_app, ["generate", "--rules-dir", str(tmp_path)], obj=settings
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["retired"] == 1
