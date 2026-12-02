"""Generate and inspect the reviewed issuer/permit checklist."""

import hashlib
import json
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any

import psycopg
import typer
import yaml
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from permits.core.models import Issuer
from permits.db.taxonomy import load_taxonomy
from permits.discovery.rules import StateRules, expected_permit_types, load_rules

cells_app = typer.Typer(no_args_is_help=True)
DEFAULT_RULES = Path("config/rules")
DEFAULT_TAXONOMY = Path("config/taxonomy.yaml")


class CellDimension(StrEnum):
    level = "level"
    state = "state"


def generate_cells(
    connection: psycopg.Connection[Any], rules: dict[str, StateRules]
) -> dict[str, int]:
    """Only generated nonfinal rows may change; final status is guarded in SQL."""
    counts = {"added": 0, "reactivated": 0, "retired": 0}
    with connection.transaction(), connection.cursor(row_factory=dict_row) as cursor:
        # Serialize generators, without blocking discovery's ordinary cell updates.
        cursor.execute(
            "SELECT pg_advisory_xact_lock(hashtext('permits.cells.generate'))"
        )
        # One statement snapshots identities, BPS membership and source-owned
        # assignments together even if a seed loader commits concurrently.
        cursor.execute(
            "SELECT i.*, EXISTS(SELECT 1 FROM issuer_bps b WHERE b.issuer_id=i.issuer_id) "
            "AS in_bps, COALESCE(a.assignments,'[]'::jsonb) AS assignments "
            "FROM issuers i LEFT JOIN (SELECT issuer_id, jsonb_agg(jsonb_build_object("
            "'permit_type',permit_type,'seed_source',seed_source)) AS assignments "
            "FROM issuer_permit_types GROUP BY issuer_id) a USING (issuer_id) "
            "ORDER BY i.issuer_id"
        )
        issuers = cursor.fetchall()
        hashes = {
            state: hashlib.sha256(definition.model_dump_json().encode()).hexdigest()
            for state, definition in rules.items()
        }
        cursor.execute(
            "CREATE TEMP TABLE IF NOT EXISTS generated_cell_expectations "
            "(issuer_id text, permit_type text, evidence jsonb, "
            "PRIMARY KEY (issuer_id, permit_type)) ON COMMIT DROP"
        )
        cursor.execute("TRUNCATE generated_cell_expectations")
        with cursor.copy(
            "COPY generated_cell_expectations (issuer_id, permit_type, evidence) FROM STDIN"
        ) as copy:
            for row in issuers:
                in_bps = row.pop("in_bps")
                assigned: dict[str, list[str]] = {}
                for assignment in row.pop("assignments"):
                    assigned.setdefault(assignment["permit_type"], []).append(
                        assignment["seed_source"]
                    )
                issuer = Issuer(**row)
                state = "US" if issuer.level == "federal" else issuer.state_code
                scoped = rules.get(state) if state is not None else None
                expected = set(assigned)
                if scoped is not None:
                    expected |= expected_permit_types(
                        issuer, scoped, in_building_permit_survey=in_bps
                    )
                for code in sorted(expected):
                    provenance: dict[str, Any] = {
                        "state": state,
                        "seed_source": issuer.seed_source,
                        "explicit": code in assigned,
                        "assignment_sources": sorted(assigned.get(code, [])),
                    }
                    if scoped is not None:
                        provenance["rules_sha256"] = hashes[scoped.state]
                        provenance["rules"] = [
                            rule.model_dump(exclude_none=True)
                            for rule in scoped.rules
                            if code in rule.expect and rule.when.matches(issuer, in_bps)
                        ]
                    copy.write_row((issuer.issuer_id, code, Jsonb(provenance)))
        # Absence of a rules file is uncertainty, so retain any previous rule
        # proof even when explicit assignments independently keep the cell active.
        cursor.execute(
            "UPDATE generated_cell_expectations e SET evidence=e.evidence || "
            "jsonb_build_object('rules',c.evidence->'generation'->'rules', "
            "'rules_sha256',c.evidence->'generation'->'rules_sha256') FROM cells c "
            "WHERE c.issuer_id=e.issuer_id AND c.permit_type=e.permit_type "
            "AND NOT (e.evidence ? 'rules') AND c.evidence->'generation' ? 'rules'"
        )
        cursor.execute(
            "INSERT INTO cells (issuer_id, permit_type, evidence) "
            "SELECT issuer_id, permit_type, jsonb_build_object('generation', evidence) "
            "FROM generated_cell_expectations ON CONFLICT DO NOTHING"
        )
        counts["added"] = cursor.rowcount
        cursor.execute(
            "UPDATE cells c SET retired_at=NULL, updated_at=now() "
            "FROM generated_cell_expectations e "
            "WHERE c.issuer_id=e.issuer_id AND c.permit_type=e.permit_type "
            "AND c.status IN ('expected','searching') AND c.retired_at IS NOT NULL "
            "AND c.evidence ? 'generation'"
        )
        counts["reactivated"] = cursor.rowcount
        # Update only owned provenance. Other evidence and final cells are preserved.
        # Unchanged runs preserve every timestamp.
        cursor.execute(
            "UPDATE cells c SET evidence=c.evidence || "
            "jsonb_build_object('generation',e.evidence), updated_at=now() "
            "FROM generated_cell_expectations e "
            "WHERE c.issuer_id=e.issuer_id AND c.permit_type=e.permit_type "
            "AND c.status IN ('expected','searching') AND c.evidence ? 'generation' "
            "AND c.evidence->'generation' IS DISTINCT FROM e.evidence"
        )
        # Missing files preserve rule-backed work. The assignment table remains
        # authoritative for rows currently backed only by explicit assignments.
        cursor.execute(
            "UPDATE cells c SET retired_at=now(), updated_at=now() "
            "FROM issuers i WHERE c.issuer_id=i.issuer_id "
            "AND NOT EXISTS (SELECT 1 FROM generated_cell_expectations e "
            "WHERE e.issuer_id=c.issuer_id AND e.permit_type=c.permit_type) "
            "AND c.status IN ('expected','searching') AND c.retired_at IS NULL "
            "AND c.evidence ? 'generation' "
            "AND ((CASE WHEN i.level='federal' THEN 'US' ELSE i.state_code END) "
            "=ANY(%s::text[]) OR (c.evidence->'generation'->>'explicit'='true' "
            "AND COALESCE(c.evidence->'generation'->'rules',"
            "'[]'::jsonb)='[]'::jsonb))",
            (list(rules),),
        )
        counts["retired"] = cursor.rowcount
    return counts


@cells_app.command("validate")
def validate(
    rules_dir: Annotated[
        Path, typer.Option(exists=True, file_okay=False)
    ] = DEFAULT_RULES,
    taxonomy: Annotated[
        Path, typer.Option(exists=True, dir_okay=False)
    ] = DEFAULT_TAXONOMY,
) -> None:
    """Validate taxonomy and reviewed rules offline, without a database."""
    try:
        types = load_taxonomy(taxonomy)
        rules = load_rules(rules_dir, types.codes)
    except (ValueError, yaml.YAMLError) as error:
        raise typer.BadParameter(str(error)) from error
    typer.echo(
        f"Validated {len(types.codes)} permit types and {len(rules)} rules files"
    )


@cells_app.command("generate")
def generate(
    ctx: typer.Context,
    rules_dir: Annotated[
        Path, typer.Option(exists=True, file_okay=False)
    ] = DEFAULT_RULES,
    taxonomy: Annotated[
        Path, typer.Option(exists=True, dir_okay=False)
    ] = DEFAULT_TAXONOMY,
) -> None:
    """Add expectations and retire withdrawn nonfinal generated expectations."""
    try:
        rules = load_rules(rules_dir, load_taxonomy(taxonomy).codes)
    except (ValueError, yaml.YAMLError) as error:
        raise typer.BadParameter(str(error)) from error
    with psycopg.connect(
        ctx.obj.database_url.get_secret_value(), connect_timeout=10
    ) as connection:
        counts = generate_cells(connection, rules)
    typer.echo(json.dumps(counts, sort_keys=True))


@cells_app.command("sample")
def sample(
    ctx: typer.Context,
    n: Annotated[int, typer.Option(min=1)] = 100,
) -> None:
    """Print a random sample for a human precision audit, including evidence."""
    with psycopg.connect(
        ctx.obj.database_url.get_secret_value(),
        connect_timeout=10,
        row_factory=dict_row,
    ) as connection:
        rows = connection.execute(
            "SELECT i.issuer_id, i.name, i.level, i.state_code, c.permit_type, "
            "c.status, c.evidence FROM cells c JOIN issuers i USING (issuer_id) "
            "WHERE c.retired_at IS NULL ORDER BY random() LIMIT %s",
            (n,),
        ).fetchall()
    typer.echo(json.dumps(rows, default=str))


def report_cells(
    ctx: typer.Context,
    by: Annotated[list[CellDimension] | None, typer.Option()] = None,
) -> None:
    """Count active expectations by status and optional issuer dimensions."""
    dimensions = list(dict.fromkeys(dimension.value for dimension in by or []))
    fields = [
        "i.level"
        if name == "level"
        else "CASE WHEN i.level='federal' THEN 'US' ELSE i.state_code END"
        for name in dimensions
    ]
    fields.append("c.status")
    # Column names come exclusively from the fixed enum mapping above.
    selection = ", ".join(fields)
    with psycopg.connect(
        ctx.obj.database_url.get_secret_value(), connect_timeout=10
    ) as connection:
        rows = connection.execute(
            f"SELECT {selection}, count(*) FROM cells c "
            "JOIN issuers i USING (issuer_id) WHERE c.retired_at IS NULL "
            f"GROUP BY {selection} ORDER BY {selection}"
        ).fetchall()
    keys = [*dimensions, "status", "count"]
    typer.echo(json.dumps([dict(zip(keys, row, strict=True)) for row in rows]))
