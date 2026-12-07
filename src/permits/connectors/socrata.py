"""Counted SoQL windows and full snapshots for Socrata datasets."""

import json
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import BinaryIO
from urllib.parse import urlsplit

from permits.connectors.probes import probe_socrata
from permits.connectors.window import (
    RangeSplit,
    ReconciliationCount,
    Window,
    run_reconciliation,
    run_undated,
    run_window,
    split_ranges,
    split_window,
)
from permits.core.config import load_settings
from permits.core.coverage import plan_counted_source
from permits.core.models import (
    Outcome,
    Params,
    ProbeResult,
    Result,
    Source,
    Task,
    TaskSpec,
)
from permits.fetch.errors import ShapeError
from permits.fetch.fetcher import Fetcher

platform = "socrata"
version = "4"


def _rows(body: BinaryIO) -> list[Params]:
    try:
        value = json.load(body)
    except (ValueError, UnicodeError) as error:
        raise ShapeError("Socrata response is not valid JSON") from error
    if not isinstance(value, list) or any(not isinstance(row, dict) for row in value):
        raise ShapeError("Socrata response must be an array of objects")
    return value


@dataclass
class _Portal:
    endpoint: str
    date_field: str | None
    page_size: int
    max_results: int
    total: int = field(default=0, init=False)

    def params(self, window: Window) -> Params:
        stop = window.end + timedelta(days=1)
        return {
            "$where": (
                f"{self.date_field} >= '{window.start.isoformat()}T00:00:00' AND "
                f"{self.date_field} < '{stop.isoformat()}T00:00:00'"
            )
        }

    def count(self, fetch: Fetcher, window: Window) -> int:
        return self.count_query(fetch, self.params(window))

    def count_query(self, fetch: Fetcher, params: Params) -> int:
        def validate(body: BinaryIO) -> None:
            rows = _rows(body)
            total = rows[0].get("total") if len(rows) == 1 else None
            if (
                not isinstance(total, (str, int))
                or isinstance(total, bool)
                or not str(total).isascii()
                or not str(total).isdecimal()
            ):
                raise ShapeError("Socrata count requires one nonnegative total")
            self.total = int(total)

        page = fetch.get(
            self.endpoint,
            params={**params, "$select": "count(*) AS total"},
            validate=validate,
            expected_content_type="application/json",
        )
        page.body.close()
        return self.total

    def export(self, fetch: Fetcher, window: Window) -> dict[str, int]:
        _, months = self.pages(fetch, self.params(window), window=window)
        return months

    def pages(
        self,
        fetch: Fetcher,
        params: Params,
        *,
        window: Window | None = None,
        undated: bool = False,
        id_filter: str = "",
    ) -> tuple[int, dict[str, int]]:
        seen: set[str] = set()
        months: Counter[str] = Counter()
        offset = 0
        while True:
            page_count = 0

            def validate(body: BinaryIO) -> None:
                nonlocal page_count
                rows = _rows(body)
                if len(rows) > self.page_size:
                    raise ShapeError("Socrata page exceeds the requested limit")
                page_ids: set[str] = set()
                for row in rows:
                    row_id = row.get(":id")
                    if not isinstance(row_id, str) or not row_id:
                        raise ShapeError("Socrata record is missing :id")
                    if row_id in seen or row_id in page_ids:
                        raise ShapeError("Socrata pages contain a duplicate :id")
                    page_ids.add(row_id)
                    if id_filter and row.get("__permits_in_range") is not True:
                        raise ShapeError("Socrata record lies outside the row-ID range")
                    issued = row.get(self.date_field) if self.date_field else None
                    if undated and issued is not None:
                        raise ShapeError("Socrata undated slice contains a date")
                    if window is None:
                        continue
                    if not isinstance(issued, str):
                        raise ShapeError("Socrata record requires an ISO issue date")
                    try:
                        issued_date = datetime.fromisoformat(issued).date()
                    except ValueError as error:
                        raise ShapeError(
                            "Socrata record requires an ISO issue date"
                        ) from error
                    if not window.start <= issued_date <= window.end:
                        raise ShapeError(
                            "Socrata record is outside the requested window"
                        )
                    months[issued_date.isoformat()[:7]] += 1
                seen.update(page_ids)
                page_count = len(rows)

            page = fetch.get(
                self.endpoint,
                params={
                    **params,
                    "$select": f"*, :id, ({id_filter}) AS __permits_in_range"
                    if id_filter
                    else "*, :id",
                    "$order": ":id ASC",
                    "$offset": offset,
                    "$limit": self.page_size,
                },
                validate=validate,
                expected_content_type="application/json",
            )
            page.body.close()
            offset += page_count
            if page_count < self.page_size or offset > self.total:
                return offset, dict(months)

    def export_rows(
        self,
        fetch: Fetcher,
        params: Params,
        total: int,
        *,
        undated: bool = False,
        id_filter: str = "",
    ) -> Result:
        rows, _ = self.pages(fetch, params, undated=undated, id_filter=id_filter)
        if rows != total:
            return Result(
                Outcome.RETRY,
                saved_count=rows,
                expected_count=total,
                note=f"Exported {rows} rows, portal reported {total}",
            )
        return Result(Outcome.DONE, saved_count=rows, expected_count=total)

    def export_slice(self, task: Task, fetch: Fetcher) -> Result:
        undated = task.kind == "undated"
        comparisons = []
        for key, op in (("id_from", ">="), ("id_before", "<")):
            if key in task.params:
                value = task.params[key]
                if not isinstance(value, str) or not value:
                    raise ShapeError(
                        "Socrata row-ID range requires a nonempty identifier"
                    )
                literal = value.replace("'", "''")
                comparisons.append(f":id {op} '{literal}'")
        id_filter = " AND ".join(comparisons)
        predicates = ([f"{self.date_field} IS NULL"] if undated else []) + comparisons
        params: Params = {"$where": " AND ".join(predicates)} if predicates else {}

        def ranges(total: int) -> RangeSplit:
            pivot: str | None = None

            def validate(body: BinaryIO) -> None:
                nonlocal pivot
                rows = _rows(body)
                if not rows:
                    return
                value = rows[0].get(":id")
                if len(rows) != 1 or not isinstance(value, str) or not value:
                    raise ShapeError("Socrata midpoint requires one row identifier")
                pivot = value

            page = fetch.get(
                self.endpoint,
                params={
                    **params,
                    "$select": ":id",
                    "$order": ":id ASC",
                    "$offset": total // 2,
                    "$limit": 1,
                },
                validate=validate,
                expected_content_type="application/json",
            )
            page.body.close()
            if pivot is None or pivot in (
                task.params.get("id_from"),
                task.params.get("id_before"),
            ):
                return Result(
                    Outcome.RETRY,
                    expected_count=total,
                    note="Socrata count and row-ID midpoint disagree",
                )
            return {"id_before": pivot}, {"id_from": pivot}

        if not undated:
            total = self.count_query(fetch, params)
            if total > self.max_results:
                return split_ranges(task, total, ranges(total))
            return self.export_rows(fetch, params, total, id_filter=id_filter)
        return run_undated(
            task,
            self.max_results,
            count=lambda: self.count_query(fetch, params),
            ranges=ranges,
            export=lambda total: self.export_rows(
                fetch, params, total, undated=True, id_filter=id_filter
            ),
        )


def _portal(config: Params) -> _Portal:
    base, dataset, date_field = (
        config.get("base_url"),
        config.get("dataset_id"),
        config.get("date_field"),
    )
    if not isinstance(base, str):
        raise ShapeError("Socrata source requires base_url")
    parsed = urlsplit(base)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
    ):
        raise ShapeError("Socrata base_url must be an HTTP or HTTPS origin")
    if not isinstance(dataset, str) or not re.fullmatch(
        r"[a-z0-9]{4}-[a-z0-9]{4}", dataset
    ):
        raise ShapeError("Socrata source requires a valid dataset_id")
    if date_field is not None and (
        not isinstance(date_field, str)
        or not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", date_field)
    ):
        raise ShapeError("Socrata source requires a valid date_field identifier")
    page_size, cap = config.get("page_size", 1000), config.get("max_results", 100000)
    if type(page_size) is not int or not 1 <= page_size <= 50000:
        raise ShapeError("Socrata page_size must be between 1 and 50000")
    if type(cap) is not int or cap < 1:
        raise ShapeError("Socrata max_results must be positive")
    return _Portal(
        f"{base.rstrip('/')}/resource/{dataset}.json", date_field, page_size, cap
    )


def probe(url: str, fetch: Fetcher) -> ProbeResult:
    """Identify the source and public access conditions for Socrata datasets."""
    return probe_socrata(url, fetch)


def plan(source: Source) -> list[TaskSpec]:
    """Describe initial download tasks for Socrata datasets."""
    _portal(source.config)
    return plan_counted_source(
        source, source.host, cutoff=load_settings().backfill_as_of
    )


def run(task: Task, fetch: Fetcher) -> Result:
    """Save and validate one slice for Socrata datasets."""
    portal = _portal(task.source.config)
    if task.kind == "snapshot":
        if task.params.get("as_of") != load_settings().backfill_as_of.isoformat():
            raise ShapeError("Socrata snapshot task differs from BACKFILL_AS_OF")
        return portal.export_slice(task, fetch)
    if portal.date_field is None:
        raise ShapeError("Socrata date slices require date_field")
    if task.kind == "reconcile":

        def count_slice(kind: ReconciliationCount, boundary: date | None) -> int:
            if kind == "unfiltered_total":
                return portal.count_query(fetch, {})
            op = "<" if kind == "before_date_from" else ">="
            return portal.count_query(
                fetch, {"$where": f"{portal.date_field} {op} '{boundary}T00:00:00'"}
            )

        return run_reconciliation(task, count_slice)
    if task.kind == "undated":
        return portal.export_slice(task, fetch)
    if task.kind not in {"window", "export"}:
        raise ShapeError(f"Unsupported Socrata task kind: {task.kind}")
    try:
        window = Window.from_params(task.params)
    except (ValueError, TypeError) as error:
        return Result(Outcome.BROKEN, note=f"Invalid Socrata date window: {error}")
    if window.end > load_settings().backfill_as_of:
        return Result(Outcome.BROKEN, note="Socrata task window exceeds BACKFILL_AS_OF")
    if task.kind == "export":
        if task.expected_count is None:
            raise ShapeError("Socrata export requires the parent count")
        portal.total = count = task.expected_count
    else:
        count = portal.count(fetch, window)
    if task.scope == "source" and portal.page_size <= count <= portal.max_results:
        reason = f"{count} rows require a paginated export"
        if count > portal.page_size and window.start != window.end:
            return split_window(task, window, count, reason)
        return Result(
            Outcome.SPLIT,
            next_tasks=[
                TaskSpec(
                    "export",
                    task.params,
                    scope="item",
                    lane=task.lane,
                    host=task.host,
                    priority=task.priority,
                    expected_count=count,
                )
            ],
            expected_count=count,
            note=reason,
        )
    return run_window(task, fetch, portal, count=count)
