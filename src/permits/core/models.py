"""Connector values and typed snapshots of the section 8.1 tables."""

from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from enum import Enum, StrEnum
from typing import BinaryIO, Literal
from uuid import UUID

type Json = None | bool | int | float | str | list[Json] | dict[str, Json]
type Params = dict[str, Json]
type Lane = Literal["http", "browser", "discovery"]
type TaskScope = Literal["source", "item"]
type ItemFailure = Literal["gone", "broken", "blocked", "exhausted"]
type Origin = Literal["crawler", "manual", "records_request"]
type RequestStatus = Literal[
    "draft",
    "filed",
    "acknowledged",
    "fee_requested",
    "fee_paid",
    "partially_fulfilled",
    "fulfilled",
    "denied",
    "appealed",
    "closed",
]


@dataclass(frozen=True)
class ProviderRequest:
    provider: str
    account_scope: str
    policy_version: str
    classifier_version: str | None
    max_dollars: Decimal
    cache_days: int
    endpoint: str = ""
    storage_rights: bool = True
    secret_headers: dict[str, str] = field(
        default_factory=dict, repr=False, compare=False
    )


class BuiltinFinder(StrEnum):
    """Finder platforms whose issuer route is implemented by issuer_search."""

    REGISTRY = "finder-registry"
    SOCRATA = "finder-socrata-catalog"
    ARCGIS_ONLINE = "finder-arcgis-online"
    ARCGIS_HUB = "finder-arcgis-hub"
    DATA_GOV = "finder-data-gov"
    CERTIFICATES = "finder-certificate-transparency"
    COMMON_CRAWL = "finder-common-crawl"
    WEBSITE = "finder-website-crawl"
    SEARCH = "finder-search-llm"


class Outcome(str, Enum):
    """Signal that the worker translates into a durable task transition."""

    DONE = "done"
    RETRY = "retry"
    SPLIT = "split"
    BLOCKED = "blocked"
    GONE = "gone"
    BROKEN = "broken"
    CAPPED = "capped"


@dataclass(frozen=True)
class TaskSpec:
    """Work to enqueue. A missing host inherits the source host."""

    kind: str
    params: Params
    lane: Lane = "http"
    host: str | None = None
    priority: int = 100
    expected_count: int | None = None
    scope: TaskScope = "source"


@dataclass
class ProbeResult:
    """Evidence and normalized config returned by a platform probe."""

    ok: bool
    platform: str
    config: Params
    access: Literal["public", "login_required", "captcha", "blocked"]
    issuer_hint: str | None
    earliest_date: str | None
    reported_total: int | None
    notes: str = ""
    blocked_reason: str | None = None


@dataclass(frozen=True, kw_only=True)
class Candidate:
    """Discovery observation. Postgres assigns the ID and time on insertion."""

    url: str
    finder: str
    issuer_id: str | None
    platform_guess: str | None
    confidence: float | None
    status: Literal["new", "verified", "rejected", "needs_review"] = "new"
    reject_reason: str | None = None
    candidate_id: int | None = None
    found_at: datetime | None = None
    config: Params = field(default_factory=dict)
    cells: list[tuple[str, str]] = field(default_factory=list)
    evidence_urls: list[str] = field(default_factory=list)


@dataclass(frozen=True, kw_only=True)
class Verification:
    """Probe evidence to persist with the owned verification task."""

    status: Literal["verified", "rejected", "needs_review"]
    reason: str
    platform: str | None = None
    config: Params = field(default_factory=dict)
    final_url: str | None = None
    earliest_date: str | None = None
    latest_date: date | None = None
    reported_total: int | None = None
    blocked: bool = False


@dataclass
class Result:
    """A task's proposed outcome. Every outcome except DONE requires a note."""

    outcome: Outcome
    next_tasks: list[TaskSpec] = field(default_factory=list)
    saved_count: int | None = None
    expected_count: int | None = None
    note: str = ""
    retry_after_s: int | None = None
    candidates: list[Candidate] = field(default_factory=list)
    verification: Verification | None = None
    month_counts: dict[str, int] | None = None
    plain_403: bool = False
    reconciliation: dict[str, int] | None = None
    finder_report: Params | None = None


@dataclass(frozen=True, kw_only=True)
class Issuer:
    """Issuer identity and the seed from which it was established."""

    issuer_id: str
    level: Literal["federal", "state", "territory", "local", "tribal"]
    kind: str
    name: str
    state_code: str | None
    census_gov_id: str | None
    fips_place: str | None
    fips_county: str | None
    population: int | None
    website: str | None
    parent_issuer_id: str | None
    seed_source: str
    created_at: datetime


@dataclass(frozen=True, kw_only=True)
class Cell:
    """Coverage and evidence for an expected issuer and permit type."""

    issuer_id: str
    permit_type: str
    status: Literal[
        "expected",
        "searching",
        "covered",
        "partial",
        "blocked",
        "no_online_source",
        "requested",
        "received",
        "not_public",
        "not_applicable",
    ]
    covered_from: date | None
    covered_to: date | None
    reason: str | None
    evidence: Params
    updated_at: datetime
    retired_at: datetime | None = None


@dataclass(frozen=True, kw_only=True)
class Source:
    """A platform configuration, including issuer-less discovery sources."""

    source_id: str
    issuer_id: str | None
    platform: str
    config: Params
    host: str | None
    status: Literal["active", "paused", "blocked", "gone", "broken", "done"]
    date_from: date | None
    date_to: date | None
    reported_total: int | None
    last_success_at: datetime | None
    notes: str | None
    created_at: datetime
    item_failure_kind: ItemFailure | None = None
    item_failure_count: int = 0


@dataclass(frozen=True, kw_only=True)
class Task:
    """Queue snapshot with its source joined on tasks.source_id for dispatch."""

    task_id: int
    source: Source
    lane: Lane
    kind: str
    params: Params
    params_hash: str
    parent_task_id: int | None
    finder_run_id: UUID | None = None
    host: str
    priority: int
    status: Literal["ready", "running", "done", "dead", "blocked", "split"]
    attempts: int
    max_attempts: int
    next_attempt_at: datetime
    lease_until: datetime | None
    claim_deadline: datetime | None = None
    worker_id: str | None
    outcome: Outcome | None
    last_error: str | None
    expected_count: int | None
    saved_count: int | None
    created_at: datetime
    finished_at: datetime | None

    month_counts: dict[str, int] | None = None
    scope: TaskScope = "source"
    plain_403_count: int = 0
    stopped_by_task_id: int | None = None
    reconciliation: dict[str, int] | None = None
    finder_report: Params | None = None

    @property
    def source_id(self) -> str:
        """Expose the queue foreign key from the joined source."""
        return self.source.source_id


@dataclass(frozen=True, kw_only=True)
class EphemeralResponse:
    """Validated bytes borrowed for this scope, without persisted raw provenance."""

    body: BinaryIO


@dataclass(frozen=True, kw_only=True)
class Fetched:
    """Saved response with a seekable body borrowed for the current fetch scope."""

    fetch_id: UUID
    final_url: str
    status_code: int
    headers: dict[str, str]
    body: BinaryIO
    sha256: str
    s3_key: str


@dataclass(frozen=True, kw_only=True)
class FetchRecord:
    """One fetch_staging row. Manual ingests can omit HTTP and task metadata."""

    fetch_id: UUID
    origin: Origin
    task_id: int | None
    task_kind: str | None
    task_params: Params | None
    source_id: str | None
    issuer_id: str | None
    request_id: int | None
    url: str | None
    final_url: str | None
    method: str | None
    request_params: Params | None
    status_code: int | None
    response_headers: dict[str, str] | None
    content_type: str | None
    bytes: int
    sha256: str
    s3_key: str
    fetched_at: datetime
    connector: str | None
    connector_version: str | None
    operator: str | None
    note: str | None
    batch_id: UUID | None
