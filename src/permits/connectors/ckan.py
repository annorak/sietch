"""Platform connector for CKAN datasets."""

from permits.core.models import ProbeResult, Result, Source, Task, TaskSpec
from permits.fetch.fetcher import Fetcher

platform = "ckan"
version = "0"


def probe(url: str, fetch: Fetcher) -> ProbeResult:
    """Identify the source and public access conditions for CKAN datasets."""
    raise NotImplementedError


def plan(source: Source) -> list[TaskSpec]:
    """Describe initial download tasks for CKAN datasets."""
    raise NotImplementedError


def run(task: Task, fetch: Fetcher) -> Result:
    """Save and validate one slice for CKAN datasets."""
    raise NotImplementedError
