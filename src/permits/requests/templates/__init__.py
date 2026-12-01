"""Render correspondence from the reviewed records-request templates."""

from datetime import date
from typing import Literal

from permits.core.models import Issuer


def render_letter(
    template: Literal["state_local", "foia", "follow_up", "bulk_export"],
    issuer: Issuer,
    permit_types: list[str],
    date_from: date | None,
    date_to: date,
    requester: str,
    law: str,
) -> str:
    """Prepare a letter for coordinator review using the selected template."""
    raise NotImplementedError
