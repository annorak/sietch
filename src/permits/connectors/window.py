"""Shared count, split and export contract for date-limited portals."""

from dataclasses import dataclass
from datetime import date
from typing import Protocol

from permits.core.models import Result, Task
from permits.fetch.fetcher import Fetcher


@dataclass(frozen=True)
class Window:
    """Inclusive date range represented by a window task."""

    start: date
    end: date


class WindowPortal(Protocol):
    """Vendor-specific operations used by the common window helper."""

    max_results: int

    def count(self, fetch: Fetcher, window: Window) -> int:
        """Count source records in the inclusive window."""
        raise NotImplementedError

    def export(self, fetch: Fetcher, window: Window) -> int:
        """Save matching records and return the number actually saved."""
        raise NotImplementedError


def run_window(task: Task, fetch: Fetcher, connector: WindowPortal) -> Result:
    """Split exactly, flag an unsplittable day, or compare exported and counted rows."""
    raise NotImplementedError
