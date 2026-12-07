"""Evidence printed by a successful fresh vendor staging smoke test."""

from collections.abc import Sequence
from datetime import date, datetime
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StringConstraints,
    field_validator,
    model_validator,
)

NonBlank = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
PositiveCount = Annotated[int, Field(strict=True, gt=0)]


class ReceiptWindow(BaseModel):
    # The connector owns the remaining window parameters, e.g. the permit module.
    model_config = ConfigDict(extra="allow")

    start: date = Field(alias="from", strict=True)
    end: date = Field(alias="to", strict=True)

    @field_validator("start", "end", mode="before")
    @classmethod
    def parse_date(cls, value: object) -> object:
        return date.fromisoformat(value) if isinstance(value, str) else value

    @model_validator(mode="after")
    def check_bounds(self) -> Self:
        if self.start > self.end:
            raise ValueError("Window start must be on or before its end")
        return self


class SmokeReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid")

    platform: NonBlank
    mode: Literal["fresh_live"]
    fresh_live_acceptance: StrictBool
    source_id: NonBlank
    portal_identity: tuple[NonBlank, str] | tuple[NonBlank, NonBlank, NonBlank]
    connector_version: NonBlank
    archived_connector_versions: list[NonBlank]
    window: ReceiptWindow
    window_task_id: PositiveCount
    saved_count: PositiveCount
    expected_count: PositiveCount
    fetch_ids: list[UUID] = Field(min_length=1)
    latest_fetch_at: AwareDatetime = Field(strict=True)
    pending_detail_specs: int = Field(strict=True, ge=0)

    @field_validator("latest_fetch_at", mode="before")
    @classmethod
    def parse_timestamp(cls, value: object) -> object:
        return datetime.fromisoformat(value) if isinstance(value, str) else value

    @model_validator(mode="after")
    def check_portal_identity(self) -> Self:
        authority, *tenant = self.portal_identity
        if any(part != part.lower().strip() for part in self.portal_identity):
            raise ValueError(
                "Expected the canonical portal identity from the smoke gate"
            )
        match self.platform:
            case "opengov":
                valid = (
                    authority == "opengov"
                    and len(tenant) == 1
                    and bool(tenant[0])
                    and "." not in tenant[0]
                )
            case "energov":
                valid = all(tenant) and (
                    len(tenant) == 1 or authority == "tylerhost.net"
                )
            case "accela" if authority == "accela.com":
                valid = len(tenant) == 1
            case _:
                valid = tenant == [""]
        if not valid:
            raise ValueError(f"Invalid {self.platform} portal identity")
        return self

    @model_validator(mode="after")
    def check_evidence(self) -> Self:
        if not self.fresh_live_acceptance:
            raise ValueError("Staging acceptance requires a fresh live claim")
        if self.saved_count != self.expected_count:
            raise ValueError("Saved count must equal the publisher's expected count")
        if self.archived_connector_versions != [self.connector_version]:
            raise ValueError(
                "Archived responses must match the tested connector version"
            )
        return self


def validate_receipts(platform: str, receipts: Sequence[SmokeReceipt]) -> None:
    if any(receipt.platform != platform for receipt in receipts):
        raise ValueError(f"{platform}: receipt belongs to a different platform")
    if (
        len({r.source_id for r in receipts}) != len(receipts)
        or len({r.portal_identity for r in receipts}) != len(receipts)
        or len({r.window_task_id for r in receipts}) != len(receipts)
    ):
        raise ValueError(
            f"{platform}: receipts must use distinct sources, portals and tasks"
        )
    fetch_ids = [fetch_id for receipt in receipts for fetch_id in receipt.fetch_ids]
    if len(set(fetch_ids)) != len(fetch_ids):
        raise ValueError(f"{platform}: duplicate evidence fetch ID")
