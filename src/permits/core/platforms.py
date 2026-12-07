"""Terms and production acceptance recorded in the reviewed platform registry."""

from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, TypeAdapter

from permits.core.smoke_receipt import SmokeReceipt, validate_receipts
from permits.core.yaml import parse_yaml

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
PlatformName = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]*$")]
REQUIRED_PORTALS = 3


class TermsReview(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["reviewed", "pending_review", "not_applicable"]
    note: Text


class VendorPlatform(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["vendor"]
    terms: TermsReview | None = None
    receipts: list[SmokeReceipt] = Field(
        default_factory=list, max_length=REQUIRED_PORTALS
    )

    def accepts(self, version: str) -> bool:
        return (
            self.terms is not None
            and self.terms.status == "reviewed"
            and len(self.receipts) == REQUIRED_PORTALS
            and all(receipt.connector_version == version for receipt in self.receipts)
        )


class VendorAccessReview(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["vendor_review"]
    terms: TermsReview


class EstablishedPlatform(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["api", "file", "mock"]
    terms: TermsReview
    evidence: Text


PlatformEntry = Annotated[
    VendorPlatform | VendorAccessReview | EstablishedPlatform,
    Field(discriminator="kind"),
]
_PLATFORMS = TypeAdapter(dict[PlatformName, PlatformEntry])


def load_platforms(
    path: Path = Path("config/platforms.yaml"),
) -> dict[str, PlatformEntry]:
    return _read_platforms(path.resolve())


@lru_cache(maxsize=1)
def _read_platforms(path: Path) -> dict[str, PlatformEntry]:
    """Workers receive a new registry and start a new process on rollout."""
    entries = _PLATFORMS.validate_python(parse_yaml(path.read_bytes()))
    for name, entry in entries.items():
        if isinstance(entry, VendorPlatform):
            validate_receipts(name, entry.receipts)
    return entries
