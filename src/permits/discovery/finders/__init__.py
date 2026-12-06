"""Shared extraction and issuer matching for discovery-lane tasks."""

from abc import ABC, abstractmethod
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import final

from permits.core.discovery import FinderBudgetExceeded
from permits.core.models import (
    Candidate,
    Outcome,
    Params,
    ProbeResult,
    Result,
    Source,
    Task,
    TaskSpec,
)
from permits.core.source_registry import RegistryEntry
from permits.discovery.finders.matching import (
    IssuerIdentity,
    IssuerIndex,
    evidenced_types,
    public_url,
)
from permits.fetch.errors import (
    BlockedError,
    GoneError,
    PlainForbiddenError,
    ShapeError,
    TemporaryError,
)
from permits.fetch.fetcher import Fetcher


@dataclass
class Record:
    url: str
    title: str
    text: str
    platform: str | None
    domains: list[str] = field(default_factory=list)
    config: Params = field(default_factory=dict)
    evidence: Params = field(default_factory=dict)
    evidence_urls: list[str] = field(default_factory=list)
    confidence: float | None = None


@dataclass
class FinderBatch:
    """Extracted metadata or reviewed registry entries and page continuation."""

    records: Sequence[Record | RegistryEntry | Candidate]
    next_tasks: list[TaskSpec] = field(default_factory=list)
    outcome: Outcome = Outcome.DONE
    note: str = ""
    report: Params | None = None


class Finder(ABC):
    """Template Method: extract, match inferred records, and classify fetch failures."""

    platform: str
    version: str
    host: str
    limitations: tuple[str, ...] = ()

    def __init__(
        self,
        issuers: Sequence[IssuerIdentity] | IssuerIndex = (),
        permit_types: Sequence[str] = (),
    ) -> None:
        self.index = (
            issuers if isinstance(issuers, IssuerIndex) else IssuerIndex(issuers)
        )
        self.permit_types = tuple(permit_types)

    @abstractmethod
    def probe(self, url: str, fetch: Fetcher) -> ProbeResult:
        """Probe the public endpoint used by this finder."""
        raise NotImplementedError

    @abstractmethod
    def plan(self, source: Source) -> list[TaskSpec]:
        """Plan discovery-lane tasks with an explicit host for each target."""
        raise NotImplementedError

    @abstractmethod
    def extract(self, task: Task, fetch: Fetcher) -> FinderBatch:
        """Read one task through Fetcher, leaving persistence to the queue."""
        raise NotImplementedError

    def issuer_host(self, issuer_id: str) -> str:
        return self.host

    @final
    def run(self, task: Task, fetch: Fetcher) -> Result:
        try:
            batch = self.extract(task, fetch)
            candidates = []
            for record in batch.records:
                if isinstance(record, RegistryEntry):
                    candidates.append(record.candidate())
                    continue
                if isinstance(record, Candidate):
                    if public_url(record.url):
                        candidates.append(record)
                    continue
                if not public_url(record.url):
                    continue
                candidate = self._candidate(record)
                if task.kind == "issuer_search" and candidate.issuer_id not in {
                    None,
                    task.params["issuer_id"],
                }:
                    continue
                candidates.append(candidate)
            report = batch.report
            if report is not None and candidates:
                report = {
                    **report,
                    "observations": [
                        {
                            "url": candidate.url,
                            "issuer_id": candidate.issuer_id,
                            "platform": candidate.platform_guess,
                            "cells": [list(cell) for cell in candidate.cells],
                            "evidence_urls": list(candidate.evidence_urls),
                        }
                        for candidate in candidates
                    ],
                }
            return Result(
                batch.outcome,
                candidates=candidates,
                next_tasks=batch.next_tasks,
                note=batch.note,
                finder_report=report,
            )
        except FinderBudgetExceeded as error:
            result = Result(Outcome.CAPPED, note=str(error))
        except BlockedError as error:
            result = Result(Outcome.BLOCKED, note=str(error))
        except TemporaryError as error:
            result = Result(
                Outcome.RETRY,
                note=str(error),
                retry_after_s=error.retry_after_s,
                plain_403=isinstance(error, PlainForbiddenError),
            )
        except GoneError as error:
            result = Result(Outcome.GONE, note=str(error))
        except ShapeError as error:
            result = Result(Outcome.BROKEN, note=str(error))
        if self.limitations:
            result.finder_report = {"limitations": list(self.limitations)}
        return result

    def _candidate(self, record: Record) -> Candidate:
        issuer, matched_by = self.index.match(
            record.text, [record.url, *record.domains]
        )
        types = evidenced_types(record.text, self.permit_types)
        confidence = 0.9 if matched_by == "domain" else 0.7 if issuer else None
        if confidence is not None and record.confidence is not None:
            confidence = min(confidence, record.confidence)
        return Candidate(
            url=record.url,
            finder=self.platform,
            issuer_id=issuer.issuer_id if issuer else None,
            platform_guess=record.platform,
            confidence=confidence,
            config={
                **record.config,
                "discovery_evidence": {
                    **record.evidence,
                    "title": record.title,
                    "matched_by": matched_by,
                },
            },
            cells=[(issuer.issuer_id, code) for code in types] if issuer else [],
            evidence_urls=list(record.evidence_urls),
        )
