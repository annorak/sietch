"""F1 publishes the sources and service areas recorded in reviewed YAML."""

from permits.core.models import (
    BuiltinFinder,
    ProbeResult,
    Source,
    Task,
    TaskSpec,
)
from permits.core.source_registry import RegistryEntry
from permits.discovery.finders import Finder, FinderBatch
from permits.fetch.fetcher import Fetcher


class RegistryFinder(Finder):
    platform = BuiltinFinder.REGISTRY.value
    version = "2"
    host = "localhost"

    def __init__(self, entries: list[RegistryEntry]) -> None:
        super().__init__()
        self.entries = entries

    def probe(self, url: str, fetch: Fetcher) -> ProbeResult:
        raise ValueError("The local registry is a finder, not a permit portal")

    def plan(self, source: Source) -> list[TaskSpec]:
        return [
            TaskSpec(
                "registry_entry",
                entry.model_dump(mode="json"),
                scope="item",
                lane="discovery",
                host=self.host,
                priority=50,
            )
            for entry in self.entries
        ]

    def extract(self, task: Task, fetch: Fetcher) -> FinderBatch:
        if task.kind == "registry_entry":
            entry = RegistryEntry.model_validate(task.params)
            return FinderBatch([entry])
        if task.kind == "issuer_search":
            issuer_id = task.params["issuer_id"]
            return FinderBatch(
                [
                    entry
                    for entry in self.entries
                    if entry.issuer_id == issuer_id
                    or any(cell.issuer_id == issuer_id for cell in entry.cells)
                ]
            )
        raise ValueError(f"Unknown registry task kind: {task.kind}")
