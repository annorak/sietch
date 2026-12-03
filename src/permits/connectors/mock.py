"""Demo date-window connector for the local Phase 2 test portal."""

import csv
import io
import json
from collections import Counter
from dataclasses import dataclass
from datetime import date
from typing import BinaryIO
from urllib.parse import urlsplit, urlunsplit

from permits.connectors.window import Window, run_window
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
from permits.fetch.errors import BlockedError, ShapeError
from permits.fetch.fetcher import Fetcher

_FIELDS = ["permit_id", "issued_date", "permit_type"]


def _read_search(body: BinaryIO) -> Params:
    try:
        data: Params = json.load(body)
    except (ValueError, UnicodeError) as error:
        raise ShapeError("Mock search is not valid JSON") from error
    if not isinstance(data, dict) or data.get("platform") != "mock":
        raise ShapeError("Missing mock portal fingerprint")
    total, max_results = data.get("total"), data.get("max_results")
    if type(total) is not int or total < 0:
        raise ShapeError("Mock search requires a valid total")
    if type(max_results) is not int or max_results < 1:
        raise ShapeError("Mock search requires a valid max_results")
    records = data.get("records")
    if not isinstance(records, list):
        raise ShapeError("Mock search requires a records list")
    if total > 0 and not records:
        raise ShapeError("Mock search has no records despite a positive total")
    if len(records) > min(total, max_results):
        raise ShapeError("Mock search records exceed the total or result cap")
    earliest = data.get("earliest_date")
    try:
        if earliest is not None:
            if not isinstance(earliest, str):
                raise ValueError("earliest_date is not a string")
            date.fromisoformat(earliest)
    except ValueError as error:
        raise ShapeError("Mock search has an invalid earliest_date") from error
    return data


def _search(fetch: Fetcher, base_url: str, params: Params | None = None) -> Params:
    data: Params

    def validate(body: BinaryIO) -> None:
        nonlocal data
        data = _read_search(body)

    fetch.get(
        base_url + "/search",
        params=params,
        validate=validate,
        expected_content_type="application/json",
    )
    return data


def _csv_counts(body: BinaryIO, window: Window) -> dict[str, int]:
    wrapper = io.TextIOWrapper(body, encoding="utf-8-sig", newline="")
    try:
        reader = csv.DictReader(wrapper, strict=True)
        if reader.fieldnames != _FIELDS:
            raise ShapeError("Mock export has unexpected CSV columns")
        seen: set[str] = set()
        months: Counter[str] = Counter()
        for row in reader:
            if None in row or any(not row[name] for name in _FIELDS):
                raise ShapeError("Mock export has an incomplete CSV row")
            issued = date.fromisoformat(row["issued_date"])
            if not window.start <= issued <= window.end:
                raise ShapeError("Mock export contains a record outside the window")
            permit_id = row["permit_id"]
            if permit_id in seen:
                raise ShapeError("Mock export contains duplicate permit IDs")
            seen.add(permit_id)
            months[issued.isoformat()[:7]] += 1
        return dict(months)
    except (ValueError, UnicodeError, csv.Error) as error:
        raise ShapeError("Mock export is not valid CSV") from error
    finally:
        wrapper.detach()


def _base_url(url: str) -> str:
    parsed = urlsplit(url)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
    ):
        raise ValueError("Mock portal requires a public HTTP or HTTPS base_url")
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path.rstrip("/"), "", ""))


@dataclass
class _Portal:
    base_url: str
    max_results: int
    params: Params

    def count(self, fetch: Fetcher, window: Window) -> int:
        data = _search(
            fetch,
            self.base_url,
            {
                **self.params,
                "from": window.start.isoformat(),
                "to": window.end.isoformat(),
            },
        )
        if data["max_results"] != self.max_results:
            raise ShapeError("Mock portal result cap differs from source configuration")
        total = data["total"]
        assert isinstance(total, int)
        return total

    def export(self, fetch: Fetcher, window: Window) -> dict[str, int]:
        months: dict[str, int]

        def validate(body: BinaryIO) -> None:
            nonlocal months
            months = _csv_counts(body, window)

        fetch.get(
            self.base_url + "/export",
            params={
                **self.params,
                "from": window.start.isoformat(),
                "to": window.end.isoformat(),
            },
            validate=validate,
            expected_content_type="text/csv",
        )
        return months


class MockConnector:
    """Use the normal Fetcher, queue and split contracts against a local portal."""

    platform = "mock"
    version = "2"

    def probe(self, url: str, fetch: Fetcher) -> ProbeResult:
        try:
            base_url = _base_url(url)
            data = _search(fetch, base_url)
        except BlockedError as error:
            return ProbeResult(
                ok=False,
                platform=self.platform,
                config={},
                access="captcha"
                if "captcha" in str(error).lower()
                else "login_required",
                issuer_hint=None,
                earliest_date=None,
                reported_total=None,
                notes=str(error),
            )
        except (ValueError, ShapeError) as error:
            return ProbeResult(
                ok=False,
                platform=self.platform,
                config={},
                access="public",
                issuer_hint=None,
                earliest_date=None,
                reported_total=None,
                notes=str(error),
            )
        earliest, total, issuer = (
            data.get("earliest_date"),
            data["total"],
            data.get("issuer"),
        )
        assert isinstance(earliest, str) or earliest is None
        assert isinstance(total, int)
        return ProbeResult(
            ok=True,
            platform=self.platform,
            config={"base_url": base_url, "max_results": data["max_results"]},
            access="public",
            issuer_hint=issuer if isinstance(issuer, str) else None,
            earliest_date=earliest,
            reported_total=total,
        )

    def plan(self, source: Source) -> list[TaskSpec]:
        if source.date_from is None:
            raise ValueError("Mock source requires date_from")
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

    def run(self, task: Task, fetch: Fetcher) -> Result:
        if task.kind != "window":
            raise ShapeError(f"Unsupported mock task kind: {task.kind}")
        try:
            window = Window.from_params(task.params)
        except (TypeError, ValueError) as error:
            return Result(Outcome.BROKEN, note=f"Invalid date window: {error}")
        if window.end > load_settings().backfill_as_of:
            return Result(
                Outcome.BROKEN, note="Mock task window exceeds BACKFILL_AS_OF"
            )
        base_url, cap = (
            task.source.config.get("base_url"),
            task.source.config.get("max_results", 10),
        )
        if not isinstance(base_url, str) or type(cap) is not int or cap < 1:
            raise ShapeError("Mock source requires base_url and a positive max_results")
        params: Params = {
            key: task.source.config[key]
            for key in ("fault", "scenario")
            if key in task.source.config
        }
        if any(not isinstance(value, str) for value in params.values()):
            raise ShapeError("Mock fault and scenario settings must be strings")
        try:
            portal = _Portal(_base_url(base_url), cap, params)
        except ValueError as error:
            raise ShapeError(f"Invalid mock source: {error}") from error
        return run_window(task, fetch, portal)
