"""Platform connector for Socrata datasets."""

from permits.connectors.probes import probe_socrata
from permits.core.models import ProbeResult, Result, Source, Task, TaskSpec
from permits.fetch.fetcher import Fetcher

platform = "socrata"
version = "0"


def probe(url: str, fetch: Fetcher) -> ProbeResult:
    """Identify the source and public access conditions for Socrata datasets."""
    return probe_socrata(url, fetch)


def plan(source: Source) -> list[TaskSpec]:
    """Describe initial download tasks for Socrata datasets."""
    raise NotImplementedError


def run(task: Task, fetch: Fetcher) -> Result:
    """Save and validate one slice for Socrata datasets."""
    raise NotImplementedError
