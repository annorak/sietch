"""Coverage publication evidence and the six section 5.4 target measurements."""

from datetime import date
from typing import Annotated, Any, Literal, Self

from psycopg import Connection
from psycopg.rows import dict_row
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from permits.checks.signoff_evidence import (
    FILED_REQUEST_SQL,
    SourceChecks,
    is_current,
    is_waived,
)
from permits.checks.tier1 import required_tier1_checks
from permits.db.recall import recall_evidence

type Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
type Metric = Literal[
    "building_population",
    "federal_online",
    "federal_state",
    "tier1",
    "precision",
    "recall",
]
FINAL_CELL_STATUSES = frozenset(
    {
        "covered",
        "partial",
        "blocked",
        "no_online_source",
        "requested",
        "received",
        "not_public",
        "not_applicable",
    }
)


class ReviewModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Publication(ReviewModel):
    """A person attests that the coverage report was published at this location."""

    published_by: Text
    location: Text


class HumanEvidence(ReviewModel):
    reviewed_by: Text
    evidence: Text


class FederalOnlineScope(HumanEvidence):
    """Review of online source links and explicit offline cell classifications."""

    note: Text


class AttributionSample(ReviewModel):
    source_id: Text
    issuer_id: Text
    permit_type: Text
    issuer_correct: bool
    permit_type_correct: bool


class PrecisionAudit(HumanEvidence):
    sample_method: Text
    samples: Annotated[list[AttributionSample], Field(min_length=100, max_length=100)]

    @model_validator(mode="after")
    def unique_sources(self) -> Self:
        if len({sample.source_id for sample in self.samples}) != 100:
            raise ValueError("Precision audit requires 100 distinct sampled sources")
        return self


class TargetMiss(HumanEvidence):
    metric: Metric
    reason: Text


class CoverageReview(ReviewModel):
    """Human evidence bound to BACKFILL_AS_OF by the containing sign-off review."""

    publication: Publication | None = None
    federal_online_scope: FederalOnlineScope | None = None
    precision_audit: PrecisionAudit | None = None
    target_misses: list[TargetMiss] = Field(default_factory=list)

    @model_validator(mode="after")
    def unique_misses(self) -> Self:
        metrics = [miss.metric for miss in self.target_misses]
        if len(set(metrics)) != len(metrics):
            raise ValueError("Explain each target miss once")
        return self


def _percent(numerator: int, denominator: int) -> str:
    if denominator == 0:
        return f"unknown ({numerator}/{denominator}, zero denominator)"
    return f"{100 * numerator / denominator:.2f}% ({numerator}/{denominator})"


def evaluate_coverage(
    db: Connection[Any],
    review: CoverageReview | None,
    as_of: date,
    checks: SourceChecks,
) -> tuple[bool, list[tuple[str, str, str]]]:
    """Measure current durable state without writing or inventing missing evidence."""
    with db.cursor(row_factory=dict_row) as cursor:
        cells = cursor.execute(
            f"""
            SELECT c.issuer_id,c.permit_type,c.status::text,i.level::text,i.population,
                   EXISTS (
                       SELECT 1 FROM source_cells sc JOIN sources s USING(source_id)
                       WHERE sc.issuer_id=c.issuer_id AND sc.permit_type=c.permit_type
                         AND s.issuer_id IS NOT NULL
                   ) AS online,
                   filed.issuer_id IS NOT NULL AS filed
            FROM cells c JOIN issuers i USING(issuer_id)
            LEFT JOIN (
                SELECT DISTINCT issuer_id, unnest(permit_types) AS permit_type
                FROM records_requests WHERE {FILED_REQUEST_SQL}
            ) filed USING(issuer_id,permit_type)
            WHERE c.retired_at IS NULL ORDER BY c.issuer_id,c.permit_type
            """
        ).fetchall()
        attributions = cursor.execute(
            """
            SELECT sc.source_id,sc.issuer_id,sc.permit_type
            FROM source_cells sc JOIN sources s USING(source_id)
            JOIN cells c ON c.issuer_id=sc.issuer_id AND c.permit_type=sc.permit_type
            WHERE s.issuer_id IS NOT NULL AND c.retired_at IS NULL AND sc.source_id=ANY(%s)
            """,
            (
                [s.source_id for s in review.precision_audit.samples]
                if review and review.precision_audit
                else [],
            ),
        ).fetchall()

    rows: list[tuple[str, str, str]] = []
    misses = {miss.metric: miss for miss in review.target_misses} if review else {}
    passed = True

    def add(
        metric: Metric, target: str, measured: str, meets: bool, explanation: str
    ) -> None:
        nonlocal passed
        miss = misses.get(metric)
        if not meets and miss is not None:
            explanation += (
                f" Miss explained by {miss.reviewed_by}: {miss.reason}"
                f" Evidence: {miss.evidence}."
            )
        elif not meets:
            passed = False
            explanation += " No written explanation for this target miss."
        rows.append((target, measured, explanation))

    publication = review.publication if review else None
    if publication is None:
        passed = False
    rows.append(
        (
            "5.2 coverage report published",
            "attested" if publication else "unknown",
            f"{publication.published_by} attests publication at {publication.location} "
            f"for BACKFILL_AS_OF={as_of}."
            if publication
            else "Missing human publication attestation naming the publisher and report location.",
        )
    )
    final = sum(cell["status"] in FINAL_CELL_STATUSES for cell in cells)
    if not cells or final != len(cells):
        passed = False
    rows.append(
        (
            "100% cells with final status (hard requirement)",
            _percent(final, len(cells)),
            "Every active expected cell must have a final status.",
        )
    )

    applicable = [cell for cell in cells if cell["status"] != "not_applicable"]
    building = [cell for cell in applicable if cell["permit_type"] == "building"]
    known = [
        cell
        for cell in building
        if cell["population"] is not None and cell["population"] >= 0
    ]
    missing_population = len(building) - len(known)
    population = sum(cell["population"] for cell in known)
    covered_population = sum(
        cell["population"]
        for cell in known
        if cell["status"] == "covered" and cell["online"]
    )
    add(
        "building_population",
        "90% building-permit cells covered online, population weighted",
        _percent(covered_population, population),
        population > 0
        and covered_population * 10 >= population * 9
        and missing_population == 0,
        f"{len(building)} applicable building cells. {missing_population} have unknown or invalid population. "
        "Covered cells require a linked permit source. Unknown populations prevent a proven percentage.",
    )

    federal = [cell for cell in applicable if cell["level"] == "federal"]
    online = [cell for cell in federal if cell["online"]]
    unclassified = [
        cell
        for cell in federal
        if not cell["online"]
        and cell["status"] not in {"no_online_source", "not_public"}
    ]
    scope = review.federal_online_scope if review else None
    federal_covered = sum(cell["status"] == "covered" for cell in online)
    scope_text = (
        f"Scope reviewed by {scope.reviewed_by}: {scope.note} Evidence: {scope.evidence}."
        if scope
        else "Missing human review of federal online publication scope."
    )
    add(
        "federal_online",
        "100% federal cells covered where published online",
        _percent(federal_covered, len(online)),
        bool(online)
        and federal_covered == len(online)
        and not unclassified
        and scope is not None,
        f"{len(federal)} applicable federal cells. Online publication remains unclassified for {len(unclassified)}. "
        "Linked permit sources identify online publication. The offline statuses are no_online_source and not_public. "
        + scope_text,
    )
    federal_state = [
        cell for cell in applicable if cell["level"] in {"federal", "state"}
    ]
    covered_requested = sum(
        cell["status"] == "covered" or cell["filed"] for cell in federal_state
    )
    add(
        "federal_state",
        "100% federal and state cells covered or requested",
        _percent(covered_requested, len(federal_state)),
        bool(federal_state) and covered_requested == len(federal_state),
        "Each applicable federal and state cell needs covered status or a matching request with filing metadata.",
    )

    passing_sources = 0
    unwaived = []
    for source in checks.sources:
        all_passed = True
        for name in required_tier1_checks(source["platform"]):
            check = checks.latest.get((source["source_id"], name))
            if check is None or not is_current(check, source, as_of):
                all_passed = False
                unwaived.append(f"{source['source_id']}/{name}")
            elif not check["passed"]:
                all_passed = False
                if not is_waived(check):
                    unwaived.append(f"{source['source_id']}/{name}")
        passing_sources += all_passed
    if unwaived:
        passed = False
    add(
        "tier1",
        "99% of sources passing their required Tier 1 checks, with waivers for the rest",
        _percent(passing_sources, len(checks.sources)),
        bool(checks.sources)
        and passing_sources * 100 >= len(checks.sources) * 99
        and not unwaived,
        "Uses the latest results for each permit source. "
        f"Missing, stale or unwaived checks: {', '.join(unwaived) or 'none'}. "
        "Each failed check needs its own waiver.",
    )

    audit = review.precision_audit if review else None
    links = {
        (row["source_id"], row["issuer_id"], row["permit_type"]) for row in attributions
    }
    if audit is None:
        correct = 0
        sample_count = 0
        precision_text = f"No human precision audit supplied for the {len(checks.sources)} permit sources."
    else:
        sample_count = len(audit.samples)
        correct = sum(
            sample.issuer_correct
            and sample.permit_type_correct
            and (sample.source_id, sample.issuer_id, sample.permit_type) in links
            for sample in audit.samples
        )
        precision_text = (
            f"Reviewed by {audit.reviewed_by}; method: {audit.sample_method}. "
            f"Evidence: {audit.evidence}. Both issuer and permit-type attribution must be correct "
            "and match an active source-cell link. Unknown or retired links count as incorrect."
        )
    add(
        "precision",
        "98% precision over 100 sampled sources, issuer and permit type",
        _percent(correct, sample_count),
        sample_count == 100 and correct >= 98,
        precision_text,
    )
    recall = recall_evidence(db, as_of)
    if recall is None:
        rows.append(
            (
                "90% recall over 50 independently searched absent-source cells",
                "not applicable (zero eligible cells)",
                "No active no_online_source cells and no saved recall audit for this cutoff.",
            )
        )
    else:
        confirmed, sampled, explanation = recall
        add(
            "recall",
            "90% recall over 50 independently searched absent-source cells",
            _percent(confirmed, sampled),
            sampled == 50 and confirmed >= 45,
            explanation,
        )
    return passed, rows
