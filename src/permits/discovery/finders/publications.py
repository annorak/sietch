"""Index queries scoped to a reviewed publisher, public URL and service area."""

from abc import abstractmethod
from dataclasses import replace

from permits.core.models import Candidate, Params, Source, Task, TaskSpec
from permits.core.source_registry import RegistryEntry
from permits.discovery.finders import Finder, FinderBatch
from permits.discovery.finders.matching import public_url
from permits.discovery.fingerprints import match_platform
from permits.fetch.errors import ShapeError
from permits.fetch.fetcher import Fetcher


class PublicPermitIndex(Finder):
    platforms: frozenset[str]

    def __init__(self, entries: list[RegistryEntry], rules: Params) -> None:
        super().__init__()
        self.rules = rules
        self.entries = tuple(entry for entry in entries if self._eligible(entry))
        self._reviewed = {(entry.issuer_id, entry.url): entry for entry in self.entries}

    def _eligible(self, entry: RegistryEntry) -> bool:
        return (
            entry.platform in self.platforms
            and public_url(entry.url)
            and match_platform(entry.url, None, self.rules) == entry.platform
        )

    def _task(self, entry: RegistryEntry, context: Params) -> TaskSpec:
        return TaskSpec(
            "index_publication",
            {**context, "publication": entry.model_dump(mode="json")},
            host=self.host,
            lane="discovery",
            scope="item",
        )

    def plan(self, source: Source) -> list[TaskSpec]:
        return [self._task(entry, {}) for entry in self.entries] or [
            TaskSpec("index_skip", {}, host="localhost", lane="discovery", scope="item")
        ]

    def extract(self, task: Task, fetch: Fetcher) -> FinderBatch:
        if task.kind == "index_skip":
            return FinderBatch(
                [],
                report={
                    "eligible_publications": 0,
                    "reason": "no_reviewed_publication",
                    "limitations": list(self.limitations),
                },
            )
        if task.kind == "issuer_search":
            issuer_id = task.params["issuer_id"]
            tasks = [
                self._task(entry, task.params)
                for entry in self.entries
                if entry.issuer_id == issuer_id
                or any(cell.issuer_id == issuer_id for cell in entry.cells)
            ]
            return FinderBatch(
                [],
                tasks,
                report={
                    "eligible_publications": len(tasks),
                    "limitations": list(self.limitations),
                },
            )
        if task.kind != "index_publication":
            raise ValueError(f"Unknown index task kind: {task.kind}")
        entry = RegistryEntry.model_validate(task.params["publication"])
        if self._reviewed.get((entry.issuer_id, entry.url)) != entry:
            raise ShapeError("Index task no longer matches the reviewed publication")
        return self.lookup(entry, task, fetch)

    @abstractmethod
    def lookup(
        self, entry: RegistryEntry, task: Task, fetch: Fetcher
    ) -> FinderBatch: ...

    def observation(
        self,
        entry: RegistryEntry,
        evidence: Params,
        urls: list[str],
        *,
        url: str | None = None,
    ) -> Candidate:
        candidate = entry.candidate()
        return replace(
            candidate,
            url=url or entry.url,
            finder=self.platform,
            config={
                **entry.config,
                "discovery_evidence": {"publication": entry.url, **evidence},
            },
            evidence_urls=list(dict.fromkeys([*entry.evidence_urls, *urls])),
        )
