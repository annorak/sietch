"""Platform connector for pages linking to permit PDFs."""

from permits.core.models import ProbeResult, Result, Source, Task, TaskSpec
from permits.fetch.fetcher import Fetcher

platform = "pdf_listing"
version = "0"


def probe(url: str, fetch: Fetcher) -> ProbeResult:
    """Identify the source and public access conditions for pages linking to permit PDFs."""
    raise NotImplementedError


def plan(source: Source) -> list[TaskSpec]:
    """Describe initial download tasks for pages linking to permit PDFs."""
    raise NotImplementedError


def run(task: Task, fetch: Fetcher) -> Result:
    """Save and validate one slice for pages linking to permit PDFs."""
    raise NotImplementedError
