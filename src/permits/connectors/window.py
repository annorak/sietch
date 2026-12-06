"""Shared count, split and export contract for date-limited portals."""

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Literal, Protocol

from permits.core.config import load_settings
from permits.core.coverage import date_slice_bounds
from permits.core.models import Outcome, Params, Result, Task, TaskSpec
from permits.fetch.fetcher import Fetcher

type ReconciliationCount = Literal[
    "unfiltered_total", "before_date_from", "after_cutoff"
]
type RangeSplit = tuple[Params, Params] | Result


def split_id_range(lower: int, upper: int, total: int) -> RangeSplit:
    if lower >= upper:
        return Result(
            Outcome.BROKEN,
            expected_count=total,
            note="Cannot subdivide this object-ID range",
        )
    middle = (lower + upper) // 2
    return {"oid_min": lower, "oid_max": middle}, {
        "oid_min": middle + 1,
        "oid_max": upper,
    }


def split_ranges(task: Task, total: int, ranges: RangeSplit) -> Result:
    if isinstance(ranges, Result):
        return ranges
    return Result(
        Outcome.SPLIT,
        expected_count=total,
        next_tasks=[
            TaskSpec(
                task.kind,
                {**task.params, **bounds},
                scope="item",
                lane=task.lane,
                priority=task.priority,
                host=task.host,
            )
            for bounds in ranges
        ],
        note=f"Subdivide {total} records by ID",
    )


def _matches_source(task: Task, cutoff: date) -> bool:
    bounds = date_slice_bounds(task.source, cutoff)
    return bounds is not None and all(
        task.params.get(k) == v for k, v in bounds.items()
    )


def run_undated(
    task: Task,
    cap: int,
    *,
    count: Callable[[], int],
    ranges: Callable[[int], RangeSplit],
    export: Callable[[int], Result],
) -> Result:
    """Count the null-date slice, subdivide it by ID above the cap, or export it."""
    if not _matches_source(task, load_settings().backfill_as_of):
        return Result(
            Outcome.BROKEN, note="Undated task differs from the current source plan"
        )
    total = count()
    if total > cap:
        return split_ranges(task, total, ranges(total))
    return export(total)


def run_reconciliation(
    task: Task, count: Callable[[ReconciliationCount, date | None], int]
) -> Result:
    """Fetch independent control counts; commit them together on successful completion."""
    cutoff = load_settings().backfill_as_of
    if not _matches_source(task, cutoff):
        return Result(
            Outcome.BROKEN,
            note="Reconciliation task differs from the current source plan",
        )
    return Result(
        Outcome.DONE,
        reconciliation={
            "unfiltered_total": count("unfiltered_total", None),
            "before_date_from": count("before_date_from", task.source.date_from),
            "after_cutoff": count("after_cutoff", cutoff + timedelta(days=1))
            if cutoff < date.max
            else 0,
        },
    )


@dataclass(frozen=True)
class Window:
    """Inclusive date range represented by a window task."""

    start: date
    end: date

    def months(self) -> Iterator["Window"]:
        """Yield consecutive calendar months clipped to both inclusive bounds."""
        start = self.start
        while start <= self.end:
            stop = self.end
            if (start.year, start.month) != (stop.year, stop.month):
                following = (start.replace(day=28) + timedelta(days=4)).replace(day=1)
                stop = following - timedelta(days=1)
            yield Window(start, stop)
            if stop == self.end:
                break
            start = stop + timedelta(days=1)

    @classmethod
    def from_params(cls, params: Params) -> "Window":
        start, end = params.get("from"), params.get("to")
        if not isinstance(start, str) or not isinstance(end, str):
            raise TypeError("window requires 'from' and 'to' date strings")
        window = cls(date.fromisoformat(start), date.fromisoformat(end))
        if window.start > window.end:
            raise ValueError("window starts after it ends")
        return window


@dataclass(frozen=True)
class TruncatedCount:
    """The portal displayed a limit instead of an exact match count."""

    lower_bound: int


class WindowPortal(Protocol):
    """Vendor-specific operations used by the common window helper."""

    max_results: int

    def count(self, fetch: Fetcher, window: Window) -> int | TruncatedCount:
        """Report an exact count or a lower bound when the portal truncates."""
        raise NotImplementedError

    def export(self, fetch: Fetcher, window: Window) -> dict[str, int]:
        """Save matching records and count them by ISO year-month of issue."""
        raise NotImplementedError


def split_window(
    task: Task, window: Window, expected: int | None, reason: str
) -> Result:
    if window.start == window.end:
        return Result(
            Outcome.BROKEN,
            expected_count=expected,
            note=f"Single day {window.start}: {reason}",
        )
    midpoint = window.start + timedelta(days=(window.end - window.start).days // 2)
    return Result(
        Outcome.SPLIT,
        next_tasks=[
            TaskSpec(
                kind=task.kind,
                params={
                    **task.params,
                    "from": start.isoformat(),
                    "to": end.isoformat(),
                },
                lane=task.lane,
                scope="item",
                host=task.host,
                priority=task.priority,
            )
            for start, end in (
                (window.start, midpoint),
                (midpoint + timedelta(days=1), window.end),
            )
        ],
        expected_count=expected,
        note=reason,
    )


def run_window(
    task: Task,
    fetch: Fetcher,
    connector: WindowPortal,
    *,
    count: int | TruncatedCount | None = None,
) -> Result:
    """Split exactly, flag an unsplittable day, or compare exported and counted rows."""
    try:
        window = Window.from_params(task.params)
    except (TypeError, ValueError) as error:
        return Result(Outcome.BROKEN, note=f"Invalid date window: {error}")

    if count is None:
        count = connector.count(fetch, window)
    if isinstance(count, TruncatedCount):
        total = count.lower_bound
        expected: int | None = None
    else:
        total = expected = count
    if total < 0:
        return Result(Outcome.BROKEN, note=f"Portal reported a negative count: {total}")
    if expected is None or total > connector.max_results:
        reason = (
            f"Portal truncated its count at {total}+"
            if expected is None
            else f"{total} results exceed the cap of {connector.max_results}"
        )
        return split_window(task, window, expected, reason)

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
