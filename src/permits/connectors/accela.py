"""Platform connector for Accela Citizen Access portals."""

from permits.connectors.probes import probe_html
from permits.core.models import ProbeResult, Result, Source, Task, TaskSpec
from permits.fetch.fetcher import Fetcher

platform = "accela"
version = "0"


def probe(url: str, fetch: Fetcher) -> ProbeResult:
    """Identify the source and public access conditions for Accela Citizen Access portals."""
    return probe_html(platform, url, fetch)


def plan(source: Source) -> list[TaskSpec]:
    """Describe initial download tasks for Accela Citizen Access portals."""
    raise NotImplementedError


def run(task: Task, fetch: Fetcher) -> Result:
    """Save and validate one slice for Accela Citizen Access portals."""
    raise NotImplementedError
