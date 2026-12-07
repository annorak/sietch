"""Schedule finder and verification work for the discovery lane."""

from collections.abc import Sequence
from typing import Annotated
from uuid import uuid4

import psycopg
import typer
import yaml
from psycopg.rows import class_row
from psycopg.types.json import Jsonb

from permits.core.config import Settings, load_settings
from permits.core.models import BuiltinFinder, Source
from permits.core.source_registry import RegistryEntry, load_registry_entries
from permits.db.discovery import (
    BUILTIN_FINDER_PLATFORMS,
    ISSUER_ROUTE_SQL,
    verifier_source,
)
from permits.db.queue import Queue
from permits.discovery.finders import Finder
from permits.discovery.finders.archive import ArchiveFinder
from permits.discovery.finders.catalogs import catalog_finders
from permits.discovery.finders.certificates import CertificateFinder
from permits.discovery.finders.matching import IssuerIndex
from permits.discovery.finders.publications import PublicPermitIndex
from permits.discovery.finders.registry import RegistryFinder
from permits.discovery.finders.website import WebsiteCrawlFinder
from permits.discovery.fingerprints import load_fingerprints
from permits.discovery.issuers_registry import load_registry
from permits.discovery.search_factory import build_search_finder

discover_app = typer.Typer(no_args_is_help=True)


def _finders(
    db: psycopg.Connection,
    registry: RegistryFinder,
    selected: str | None = None,
    settings: Settings | None = None,
) -> list[Finder]:
    # Global catalog plans do not need local taxonomy, fingerprints, or publisher data.
    needs_issuers = selected in {None, BuiltinFinder.WEBSITE, BuiltinFinder.SEARCH}
    issuers = IssuerIndex(load_registry(db) if needs_issuers else [])
    codes = (
        [code for (code,) in db.execute("SELECT code FROM permit_types")]
        if needs_issuers
        else []
    )
    rules = (
        load_fingerprints()
        if selected
        in {
            None,
            BuiltinFinder.CERTIFICATES,
            BuiltinFinder.COMMON_CRAWL,
            BuiltinFinder.WEBSITE,
        }
        else {}
    )
    active_cells: dict[str, list[str]] = (
        dict(
            db.execute(
                "SELECT issuer_id,array_agg(permit_type ORDER BY permit_type) FROM cells "
                "WHERE retired_at IS NULL GROUP BY issuer_id"
            ).fetchall()
        )
        if selected == BuiltinFinder.SEARCH
        else {}
    )
    return [
        registry,
        *catalog_finders(issuers, codes),
        CertificateFinder(registry.entries, rules),
        ArchiveFinder(registry.entries, rules),
        WebsiteCrawlFinder(issuers, codes, rules),
        build_search_finder(
            settings or load_settings(), issuers, codes, active_cells=active_cells
        ),
    ]


def discovery_finders(
    db: psycopg.Connection, settings: Settings | None = None
) -> list[Finder]:
    finders = _finders(db, RegistryFinder(load_registry_entries()), settings=settings)
    _register_sources(db, finders)
    return finders


def _register_sources(
    db: psycopg.Connection, finders: list[Finder]
) -> dict[str, Source]:
    for finder in finders:
        if not finder.host or any(c.isspace() or c in "/?#@" for c in finder.host):
            raise ValueError(
                f"{finder.platform} requires a bare host for issuer_search"
            )
    with db.transaction(), db.cursor(row_factory=class_row(Source)) as cursor:
        if any(finder.platform == CertificateFinder.platform for finder in finders):
            cursor.execute(
                "INSERT INTO hosts (host, min_interval_ms) VALUES (%s, 5000) "
                "ON CONFLICT (host) DO UPDATE SET min_interval_ms=5000 "
                "WHERE hosts.min_interval_ms < 5000",
                (CertificateFinder.host,),
            )
        cursor.executemany(
            "INSERT INTO sources (source_id, platform, config) VALUES (%s,%s,%s) "
            "ON CONFLICT (source_id) DO UPDATE SET config=sources.config || EXCLUDED.config "
            "WHERE sources.platform=EXCLUDED.platform AND sources.issuer_id IS NULL "
            f"AND {ISSUER_ROUTE_SQL} IS NOT TRUE",
            [
                (
                    f.platform,
                    f.platform,
                    Jsonb({"issuer_task": {"kind": "issuer_search", "host": f.host}}),
                    BUILTIN_FINDER_PLATFORMS,
                )
                for f in sorted(finders, key=lambda finder: finder.platform)
            ],
        )
        verifier_source(db)
        sources = cursor.execute(
            "SELECT * FROM sources WHERE source_id = ANY(%s)",
            ([f.platform for f in finders],),
        )
        return {source.source_id: source for source in sources}


def _schedule(
    settings: Settings, *, finder_name: str | None, issuer_id: str | None
) -> None:
    with psycopg.connect(
        settings.database_url.get_secret_value(), connect_timeout=10
    ) as db:
        uses_registry = finder_name in {
            None,
            RegistryFinder.platform,
            BuiltinFinder.CERTIFICATES,
            BuiltinFinder.COMMON_CRAWL,
        }
        registry = RegistryFinder(load_registry_entries() if uses_registry else [])
        if finder_name in {None, RegistryFinder.platform}:
            _validate_registry(db, registry.entries)
        finders = _finders(db, registry, finder_name, settings)
        if finder_name is not None:
            names = [finder.platform for finder in finders]
            if finder_name not in names:
                raise typer.BadParameter(
                    f"Choose one of {', '.join(names)}", param_hint="--finder"
                )
        if (
            issuer_id is not None
            and not db.execute(
                "SELECT 1 FROM issuers WHERE issuer_id = %s", (issuer_id,)
            ).fetchone()
        ):
            raise typer.BadParameter(
                f"Unknown issuer {issuer_id}", param_hint="issuer_id"
            )

        queue = Queue(
            db,
            max_claim_seconds=settings.max_claim_seconds,
            finder_budgets=settings.finder_budgets,
            backfill_as_of=settings.backfill_as_of,
        )
        sources = _register_sources(db, finders)
        recovered = queue.reconcile_candidates()
        rediscovered = queue.reconcile_rediscovery()
        count = 0
        run_id = uuid4()
        if issuer_id is not None:
            count = queue.admit_discovery(issuer_id, run_id)
            queue.advance_discovery()
        else:
            finder = next(f for f in finders if f.platform == finder_name)
            if isinstance(finder, PublicPermitIndex):
                _validate_registry(db, finder.entries)
            source = sources[finder.platform]
            specs = finder.plan(source)
            queue.enqueue(source, specs, finder_run_id=run_id)
            count += len(specs)
    typer.echo(
        f"Planned {count} finder tasks. Recovered {recovered} pending verifications "
        f"and {rediscovered} pending rediscovery episodes."
    )


def _validate_registry(
    db: psycopg.Connection, entries: Sequence[RegistryEntry]
) -> None:
    publishers = {entry.issuer_id for entry in entries}
    registered = {
        issuer
        for (issuer,) in db.execute(
            "SELECT issuer_id FROM issuers WHERE issuer_id = ANY(%s)",
            (sorted(publishers),),
        )
    }
    if missing := publishers - registered:
        raise ValueError(f"Unknown registry publishers: {sorted(missing)}")
    cells = {
        (cell.issuer_id, cell.permit_type) for entry in entries for cell in entry.cells
    }
    active = set(
        db.execute(
            "SELECT issuer_id, permit_type FROM cells WHERE retired_at IS NULL AND issuer_id = ANY(%s)",
            (sorted({issuer for issuer, _ in cells}),),
        )
    )
    if missing_cells := cells - active:
        raise ValueError(
            f"Registry covers unknown or retired cells: {sorted(missing_cells)}"
        )


@discover_app.command("run")
def run(
    ctx: typer.Context, finder: Annotated[str, typer.Option(help="Finder source name")]
) -> None:
    """Plan a finder across its registry or catalog."""
    try:
        _schedule(ctx.obj, finder_name=finder, issuer_id=None)
    except (ValueError, OSError, yaml.YAMLError) as error:
        raise typer.BadParameter(str(error)) from error


@discover_app.command("issuer")
def issuer(ctx: typer.Context, issuer_id: str) -> None:
    """Admit an issuer's unresolved cells to the ordered discovery ladder."""
    try:
        _schedule(ctx.obj, finder_name=None, issuer_id=issuer_id)
    except (ValueError, OSError, yaml.YAMLError) as error:
        raise typer.BadParameter(str(error)) from error
