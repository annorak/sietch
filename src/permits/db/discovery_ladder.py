"""Unimplemented persistence boundaries for discovery; no routes are registered.

Terminal task effects join the queue's owned-finish transaction. Claim-start
records and spend reservations commit before work or requests begin. Review
decisions and audit findings use their own atomic author/evidence transactions.
"""

from datetime import date, datetime
from typing import Protocol
from uuid import UUID

from permits.core.discovery import (
    AuditFinding,
    BudgetReservation,
    BudgetSettlement,
    CachedResponse,
    CellAttempt,
    CellKey,
    DiscoveryAudit,
    DiscoveryBudget,
    DiscoveryEpisode,
    RequestIdentity,
    ReviewDecision,
    ReviewItem,
)


class DiscoveryLedger(Protocol):
    """Atomic admission, attempts and advancement, separate from coverage dates."""

    def admit_f1(self, episode: DiscoveryEpisode) -> None:
        """Idempotently persist cell membership and enqueue only the F1 stage."""
        ...

    def admit_pending_rediscovery(self, episode_id: UUID) -> None:
        """Admit the stable pending episode at F1 before acknowledging its row."""
        ...

    def record_attempt(self, attempt: CellAttempt) -> None:
        """Record one per-cell attempt with its task and retained observations.

        Persist running before execution so abandoned claims remain visible.
        The same attempt_id cannot count its terminal result more than once.
        Missing providers, missing credentials and exhausted budgets are incomplete
        attempts with reasons, never completed searches with zero candidates.
        """
        ...

    def advance(self, episode_id: UUID, cells: tuple[CellKey, ...]) -> None:
        """Wait for continuations and verification; incompleteness is not absence.

        Lock cells in stable order and preserve coverage and existing final states.
        Exhausted automated stages hand off to the exhausted-cell review kind.
        """
        ...


class DiscoverySpend(Protocol):
    """Durable request and Decimal-dollar limits shared by all workers in a run."""

    def set_budget(self, budget: DiscoveryBudget) -> None: ...

    def reserve(self, reservation: BudgetReservation) -> bool:
        """Atomically reserve both limits before dispatch; replay cannot recharge.

        False means no request may be sent and the stage remains incomplete.
        """
        ...

    def settle(self, settlement: BudgetSettlement) -> None:
        """Settle once; an unknown charge retains the maximum dollar reservation."""
        ...


class DiscoveryCache(Protocol):
    """Cache archived responses without bypassing Fetcher or forging provenance."""

    def lookup(
        self, request: RequestIdentity, *, now: datetime, max_age_days: int
    ) -> CachedResponse | None:
        """Return an exact match strictly younger than max_age_days at now."""
        ...

    def retain(self, response: CachedResponse) -> None:
        """Reference immutable bytes and their original fetch, never overwrite raw."""
        ...


class DiscoveryReviews(Protocol):
    """One projection for the four ReviewSubject kinds, retaining native owners."""

    def list_pending(self, *, limit: int, after: UUID | None) -> tuple[ReviewItem, ...]:
        """Return at most limit items in stable review_id order after the cursor."""
        ...

    def record_decision(self, decision: ReviewDecision) -> None:
        """Apply a decision once, rejecting stale revisions and invalid actions.

        This boundary owns F6 finalization. A submitted source queues ordinary
        verification. Explicit absence with no public alternative atomically sets
        no_online_source and creates one draft request. Deferral retains review.
        """
        ...


class DiscoveryAudits(Protocol):
    def draw_precision(
        self, audit_id: UUID, *, backfill_as_of: date, seed: int
    ) -> DiscoveryAudit:
        """Freeze up to 100 verified sources at draw time; reuse on export/retry."""
        ...

    def draw_recall(
        self, audit_id: UUID, *, backfill_as_of: date, seed: int
    ) -> DiscoveryAudit:
        """Freeze up to 50 absent-source cells for 15-minute human rechecks."""
        ...

    def record_finding(self, finding: AuditFinding) -> None:
        """Record evidence and reopen via review without changing coverage dates."""
        ...
