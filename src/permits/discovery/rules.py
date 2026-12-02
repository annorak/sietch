"""Reviewed state rules for expected issuer and permit-type cells."""

from pathlib import Path
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from permits.core.models import Issuer, Params
from permits.core.yaml import parse_yaml

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class RuleModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Predicate(RuleModel):
    kind: (
        Literal[
            "county",
            "municipality",
            "township",
            "special_district",
            "state_agency",
            "federal_agency",
            "tribe",
            "tribal_organization",
        ]
        | None
    ) = None
    in_building_permit_survey: bool | None = None
    name_contains: Text | None = None

    @model_validator(mode="after")
    def require_predicate(self) -> Self:
        if not self.model_fields_set:
            raise ValueError("A rule must have at least one predicate")
        if any(getattr(self, name) is None for name in self.model_fields_set):
            raise ValueError("Predicates cannot be null")
        return self

    def matches(self, issuer: Issuer, in_building_permit_survey: bool) -> bool:
        return (
            (self.kind is None or self.kind == issuer.kind)
            and (
                self.in_building_permit_survey is None
                or self.in_building_permit_survey == in_building_permit_survey
            )
            and (
                self.name_contains is None
                or self.name_contains.casefold() in issuer.name.casefold()
            )
        )


class Expectation(RuleModel):
    when: Predicate
    expect: list[Text] = Field(min_length=1)
    note: Text | None = None


class Exclusion(RuleModel):
    when: Predicate
    permit_types: list[Text] = Field(min_length=1)
    note: Text | None = None


class StateRules(RuleModel):
    state: Annotated[str, StringConstraints(pattern=r"^[A-Z]{2}$")]
    version: int = Field(default=1, strict=True, ge=1, le=1)
    rules: list[Expectation]
    not_applicable: list[Exclusion] = Field(default_factory=list)

    def validate_codes(self, codes: set[str]) -> None:
        entries: list[Expectation | Exclusion] = [*self.rules, *self.not_applicable]
        for rule in entries:
            permits = (
                rule.expect if isinstance(rule, Expectation) else rule.permit_types
            )
            if len(set(permits)) != len(permits):
                raise ValueError(f"{self.state}: duplicate permit codes in rule")
            if unknown := set(permits) - codes:
                raise ValueError(
                    f"{self.state}: unknown permit codes: {sorted(unknown)}"
                )


def load_rules(directory: Path, codes: set[str]) -> dict[str, StateRules]:
    loaded = {}
    for path in sorted(directory.glob("*.yaml")):
        rules = StateRules.model_validate(parse_yaml(path.read_bytes()))
        if path.stem != rules.state:
            raise ValueError(f"{path}: filename must match state {rules.state}")
        rules.validate_codes(codes)
        loaded[rules.state] = rules
    return loaded


def expected_permit_types(
    issuer: Issuer, rules: StateRules | Params, *, in_building_permit_survey: bool
) -> set[str]:
    """Union matching expectations, then remove reviewed exclusions."""
    if not isinstance(rules, StateRules):
        rules = StateRules.model_validate(rules)
    if (issuer.state_code or "US") != rules.state:
        return set()
    expected = {
        code
        for rule in rules.rules
        if rule.when.matches(issuer, in_building_permit_survey)
        for code in rule.expect
    }
    excluded = {
        code
        for rule in rules.not_applicable
        if rule.when.matches(issuer, in_building_permit_survey)
        for code in rule.permit_types
    }
    return expected - excluded
