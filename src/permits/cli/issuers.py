"""Issuer seed commands; file bytes must already exist in immutable raw storage."""

from contextlib import closing
from pathlib import Path
from typing import Annotated, Literal

import psycopg
import typer
import yaml

from permits.core.yaml import parse_yaml
from permits.discovery.issuers import (
    parse_bps,
    parse_census,
    parse_federal,
    parse_research,
    parse_tribes,
)
from permits.discovery.issuers_registry import (
    load_bps,
    upsert_issuers,
    write_bps_exceptions,
)
from permits.storage.client import create_s3_client
from permits.storage.raw import RawStore, raw_key

issuers_app = typer.Typer(no_args_is_help=True)
Seed = Literal[
    "census-puf", "bps", "federal-inventory", "tribes", "research", "gov-domains"
]


@issuers_app.command("load")
def load(
    ctx: typer.Context,
    seed: Seed,
    sha256: Annotated[
        str | None, typer.Option(help="SHA-256 printed by manual ingest.")
    ] = None,
    agencies_dir: Annotated[Path, typer.Option()] = Path("config/agencies"),
    exceptions: Annotated[Path, typer.Option()] = Path("exceptions/bps_unmatched.csv"),
    permit_map: Annotated[Path, typer.Option()] = Path(
        "config/federal-permit-map.yaml"
    ),
) -> None:
    """Load public seeds by hash, or reviewed agency research from YAML."""
    settings = ctx.obj
    try:
        if seed == "research":
            if sha256 is not None:
                raise ValueError("research reads agency YAML files; omit --sha256")
            issuers = parse_research(agencies_dir)
            body = b""
        else:
            import re

            if sha256 is None or not re.fullmatch("[0-9a-f]{64}", sha256):
                raise ValueError(
                    "File seeds require --sha256 with 64 lowercase hexadecimal characters"
                )
            with closing(create_s3_client(settings)) as client:
                body = RawStore(client, settings.s3_bucket).read(sha256)
            source = f"{seed}:{raw_key(sha256)}"
        with psycopg.connect(
            settings.database_url.get_secret_value(), connect_timeout=10
        ) as db:
            if seed == "bps":
                assert sha256 is not None
                bps_result = load_bps(db, parse_bps(body), sha256)
            elif seed == "gov-domains":
                from permits.discovery.websites import attach_websites

                count = attach_websites(db, body)
            elif seed == "census-puf":
                issuers = parse_census(body, source)
            elif seed == "tribes":
                issuers = parse_tribes(body, source)
            elif seed == "federal-inventory":
                mapping = parse_yaml(permit_map.read_bytes())
                if not isinstance(mapping, dict) or any(
                    not isinstance(k, str)
                    or not isinstance(v, list)
                    or any(not isinstance(c, str) for c in v)
                    for k, v in mapping.items()
                ):
                    raise ValueError(
                        "Federal permit map must map titles to lists of taxonomy codes"
                    )
                taxonomy = {
                    row[0]
                    for row in db.execute("SELECT code FROM permit_types").fetchall()
                }
                result = parse_federal(body, source, mapping, taxonomy)
                issuers = result.issuers
                for authority in sorted(result.unresolved_authorities):
                    typer.echo(f"Review federal authority: {authority}")
                for title in sorted(result.unmapped_titles):
                    typer.echo(f"Unmapped authorization: {title}")
                typer.echo(
                    f"{len(result.unmapped_titles)} authorization titles require taxonomy review"
                )
            if seed not in {"bps", "gov-domains"}:
                owners = (
                    {f"research:{p.stem.upper()}" for p in agencies_dir.glob("*.yaml")}
                    if seed == "research"
                    else {"federal-inventory"}
                    if seed == "federal-inventory"
                    else set()
                )
                count = upsert_issuers(db, issuers, owners)
        if seed == "bps":
            write_bps_exceptions(bps_result, exceptions)
            typer.echo(
                f"Matched {bps_result.matched} issuers; {len(bps_result.unmatched)} unresolved BPS places in {exceptions}"
            )
            return
        if seed == "gov-domains":
            typer.echo(f"Attached {count} websites")
            return
        typer.echo(f"Loaded {count} issuers from {seed}")
    except (ValueError, OSError, yaml.YAMLError) as error:
        typer.echo(f"FAIL issuer seed: {error}", err=True)
        raise typer.Exit(1) from None
