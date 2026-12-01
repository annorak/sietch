"""Load the reviewed permit taxonomy into the registry."""

from pathlib import Path

import psycopg
import yaml
from pydantic import BaseModel


class PermitType(BaseModel):
    code: str
    name: str
    description: str


class Family(BaseModel):
    typical_issuers: list[str]
    permit_types: list[PermitType]


class Taxonomy(BaseModel):
    families: dict[str, Family]


def upsert_permit_types(path: Path, database_url: str) -> int:
    taxonomy = Taxonomy.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
    rows = [
        (permit.code, family, permit.name, permit.description)
        for family, definition in taxonomy.families.items()
        for permit in definition.permit_types
    ]
    if len({row[0] for row in rows}) != len(rows):
        raise ValueError("Permit codes must be unique across the taxonomy")

    with (
        psycopg.connect(database_url, connect_timeout=10) as connection,
        connection.cursor() as cursor,
    ):
        cursor.executemany(
            """
            INSERT INTO permit_types (code, family, name, description)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (code) DO UPDATE SET
                family = EXCLUDED.family,
                name = EXCLUDED.name,
                description = EXCLUDED.description
            """,
            rows,
        )
    return len(rows)
