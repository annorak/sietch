"""Per-source checks of counts, windows, empty months and task states."""

from permits.core.models import Source
from permits.db.repositories import Repositories


def run_checks(source: Source, repositories: Repositories) -> None:
    """Persist tier 1 results and the evidence for each pass or failure."""
    raise NotImplementedError
