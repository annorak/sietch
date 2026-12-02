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


def test_unknown_state_is_not_federal_scope(registry, database_url):
    registry.execute("UPDATE issuers SET level='tribal',kind='tribe',state_code=NULL")
    rules = StateRules.model_validate(
        {
            "state": "US",
            "rules": [
                {"when": {"kind": "tribe"}, "expect": ["building"]},
            ],
        }
    )
    assert generate_cells(registry, {"US": rules})["added"] == 0
    registry.execute(
        "INSERT INTO cells (issuer_id,permit_type) VALUES ('city','building')"
    )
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
