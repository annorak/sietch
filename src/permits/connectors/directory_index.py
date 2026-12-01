"""Platform connector for public directory listings."""

from permits.core.models import ProbeResult, Result, Source, Task, TaskSpec
from permits.fetch.fetcher import Fetcher

platform = "directory_index"
version = "0"


def probe(url: str, fetch: Fetcher) -> ProbeResult:
    """Identify the source and public access conditions for public directory listings."""
    raise NotImplementedError


def plan(source: Source) -> list[TaskSpec]:
    """Describe initial download tasks for public directory listings."""
    raise NotImplementedError


def run(task: Task, fetch: Fetcher) -> Result:
    """Save and validate one slice for public directory listings."""
    raise NotImplementedError
