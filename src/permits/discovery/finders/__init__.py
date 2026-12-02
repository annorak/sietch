"""Discovery connector for the configured finder and its issuer or catalog task."""

from typing import Protocol

from permits.core.models import ProbeResult, Result, Source, Task, TaskSpec
from permits.fetch.fetcher import Fetcher


class Finder(Protocol):
    """One registered connector per finder, with its own synthetic source row."""

    platform: str
    version: str
    host: str

    def probe(self, url: str, fetch: Fetcher) -> ProbeResult:
        """Probe the public endpoint used by this finder."""
        raise NotImplementedError

    def plan(self, source: Source) -> list[TaskSpec]:
        """Plan discovery-lane tasks with an explicit host for each target."""
        raise NotImplementedError

    def run(self, task: Task, fetch: Fetcher) -> Result:
        """Return unverified candidate URLs and provenance for the queue to persist."""
        raise NotImplementedError
