"""Validate and load the reviewed permit taxonomy into the registry."""

from pathlib import Path
from typing import Annotated, Self

import psycopg
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from permits.core.yaml import parse_yaml

Code = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9]*(?:_[a-z0-9]+)*$")]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class TaxonomyEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class PermitType(TaxonomyEntry):
    code: Code
    name: Text
    description: Text


class Family(TaxonomyEntry):
    typical_issuers: list[Text] = Field(min_length=1)
    permit_types: list[PermitType] = Field(min_length=1)


class ReviewItem(TaxonomyEntry):
    """An unresolved classification and the reviewer's proposed decision."""

    name: Text
    proposed_decision: Text
    note: Text | None = None


class Taxonomy(TaxonomyEntry):
    version: int = Field(default=1, strict=True, ge=1, le=1)
    families: dict[Code, Family] = Field(min_length=1)
    review: list[ReviewItem] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_unique_codes(self) -> Self:
        codes = [
            p.code for family in self.families.values() for p in family.permit_types
        ]
        if len(set(codes)) != len(codes):
            raise ValueError("Permit codes must be unique across the taxonomy")
        return self

    @property
    def codes(self) -> set[str]:
        return {
            p.code for family in self.families.values() for p in family.permit_types
        }


def load_taxonomy(path: Path) -> Taxonomy:
    return Taxonomy.model_validate(parse_yaml(path.read_bytes()))


def upsert_permit_types(path: Path, database_url: str) -> int:
    taxonomy = load_taxonomy(path)
    rows = [
        (permit.code, family, permit.name, permit.description)
        for family, definition in taxonomy.families.items()
        for permit in definition.permit_types
    ]
    with psycopg.connect(database_url, connect_timeout=10) as connection:
        connection.cursor().executemany(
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
