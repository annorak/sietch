"""Render the four Appendix A letters with strict uppercase placeholder names."""

from collections.abc import Mapping, Sequence
from datetime import date
from decimal import Decimal
from typing import Literal

from jinja2 import Environment, PackageLoader, StrictUndefined

from permits.requests.laws import RecordsLaw

LetterTemplate = Literal["state_request", "federal_request", "follow_up", "bulk_export"]
_ENVIRONMENT = Environment(
    loader=PackageLoader("permits.requests", "templates"),
    undefined=StrictUndefined,
    autoescape=False,
    keep_trailing_newline=True,
)


def render_letter(template_name: str, context: Mapping[str, object]) -> str:
    """Render state_request, federal_request, follow_up or bulk_export.

    Context keys match Appendix A uppercase names. Missing keys raise
    jinja2.UndefinedError rather than silently generating an incomplete letter.
    """
    name = template_name.removesuffix(".j2")
    if name not in {"state_request", "federal_request", "follow_up", "bulk_export"}:
        raise ValueError(f"Unknown letter template: {template_name}")
    return _ENVIRONMENT.get_template(f"{name}.j2").render(context)


def render_request_letter(
    *,
    template_name: Literal["state_request", "federal_request"],
    law: RecordsLaw,
    agency_name: str,
    permit_types: Sequence[str],
    date_from: date | None,
    date_to: date,
    requester_name: str = "TODO: requester name",
    organization: str = "TODO: organization",
    email: str = "TODO: email",
    phone: str = "TODO: phone",
    mailing_address: str = "TODO: mailing address",
    fee_limit: Decimal | int = 100,
    fee_category: str = "TODO: verify fee category",
) -> str:
    """Draft a formal request with visible placeholders for coordinator inputs.

    The caller chooses federal_request only for a federal issuer. Geography
    alone must not select federal FOIA for tribal or other issuers.
    """
    if date_from is not None and date_from > date_to:
        raise ValueError("date_from must not be after date_to")
    if not permit_types:
        raise ValueError("At least one permit type is required")
    if fee_limit < 0:
        raise ValueError("fee_limit must be nonnegative")
    letter = render_letter(
        template_name,
        {
            "STATE_LAW_NAME": law.statute_name,
            "STATUTE_CITATION": law.citation,
            "AGENCY_NAME": agency_name,
            "PERMIT_TYPES": ", ".join(permit_types),
            "DATE_FROM": date_from.isoformat()
            if date_from
            else "the earliest available record",
            "DATE_TO": date_to.isoformat(),
            "RECORD_DESCRIPTION": f"An electronic export of {', '.join(permit_types)} permit records",
            "REQUESTER_NAME": requester_name,
            "ORGANIZATION": organization,
            "EMAIL": email,
            "PHONE": phone,
            "MAILING_ADDRESS": mailing_address,
            "FEE_LIMIT": str(fee_limit),
            "FEE_CATEGORY": fee_category,
        },
    )
    if law.review_status == "todo":
        return (
            "DRAFT - TODO: verify statute, deadline, residency, appeal and fee rules before filing.\n\n"
            + letter
        )
    return letter
