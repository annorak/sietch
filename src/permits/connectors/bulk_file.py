"""Platform connector for static bulk downloads."""

from permits.connectors.probes import probe_bulk
from permits.core.models import ProbeResult, Result, Source, Task, TaskSpec
from permits.fetch.fetcher import Fetcher

platform = "bulk_file"
version = "0"


def probe(url: str, fetch: Fetcher) -> ProbeResult:
    """Identify the source and public access conditions for static bulk downloads."""
    return probe_bulk(url, fetch)


def plan(source: Source) -> list[TaskSpec]:
    """Describe initial download tasks for static bulk downloads."""
    raise NotImplementedError


def run(task: Task, fetch: Fetcher) -> Result:
    """Save and validate one slice for static bulk downloads."""
    raise NotImplementedError
