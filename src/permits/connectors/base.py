"""Structural interface shared by platform and discovery connectors."""

from typing import Protocol

from permits.core.models import ProbeResult, Result, Source, Task, TaskSpec
from permits.fetch.fetcher import Fetcher


class Connector(Protocol):
    """Section 9.2 contract; optional task_budgets maps task kinds to claim seconds."""

    platform: str
    version: str

    def probe(self, url: str, fetch: Fetcher) -> ProbeResult:
        """Identify the platform, access conditions and available coverage."""
        raise NotImplementedError

    def plan(self, source: Source) -> list[TaskSpec]:
        """Describe the source's initial work using its configured date range."""
        raise NotImplementedError

    def run(self, task: Task, fetch: Fetcher) -> Result:
        """Process one slice using the task-scoped Fetcher for all outside access."""
        raise NotImplementedError
