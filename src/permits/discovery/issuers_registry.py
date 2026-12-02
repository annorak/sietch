"""Transactional issuer seeding with original provenance retained on enrichment."""

import csv
import os
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile

import psycopg
from psycopg.rows import dict_row

from permits.discovery.issuers import BPSIndex, BPSPlace, Issuer

_LOCK_REGISTRY = "SELECT pg_advisory_xact_lock(hashtext('permits.issuers.load'))"

FIELDS = (
    "issuer_id",
    "level",
    "kind",
    "name",
    "state_code",
    "census_gov_id",
    "fips_place",
    "fips_county",
    "population",
    "website",
    "seed_source",
)


def upsert_issuers(
    db: psycopg.Connection,
    issuers: list[Issuer],
    assignment_owners: set[str] | None = None,
) -> int:
    """Reuse Census identity and never replace the seed that created an issuer."""
    db.execute(_LOCK_REGISTRY)
    ids = [i.census_gov_id for i in issuers if i.census_gov_id]
    if len(set(ids)) != len(ids):
        raise ValueError("Census government IDs must be unique within a seed")
    existing_rows = db.execute(
        "SELECT issuer_id, census_gov_id FROM issuers"
    ).fetchall()
    by_id: dict[str, str | None] = dict(existing_rows)
    by_census = {
        census_id: identifier for identifier, census_id in existing_rows if census_id
    }
    rows: list[tuple[object, ...]] = []
    assignments: list[tuple[str, str, str]] = []
    for issuer in issuers:
        identifier = by_census.get(issuer.census_gov_id, issuer.issuer_id)
        if (
            identifier in by_id
            and issuer.census_gov_id
            and by_id[identifier] != issuer.census_gov_id
        ):
            raise ValueError(
                f"Issuer slug conflicts with a different Census identity: {identifier}"
            )
        values = issuer.model_dump()
        values["issuer_id"] = identifier
        rows.append(tuple(values[f] for f in FIELDS))
        owner = (
            ":".join(issuer.seed_source.split(":")[:2])
            if issuer.seed_source.startswith("research:")
            else "federal-inventory"
        )
        assignments.extend(
            (identifier, permit_type, owner) for permit_type in issuer.permit_types
        )
    with db.cursor() as cursor:
        cursor.executemany(
            """INSERT INTO issuers (issuer_id, level, kind, name, state_code, census_gov_id, fips_place, fips_county, population, website, seed_source)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (issuer_id) DO UPDATE SET
              name = EXCLUDED.name, fips_place = COALESCE(EXCLUDED.fips_place, issuers.fips_place),
              fips_county = COALESCE(EXCLUDED.fips_county, issuers.fips_county),
              population = COALESCE(EXCLUDED.population, issuers.population),
              website = COALESCE(issuers.website, EXCLUDED.website)""",
            rows,
        )
        if assignment_owners:
            cursor.execute(
                "DELETE FROM issuer_permit_types WHERE seed_source = ANY(%s)",
                (sorted(assignment_owners),),
            )
        cursor.executemany(
            "INSERT INTO issuer_permit_types (issuer_id, permit_type, seed_source) VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
            assignments,
        )
    return len(issuers)


def load_registry(db: psycopg.Connection) -> list[Issuer]:
    with db.cursor(row_factory=dict_row) as cursor:
        cursor.execute(f"SELECT {', '.join(FIELDS)} FROM issuers ORDER BY issuer_id")
        return [Issuer.model_validate(row) for row in cursor.fetchall()]


@dataclass(frozen=True)
class BPSResult:
    matched: int
    unmatched: list[tuple[str, str, str, str, str, str]]


def load_bps(
    db: psycopg.Connection, places: list[BPSPlace], seed_sha256: str
) -> BPSResult:
    db.execute(_LOCK_REGISTRY)
    index = BPSIndex(load_registry(db))
    unmatched = []
    matched = set()
    for place in places:
        issuer, reason = index.match(place)
        if issuer is None:
            unmatched.append(
                (
                    place.state_code,
                    place.name,
                    place.fips_place or "",
                    place.fips_county or "",
                    place.bps_id,
                    reason,
                )
            )
        else:
            matched.add(issuer.issuer_id)
    with db.cursor() as cursor:
        cursor.executemany(
            "INSERT INTO issuer_bps (issuer_id, seed_sha256) VALUES (%s, %s) ON CONFLICT (issuer_id) DO UPDATE SET seed_sha256 = EXCLUDED.seed_sha256",
            [(identifier, seed_sha256) for identifier in sorted(matched)],
        )
    return BPSResult(len(matched), unmatched)


def write_bps_exceptions(result: BPSResult, exceptions: Path) -> None:
    """Publish the per-file report after its caller commits the registry transaction."""
    exceptions.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with NamedTemporaryFile(
            mode="w", newline="", encoding="utf-8", dir=exceptions.parent, delete=False
        ) as output:
            temporary = Path(output.name)
            writer = csv.writer(output)
            writer.writerow(
                ("state_code", "name", "fips_place", "fips_county", "bps_id", "reason")
            )
            writer.writerows(sorted(result.unmatched))
        os.replace(temporary, exceptions)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
