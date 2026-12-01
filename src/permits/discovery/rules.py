"""State-specific rules for expected issuer and permit-type cells."""

from permits.core.models import Issuer, Params


def expected_permit_types(
    issuer: Issuer, rules: Params, *, in_building_permit_survey: bool
) -> set[str]:
    """Return the permit codes expected for this issuer under the reviewed rules."""
    raise NotImplementedError
