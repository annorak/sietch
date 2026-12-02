"""Platform connector for OpenGov permitting portals."""

from permits.connectors.probes import probe_html
from permits.core.models import ProbeResult, Result, Source, Task, TaskSpec
from permits.fetch.fetcher import Fetcher

platform = "opengov"
version = "0"


def probe(url: str, fetch: Fetcher) -> ProbeResult:
    """Identify the source and public access conditions for OpenGov permitting portals."""
    return probe_html(platform, url, fetch)


def plan(source: Source) -> list[TaskSpec]:
    """Describe initial download tasks for OpenGov permitting portals."""
    raise NotImplementedError


def run(task: Task, fetch: Fetcher) -> Result:
    """Save and validate one slice for OpenGov permitting portals."""
    raise NotImplementedError
