"""Value contracts for the planned per-cell discovery ladder."""

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from ipaddress import ip_address
from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID

from permits.core.models import Candidate


def is_public_discovery_host(host: str) -> bool:
    """Check a literal host without resolving names or probing a destination."""
    host = host.rstrip(".").casefold()
    try:
        return ip_address(host).is_global
    except ValueError:
        return "." in host and host != "localhost" and not host.endswith(".localhost")


def evidence_urls(*addresses: str) -> list[str]:
    """List public HTTP locations for display. The original evidence stays with its task."""
    locations = []
    for address in addresses:
        try:
            url = urlsplit(address)
        except ValueError:
            continue  # Malformed references remain in the declaration for verification.
        if url.scheme in {"http", "https"} and url.hostname:
            location = url._replace(
                netloc=url.netloc.rsplit("@", 1)[-1], query="", fragment=""
            ).geturl()
            if location not in locations:
                locations.append(location)
    return locations


class DiscoveryStage(StrEnum):
    F1 = "F1"
    F2 = "F2"
    F3 = "F3"
    F4 = "F4"
    F5 = "F5"
    F6 = "F6"


@dataclass(frozen=True)
class CellKey:
    issuer_id: str
    permit_type: str


@dataclass(frozen=True)
class DiscoveryEpisode:
    episode_id: UUID
    run_id: UUID
    cells: tuple[CellKey, ...]
    backfill_as_of: date
    trigger_task_id: int | None


@dataclass(frozen=True)
class RawEvidence:
    """Original fetch provenance, including when reused without a new request."""

    fetch_id: UUID
    sha256: str
    s3_key: str
    fetched_at: datetime


@dataclass(frozen=True)
class CellAttempt:
    """One claim execution, identified across its running and terminal records."""

    attempt_id: UUID
    episode_id: UUID
    cell: CellKey
    stage: DiscoveryStage
    finder: str
    task_id: int | None
    ran_at: datetime
    outcome: Literal["running", "complete", "skipped", "incomplete"]
    reason: str
    evidence: tuple[RawEvidence, ...]
    candidate_ids: tuple[int, ...]

    @property
    def candidate_count(self) -> int:
        return len(set(self.candidate_ids))


@dataclass(frozen=True)
class RequestIdentity:
    """Exact request within an account/policy scope, without credential material.

    classifier_version identifies both the model and the prompt version.
    """

    provider: str
    account_scope: str
    policy_version: str
    method: Literal["GET", "POST"]
    url: str
    query: tuple[tuple[str, str], ...]
    public_headers: tuple[tuple[str, str], ...]
    body_sha256: str
    classifier_version: str | None


@dataclass(frozen=True)
class CachedResponse:
    request: RequestIdentity
    evidence: RawEvidence


@dataclass(frozen=True)
class DiscoveryBudget:
    run_id: UUID
    finder: str
    request_limit: int
    dollar_limit: Decimal


class FinderBudgetExceeded(Exception):
    """The run lacks the request allowance or funds for the next physical send."""


@dataclass(frozen=True)
class BudgetReservation:
    reservation_id: UUID
    run_id: UUID
    finder: str
    task_id: int
    request: RequestIdentity
    requests: int
    maximum_dollars: Decimal


@dataclass(frozen=True)
class BudgetSettlement:
    reservation_id: UUID
    requests: int
    dollars: Decimal
    charge: Literal["known", "unknown"]
    evidence: tuple[RawEvidence, ...]


@dataclass(frozen=True)
class CandidateReview:
    candidate_id: int


@dataclass(frozen=True)
class SourceReview:
    source_id: str


@dataclass(frozen=True)
class DeadItemReview:
    task_id: int


@dataclass(frozen=True)
class ExhaustedCellReview:
    episode_id: UUID
    cell: CellKey


type ReviewSubject = (
    CandidateReview | SourceReview | DeadItemReview | ExhaustedCellReview
)


@dataclass(frozen=True)
class ReviewItem:
    review_id: UUID
    subject: ReviewSubject
    revision: int
    reason: str
    evidence: tuple[RawEvidence, ...]
    evidence_urls: tuple[str, ...]


@dataclass(frozen=True)
class SubmitCandidate:
    """Operator-supplied URL, publisher, platform and cells use normal verification."""

    candidate: Candidate
    evidence: tuple[RawEvidence, ...]


type ReviewAction = (
    SubmitCandidate
    | Literal[
        "verify", "reject", "retry", "accept_failure", "no_online_source", "defer"
    ]
)


@dataclass(frozen=True)
class ReviewDecision:
    review_id: UUID
    revision: int
    reviewer: str
    decided_at: datetime
    time_spent_seconds: int
    reason: str
    evidence_urls: tuple[str, ...]
    action: ReviewAction


@dataclass(frozen=True)
class DiscoveryAudit:
    """Freeze subjects and population at drawn_at; smaller populations use all.

    Precision targets 100 sources and recall targets 50 cells. A smaller draw
    records population_size so it cannot masquerade as the full target sample.
    """

    audit_id: UUID
    kind: Literal["precision", "recall"]
    backfill_as_of: date
    drawn_at: datetime
    population_size: int
    seed: int
    sampling_version: str
    subjects: tuple[SourceReview | CellKey, ...]


@dataclass(frozen=True)
class AuditFinding:
    audit_id: UUID
    subject: SourceReview | CellKey
    reviewer: str
    reviewed_at: datetime
    time_spent_seconds: int
    reason: str
    passed: bool
    evidence: tuple[RawEvidence, ...]
    evidence_urls: tuple[str, ...]
