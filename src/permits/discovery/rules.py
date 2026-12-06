"""National and jurisdiction rules for expected issuer and permit-type cells."""

import re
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
    national_codes = (
        {code for rule in loaded["US"].rules for code in rule.expect}
        if "US" in loaded
        else set()
    )
    for state, definition in loaded.items():
        if state == "US":
            for expectation in definition.rules:
                validate_rule_citation(expectation.note, scope=state)
        for exclusion in definition.not_applicable:
            if state == "US" or national_codes.intersection(exclusion.permit_types):
                validate_rule_citation(exclusion.note, scope=state)
    return loaded


def validate_rule_citation(note: str | None, *, scope: str) -> None:
    """Require an explanation followed by a URL or an explicit statute citation."""
    text = note or ""
    citation = re.search(r"https?://\S+|statute:\s*\S.+", text, re.IGNORECASE)
    if citation is None or not text[: citation.start()].strip(" .;:"):
        raise ValueError(
            f"{scope}: national expectations and baseline exclusions require "
            "an explanatory note followed by an official URL or 'statute: <citation>'"
        )


def expected_permit_types(
    issuer: Issuer, rules: StateRules | Params, *, in_building_permit_survey: bool
) -> set[str]:
    """Return the permit types supported by one rules file for this issuer."""
    if not isinstance(rules, StateRules):
        rules = StateRules.model_validate(rules)
    proofs = matching_expectations(
        issuer, [rules], in_building_permit_survey=in_building_permit_survey
    )
    return {code for code, proof in proofs.get(rules.state, {}).items() if proof}


def matching_expectations(
    issuer: Issuer,
    definitions: list[StateRules],
    *,
    in_building_permit_survey: bool,
) -> dict[str, dict[str, list[Expectation]]]:
    """Apply scopes in order; empty proof records an explicit exclusion."""
    proofs: dict[str, dict[str, list[Expectation]]] = {}
    for definition in definitions:
        if definition.state != "US" and issuer.state_code != definition.state:
            continue
        matching: dict[str, list[Expectation]] = {}
        matched = [
            rule
            for rule in definition.rules
            if rule.when.matches(issuer, in_building_permit_survey)
        ]
        for rule in matched:
            for code in rule.expect:
                matching.setdefault(code, []).append(rule)
        proofs[definition.state] = matching
        excluded = {
            code
            for exclusion in definition.not_applicable
            if exclusion.when.matches(issuer, in_building_permit_survey)
            for code in exclusion.permit_types
        }
        for previous in proofs.values():
            for code in excluded:
                previous[code] = []
    return proofs
