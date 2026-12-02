"""Registry contracts exercised against an isolated local PostgreSQL database."""

from pathlib import Path

import psycopg
import pytest
from test_migrations import migrate

from permits.discovery.issuers import BPSPlace, parse_census, parse_research
from permits.discovery.issuers_registry import (
    load_bps,
    upsert_issuers,
    write_bps_exceptions,
)

SEEDS = Path(__file__).parent / "fixtures" / "seeds"
pytest_plugins = ("test_migrations",)


@pytest.fixture
def db(database_url):
    migrate(database_url, "upgrade", "head")
    with psycopg.connect(database_url) as connection:
        connection.execute(
            "INSERT INTO permit_types VALUES ('building','building_trades','Building','Building permit'),('electrical','building_trades','Electrical','Electrical permit')"
        )
        yield connection


def test_reload_reuses_census_identity_and_creation_provenance(db):
    issuers = parse_census((SEEDS / "census-puf.csv").read_bytes(), "census:first")
    upsert_issuers(db, issuers)
    changed = issuers[0].model_copy(
        update={
            "issuer_id": "us-ok-city-renamed",
            "name": "RENAMED CITY",
            "seed_source": "census:second",
        }
    )
    upsert_issuers(db, [changed])
    assert db.execute("SELECT count(*) FROM issuers").fetchone()[0] == 5
    assert db.execute(
        "SELECT issuer_id,name,seed_source FROM issuers WHERE census_gov_id = %s",
        (changed.census_gov_id,),
    ).fetchone() == ("us-ok-city-tulsa", "RENAMED CITY", "census:first")


def test_research_replaces_only_owned_assignments_including_empty_file(db):
    issuers = parse_research(SEEDS / "agencies")
    upsert_issuers(db, issuers, {"research:CA"})
    identifier = issuers[0].issuer_id
    db.execute(
        "INSERT INTO issuer_permit_types VALUES (%s,'electrical','federal-inventory')",
        (identifier,),
    )
    changed = issuers[0].model_copy(update={"permit_types": ("electrical",)})
    upsert_issuers(db, [changed], {"research:CA"})
    assert db.execute(
        "SELECT permit_type,seed_source FROM issuer_permit_types ORDER BY seed_source"
    ).fetchall() == [("electrical", "federal-inventory"), ("electrical", "research:CA")]
    upsert_issuers(db, [], {"research:CA"})
    assert db.execute(
        "SELECT permit_type,seed_source FROM issuer_permit_types"
    ).fetchall() == [("electrical", "federal-inventory")]


def test_bps_reload_is_additive_preserves_provenance_and_duplicate_exceptions(
    db, tmp_path
):
    issuers = parse_census((SEEDS / "census-puf.csv").read_bytes(), "census:first")
    upsert_issuers(db, issuers)
    path = tmp_path / "exceptions" / "bps.csv"
    unknown = BPSPlace("Unknown city", "CA", None, None, "000001")
    places = [BPSPlace("Tulsa", "OK", "75000", "143"), unknown, unknown]
    result = load_bps(db, places, "a" * 64)
    assert (result.matched, len(result.unmatched)) == (1, 2)
    write_bps_exceptions(result, path)
    first = path.read_bytes()
    result = load_bps(db, list(reversed(places)), "a" * 64)
    assert (result.matched, len(result.unmatched)) == (1, 2)
    write_bps_exceptions(result, path)
    assert path.read_bytes() == first
    assert len(path.read_text().splitlines()) == 3
    load_bps(db, [BPSPlace("Tolland town", "CT", None, "013")], "b" * 64)
    assert db.execute("SELECT count(*) FROM issuer_bps").fetchone()[0] == 2
    assert db.execute("SELECT DISTINCT seed_source FROM issuers").fetchall() == [
        ("census:first",)
    ]
