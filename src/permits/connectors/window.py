"""Shared count, split and export contract for date-limited portals."""

from dataclasses import dataclass
from datetime import date, timedelta
from typing import Protocol

from permits.core.models import Outcome, Params, Result, Task, TaskSpec
from permits.fetch.fetcher import Fetcher


@dataclass(frozen=True)
class Window:
    """Inclusive date range represented by a window task."""

    start: date
    end: date

    @classmethod
    def from_params(cls, params: Params) -> "Window":
        start, end = params.get("from"), params.get("to")
        if not isinstance(start, str) or not isinstance(end, str):
            raise TypeError("window requires 'from' and 'to' date strings")
        window = cls(date.fromisoformat(start), date.fromisoformat(end))
        if window.start > window.end:
            raise ValueError("window starts after it ends")
        return window


class WindowPortal(Protocol):
    """Vendor-specific operations used by the common window helper."""

    max_results: int

    def count(self, fetch: Fetcher, window: Window) -> int:
        """Count source records in the inclusive window."""
        raise NotImplementedError

    def export(self, fetch: Fetcher, window: Window) -> dict[str, int]:
        """Save matching records and count them by ISO year-month of issue."""
        raise NotImplementedError


def run_window(task: Task, fetch: Fetcher, connector: WindowPortal) -> Result:
    """Split exactly, flag an unsplittable day, or compare exported and counted rows."""
    try:
        window = Window.from_params(task.params)
    except (TypeError, ValueError) as error:
        return Result(Outcome.BROKEN, note=f"Invalid date window: {error}")

    total = connector.count(fetch, window)
    if total < 0:
        return Result(Outcome.BROKEN, note=f"Portal reported a negative count: {total}")
    if total > connector.max_results:
        if window.start == window.end:
            return Result(
                Outcome.BROKEN,
                expected_count=total,
                note=f"Single day {window.start} exceeds the cap of {connector.max_results}",
            )
        midpoint = window.start + timedelta(days=(window.end - window.start).days // 2)
        children = [
            TaskSpec(
                kind=task.kind,
                params={
                    **task.params,
                    "from": start.isoformat(),
                    "to": end.isoformat(),
                },
                lane=task.lane,
                host=task.host,
                priority=task.priority,
            )
            for start, end in (
                (window.start, midpoint),
                (midpoint + timedelta(days=1), window.end),
            )
        ]
        return Result(
            Outcome.SPLIT,
            next_tasks=children,
            expected_count=total,
            note=f"{total} results exceed the cap of {connector.max_results}",
        )

    months = connector.export(fetch, window)
    rows = sum(months.values())
    if rows != total:
        return Result(
            Outcome.RETRY,
            saved_count=rows,
            expected_count=total,
            note=f"Exported {rows} rows, portal reported {total}",
        )
    return Result(
        Outcome.DONE, saved_count=rows, expected_count=total, month_counts=months
    )
