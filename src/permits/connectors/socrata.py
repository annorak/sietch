"""Counted, date-bounded SoQL downloads for Socrata datasets."""

import json
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import BinaryIO
from urllib.parse import urlsplit

from permits.connectors.probes import probe_socrata
from permits.connectors.window import Window, run_window, split_window
from permits.core.config import load_settings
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
version = "2"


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
    date_field: str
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
            params={**self.params(window), "$select": "count(*) AS total"},
            validate=validate,
            expected_content_type="application/json",
        )
        page.body.close()
        return self.total

    def export(self, fetch: Fetcher, window: Window) -> dict[str, int]:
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
                    row_id, issued = row.get(":id"), row.get(self.date_field)
                    if not isinstance(row_id, str) or not row_id:
                        raise ShapeError("Socrata record is missing :id")
                    if row_id in seen or row_id in page_ids:
                        raise ShapeError("Socrata pages contain a duplicate :id")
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
                    page_ids.add(row_id)
                    months[issued_date.isoformat()[:7]] += 1
                seen.update(page_ids)
                page_count = len(rows)

            page = fetch.get(
                self.endpoint,
                params={
                    **self.params(window),
                    "$select": "*, :id",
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
                return dict(months)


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
    if not isinstance(date_field, str) or not re.fullmatch(
        r"[a-z_][a-z0-9_]*", date_field
    ):
        raise ShapeError("Socrata source requires an explicit date_field identifier")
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
    if source.date_from is None:
        raise ValueError("Socrata source requires date_from")
    cutoff = load_settings().backfill_as_of
    end = min(source.date_to, cutoff) if source.date_to is not None else cutoff
    if source.date_from > end:
        return []
    return [
        TaskSpec(
            kind="window",
            params={"from": source.date_from.isoformat(), "to": end.isoformat()},
            host=source.host,
        )
    ]


def run(task: Task, fetch: Fetcher) -> Result:
    """Save and validate one slice for Socrata datasets."""
    if task.kind not in {"window", "export"}:
        raise ShapeError(f"Unsupported Socrata task kind: {task.kind}")
    try:
        window = Window.from_params(task.params)
    except (ValueError, TypeError) as error:
        return Result(Outcome.BROKEN, note=f"Invalid Socrata date window: {error}")
    if window.end > load_settings().backfill_as_of:
        return Result(Outcome.BROKEN, note="Socrata task window exceeds BACKFILL_AS_OF")
    portal = _portal(task.source.config)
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
