"""Schedule finder and verification work for the discovery lane."""

from typing import Annotated
from uuid import uuid4

import psycopg
import typer
import yaml
from psycopg.rows import class_row
from psycopg.types.json import Jsonb

from permits.core.config import Settings
from permits.core.models import Source, TaskSpec
from permits.core.source_registry import load_registry_entries
from permits.db.discovery import (
    BUILTIN_FINDER_PLATFORMS,
    ISSUER_ROUTE_SQL,
    verifier_source,
)
from permits.db.queue import Queue
from permits.discovery.finders import Finder
from permits.discovery.finders.catalogs import catalog_finders
from permits.discovery.finders.registry import RegistryFinder
from permits.discovery.issuers_registry import load_registry

discover_app = typer.Typer(no_args_is_help=True)


def discovery_finders(db: psycopg.Connection) -> list[Finder]:
    issuers = load_registry(db)
    codes = [code for (code,) in db.execute("SELECT code FROM permit_types")]
    # Registry references are checked when scheduling F1. A worker can also
    # receive a manually declared source before the national seeds are loaded.
    finders: list[Finder] = [
        RegistryFinder(load_registry_entries()),
        *catalog_finders(issuers, codes),
    ]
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
        registry = (
            _registry_finder(db)
            if finder_name in {None, RegistryFinder.platform}
            else RegistryFinder([])
        )
        finders: list[Finder] = [registry, *catalog_finders((), ())]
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
        for finder in finders:
            if finder_name and finder_name != finder.platform:
                continue
            source = sources[finder.platform]
            specs = (
                finder.plan(source)
                if issuer_id is None
                else [
                    TaskSpec(
                        "issuer_search",
                        {"issuer_id": issuer_id, "rediscovery_id": str(run_id)},
                        lane="discovery",
                        host=finder.host,
                        scope="item",
                        priority=50
                        if finder.platform == RegistryFinder.platform
                        else 100,
                    )
                ]
            )
            queue.enqueue(source, specs, finder_run_id=run_id)
            count += len(specs)
        if issuer_id:
            db.execute(
                "UPDATE cells SET status='searching', updated_at=now() "
                "WHERE issuer_id=%s AND retired_at IS NULL AND status='expected'",
                (issuer_id,),
            )
    typer.echo(
        f"Planned {count} finder tasks. Recovered {recovered} pending verifications "
        f"and {rediscovered} pending rediscovery episodes."
    )


def _registry_finder(db: psycopg.Connection) -> RegistryFinder:
    entries = load_registry_entries()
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
    return RegistryFinder(entries)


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
    """Plan every configured discovery finder for one issuer."""
    try:
        _schedule(ctx.obj, finder_name=None, issuer_id=issuer_id)
    except (ValueError, OSError, yaml.YAMLError) as error:
        raise typer.BadParameter(str(error)) from error
