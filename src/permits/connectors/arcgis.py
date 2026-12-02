"""Platform connector for ArcGIS feature layers."""

from permits.connectors.probes import probe_arcgis
from permits.core.models import ProbeResult, Result, Source, Task, TaskSpec
from permits.fetch.fetcher import Fetcher

platform = "arcgis"
version = "0"


def probe(url: str, fetch: Fetcher) -> ProbeResult:
    """Identify the source and public access conditions for ArcGIS feature layers."""
    return probe_arcgis(url, fetch)


def plan(source: Source) -> list[TaskSpec]:
    """Describe initial download tasks for ArcGIS feature layers."""
    raise NotImplementedError


def run(task: Task, fetch: Fetcher) -> Result:
    """Save and validate one slice for ArcGIS feature layers."""
    raise NotImplementedError
