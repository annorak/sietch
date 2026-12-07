"""Count reviewed declarations against the active cells in a seeded database."""

import json
from collections import Counter
from pathlib import Path

import psycopg

from permits.cli.discover import _finders
from permits.connectors.registry import COLLECTION_CONNECTORS, disabled_platforms
from permits.core.config import load_settings
from permits.core.models import BuiltinFinder
from permits.core.source_registry import load_registry_entries
from permits.db.taxonomy import load_taxonomy
from permits.discovery.finders.registry import RegistryFinder
from permits.discovery.issuers import STATE_FIPS
from permits.discovery.rules import load_rules


def main() -> None:
    settings = load_settings()
    entries = load_registry_entries()
    rules = load_rules(
        Path("config/rules"), load_taxonomy(Path("config/taxonomy.yaml")).codes
    )
    with psycopg.connect(settings.database_url.get_secret_value()) as db:
        db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        issuers: dict[str, str] = dict(
            db.execute("SELECT issuer_id, level FROM issuers")
        )
        cells = set(
            db.execute(
                "SELECT issuer_id, permit_type FROM cells WHERE retired_at IS NULL"
            )
        )
        declared = {(c.issuer_id, c.permit_type) for e in entries for c in e.cells}
        if missing := declared - cells:
            raise ValueError(
                f"Declarations outside the active checklist: {sorted(missing)}"
            )
        levels = [
            row[0]
            for row in db.execute("SELECT unnest(enum_range(NULL::issuer_level))")
        ]
        sources = Counter(issuers[e.issuer_id] for e in entries)
        active = Counter(issuers[issuer] for issuer, _ in cells)
        mapped = Counter(issuers[issuer] for issuer, _ in declared)
        identities = Counter(issuers.values())
        finders = _finders(
            db, RegistryFinder(entries), BuiltinFinder.REGISTRY, settings
        )
        result = {
            "finders": [f.platform for f in finders],
            "enabled_platforms": {
                env: sorted(
                    {c.platform for c in COLLECTION_CONNECTORS}
                    - disabled_platforms(
                        settings.model_copy(update={"environment": env})
                    )
                )
                for env in ("local", "staging", "prod")
            },
            "jurisdictions_with_rules": sorted(set(STATE_FIPS.values()) & rules.keys()),
            "jurisdictions_missing_rules": sorted(
                set(STATE_FIPS.values()) - rules.keys()
            ),
            "jurisdictions_with_empty_rules": sorted(
                name
                for name, rule in rules.items()
                if name != "US" and not rule.rules and not rule.not_applicable
            ),
            "by_level": {
                level: {
                    "issuers": identities[level],
                    "registered_sources": sources[level],
                    "active_cells": active[level],
                    "cells_with_declaration": mapped[level],
                    "cells_without_declaration": active[level] - mapped[level],
                }
                for level in levels
            },
            "distinct_urls": len({e.url for e in entries}),
            "census_inputs": dict(
                db.execute(
                    "SELECT seed_source, count(*) FROM issuers "
                    "WHERE seed_source LIKE 'census-puf:%' GROUP BY 1 ORDER BY 1"
                )
            ),
            "bps_inputs": dict(
                db.execute(
                    "SELECT seed_sha256, count(*) FROM issuer_bps GROUP BY 1 ORDER BY 1"
                )
            ),
        }
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
