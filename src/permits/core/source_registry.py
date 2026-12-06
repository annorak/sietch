"""Reviewed aggregation registry entries shared by the planner and finder."""

import re
from pathlib import Path
from typing import Annotated, Self
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from permits.core.discovery import evidence_urls
from permits.core.models import Candidate, Params
from permits.core.yaml import parse_yaml

IssuerId = Annotated[str, Field(pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$")]
Code = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]*$")]


class CoveredCell(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    issuer_id: IssuerId
    permit_type: Code


class RegistryEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    issuer_id: IssuerId
    url: str
    platform: Code
    config: Params
    cells: list[CoveredCell] = Field(min_length=1)

    @field_validator("url")
    @classmethod
    def check_url(cls, value: str) -> str:
        url = urlsplit(value)
        if (
            url.scheme not in {"http", "https"}
            or not url.hostname
            or url.username is not None
            or any(c.isspace() for c in value)
        ):
            raise ValueError(
                "Expected an absolute HTTP or HTTPS URL without credentials"
            )
        return value

    @model_validator(mode="after")
    def check_cells(self) -> Self:
        if len(set(self.cells)) != len(self.cells):
            raise ValueError("Duplicate covered cell")
        return self

    @property
    def evidence_urls(self) -> list[str]:
        review = self.config.get("bulk_review")
        citation = review.get("evidence_url") if isinstance(review, dict) else None
        references = [self.url, citation] if isinstance(citation, str) else [self.url]
        return evidence_urls(*references)

    def candidate(self) -> Candidate:
        return Candidate(
            issuer_id=self.issuer_id,
            url=self.url,
            finder="finder-registry",
            platform_guess=self.platform,
            config=self.config,
            cells=[(cell.issuer_id, cell.permit_type) for cell in self.cells],
            confidence=1.0,
            evidence_urls=self.evidence_urls,
        )


class RegistryFile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sources: list[RegistryEntry]


def load_registry_entries(
    directory: Path = Path("config/sources"),
) -> list[RegistryEntry]:
    if not directory.is_dir():
        raise ValueError(f"Source registry directory does not exist: {directory}")
    paths = sorted((directory / "states").glob("*.yaml"))
    federal = directory / "federal.yaml"
    if federal.is_file():
        paths.insert(0, federal)

    entries: list[RegistryEntry] = []
    seen: set[tuple[str, str]] = set()
    for path in paths:
        if path != federal and not re.fullmatch("[A-Z]{2}", path.stem):
            raise ValueError(f"{path}: expected a two-letter state or territory code")
        try:
            document = RegistryFile.model_validate(parse_yaml(path.read_bytes()))
        except ValueError as error:
            raise ValueError(f"{path}: {error}") from error
        for entry in document.sources:
            key = (entry.issuer_id, entry.url)
            if key in seen:
                raise ValueError(
                    f"{path}: repeated source {key}; list its cells in one entry"
                )
            seen.add(key)
            entries.append(entry)
    return entries
