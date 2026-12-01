"""Platform connector for HTML permit tables."""

from permits.core.models import ProbeResult, Result, Source, Task, TaskSpec
from permits.fetch.fetcher import Fetcher

platform = "html_table"
version = "0"


def probe(url: str, fetch: Fetcher) -> ProbeResult:
    """Identify the source and public access conditions for HTML permit tables."""
    raise NotImplementedError


def plan(source: Source) -> list[TaskSpec]:
    """Describe initial download tasks for HTML permit tables."""
    raise NotImplementedError


def run(task: Task, fetch: Fetcher) -> Result:
    """Save and validate one slice for HTML permit tables."""
    raise NotImplementedError
