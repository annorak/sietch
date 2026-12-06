"""Counted ArcGIS downloads with offset or object-ID range pagination."""

import json
import re
from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta
from typing import BinaryIO, cast
from urllib.parse import urlsplit, urlunsplit

from permits.connectors.probes import probe_arcgis
from permits.connectors.window import Window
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

platform = "arcgis"
version = "2"


def _request[T](
    fetch: Fetcher, url: str, params: Params, validate: Callable[[Params], T]
) -> T:
    result: T

    def read(body: BinaryIO) -> None:
        nonlocal result
        try:
            value = json.load(body)
        except (ValueError, UnicodeError) as error:
            raise ShapeError("ArcGIS response is not valid JSON") from error
        if not isinstance(value, dict):
            raise ShapeError("ArcGIS response requires an object")
        data: Params = value
        api_error = data.get("error")
        if isinstance(api_error, dict) and api_error.get("code") in {
            401,
            403,
            498,
            499,
        }:
            raise BlockedError("ArcGIS query requires authentication")
        if api_error is not None:
            raise ShapeError("ArcGIS returned an API error")
        result = validate(data)

    response = fetch.get(
        url,
        params={**params, "f": "json"},
        validate=read,
        expected_content_type=("application/json", "text/plain"),
    )
    response.body.close()
    return result


def _url(config: Params) -> str:
    url = config.get("layer_url")
    if not isinstance(url, str):
        raise ShapeError("ArcGIS source requires layer_url")
    parsed = urlsplit(url)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or not re.search(
            r"/(?:FeatureServer|MapServer)/\d+$", parsed.path.rstrip("/"), re.IGNORECASE
        )
        or parsed.query
        or parsed.fragment
    ):
        raise ShapeError("ArcGIS layer_url requires a public HTTP layer endpoint")
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path.rstrip("/"), "", ""))


def _metadata(data: Params) -> tuple[str, int, bool, dict[str, str]]:
    fields = data.get("fields")
    if (
        data.get("type") != "Feature Layer"
        or "Query" not in str(data.get("capabilities", "")).split(",")
        or not isinstance(fields, list)
        or not fields
    ):
        raise ShapeError("ArcGIS layer requires Query capability and fields")
    schema = {
        str(field["name"]): str(field["type"])
        for field in fields
        if isinstance(field, dict)
        and isinstance(field.get("name"), str)
        and isinstance(field.get("type"), str)
    }
    oid = data.get("objectIdField")
    if oid is None:
        candidates = [
            name for name, kind in schema.items() if kind == "esriFieldTypeOID"
        ]
        oid = candidates[0] if len(candidates) == 1 else None
    cap = data.get("maxRecordCount", 1000)
    if (
        not isinstance(oid, str)
        or schema.get(oid) != "esriFieldTypeOID"
        or re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", oid) is None
        or type(cap) is not int
        or cap < 1
    ):
        raise ShapeError(
            "ArcGIS layer requires an object-ID field and positive result cap"
        )
    advanced = data.get("advancedQueryCapabilities", {})
    pagination = (
        isinstance(advanced, dict) and advanced.get("supportsPagination") is True
    )
    return oid, cap, pagination, schema


def probe(url: str, fetch: Fetcher) -> ProbeResult:
    """Preserve discovery evidence while identifying layer query capabilities."""
    return probe_arcgis(url, fetch)


def plan(source: Source) -> list[TaskSpec]:
    """Plan an issue-date window, or a snapshot if no date field is known."""
    endpoint = _url(source.config)
    cutoff = load_settings().backfill_as_of
    end = min(source.date_to, cutoff) if source.date_to is not None else cutoff
    if source.date_from is not None and source.date_from > end:
        return []
    params: Params = {"as_of": cutoff.isoformat()}
    kind = "snapshot"
    if source.config.get("date_field") is not None:
        if source.date_from is None:
            params["to"] = end.isoformat()
        else:
            params = {"from": source.date_from.isoformat(), "to": end.isoformat()}
            kind = "window"
    return [
        TaskSpec(
            kind=kind, params=params, host=source.host or urlsplit(endpoint).hostname
        )
    ]


def _where(task: Task, schema: dict[str, str], oid: str) -> tuple[str, Window | None]:
    date_field = task.source.config.get("date_field")
    cutoff = load_settings().backfill_as_of
    if task.source.date_from is not None and task.source.date_from > cutoff:
        raise ShapeError("ArcGIS source begins after BACKFILL_AS_OF")
    if date_field is not None and (
        not isinstance(date_field, str)
        or schema.get(date_field) != "esriFieldTypeDate"
        or re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", date_field) is None
    ):
        raise ShapeError("ArcGIS date_field requires an identified date field")
    window = None
    where = "1=1"
    if task.kind == "window":
        window = Window.from_params(task.params)
        if date_field is None:
            raise ShapeError("ArcGIS window requires date_field")
        where = f"{date_field} >= TIMESTAMP '{window.start} 00:00:00' AND "
    elif task.kind == "snapshot":
        if task.params.get("as_of") != cutoff.isoformat():
            raise ShapeError("ArcGIS snapshot task differs from BACKFILL_AS_OF")
        if date_field is not None:
            upper = task.params.get("to")
            if not isinstance(upper, str) or task.source.date_from is not None:
                raise ShapeError("ArcGIS upper-bound snapshot requires replanning")
            window = Window(date.min, date.fromisoformat(upper))
            where = ""
    else:
        raise ShapeError("Unsupported ArcGIS task kind")
    if window is not None:
        if window.end > cutoff or (
            task.source.date_to is not None and window.end > task.source.date_to
        ):
            raise ShapeError("ArcGIS task exceeds BACKFILL_AS_OF or source.date_to")
        end = window.end + timedelta(days=1)
        where += f"{date_field} < TIMESTAMP '{end} 00:00:00'"
    if "oid_min" in task.params or "oid_max" in task.params:
        lower, upper = task.params.get("oid_min"), task.params.get("oid_max")
        if type(lower) is not int or type(upper) is not int or lower > upper:
            raise ShapeError("ArcGIS task requires an inclusive object-ID range")
        where += f" AND {oid} >= {lower} AND {oid} <= {upper}"
    return where, window


def _count(data: Params) -> int:
    if type(data.get("count")) is not int or cast(int, data["count"]) < 0:
        raise ShapeError("ArcGIS count query requires a nonnegative count")
    return cast(int, data["count"])


def _ids(data: Params) -> list[int]:
    ids = data.get("objectIds")
    if (
        not isinstance(ids, list)
        or any(type(item) is not int for item in ids)
        or len(set(cast(list[int], ids))) != len(ids)
        or data.get("exceededTransferLimit", False) is not False
    ):
        raise ShapeError(
            "ArcGIS ID query requires a complete list of distinct integer IDs"
        )
    return cast(list[int], ids)


def _split(task: Task, lower: int, upper: int, total: int) -> Result:
    if lower >= upper:
        return Result(
            Outcome.BROKEN,
            expected_count=total,
            note="ArcGIS single object-ID range exceeds result cap",
        )
    midpoint = (lower + upper) // 2
    return Result(
        Outcome.SPLIT,
        next_tasks=[
            TaskSpec(
                kind=task.kind,
                scope="item",
                params={**task.params, "oid_min": first, "oid_max": last},
                lane=task.lane,
                host=task.host,
                priority=task.priority,
            )
            for first, last in ((lower, midpoint), (midpoint + 1, upper))
        ],
        expected_count=total,
        note=f"ArcGIS object-ID range has {total} records above the result cap",
    )


def _range_split(
    task: Task, fetch: Fetcher, query: str, where: str, total: int
) -> Result:
    if "oid_min" in task.params:
        return _split(
            task,
            cast(int, task.params["oid_min"]),
            cast(int, task.params["oid_max"]),
            total,
        )
    ids = _request(fetch, query, {"where": where, "returnIdsOnly": True}, _ids)
    if len(ids) != total:
        return Result(
            Outcome.RETRY,
            expected_count=total,
            note="ArcGIS ID count differs from count query",
        )
    if not ids:
        return Result(
            Outcome.RETRY,
            expected_count=total,
            note="ArcGIS transfer limit contradicts an empty count",
        )
    return _split(task, min(ids), max(ids), total)


def run(task: Task, fetch: Fetcher) -> Result:
    """Save validated pages and compare unique saved records to the count query."""
    endpoint = _url(task.source.config)
    oid, cap, pagination, schema = _request(fetch, endpoint, {}, _metadata)
    try:
        where, window = _where(task, schema, oid)
    except (TypeError, ValueError) as error:
        raise ShapeError(f"Invalid ArcGIS window: {error}") from error
    query = endpoint + "/query"
    total = _request(fetch, query, {"where": where, "returnCountOnly": True}, _count)
    partition = not pagination or task.scope == "source"
    if partition and total > cap:
        return _range_split(task, fetch, query, where, total)

    start_ms, end_ms = float("-inf"), float("inf")
    if window is not None:
        if window.start != date.min:
            start_ms = datetime.combine(window.start, time(), UTC).timestamp() * 1000
        end_ms = (
            datetime.combine(window.end + timedelta(days=1), time(), UTC).timestamp()
            * 1000
        )
    months: dict[str, int] = {}
    saved_count = 0
    previous: int | None = None
    page_ids: list[int] = []
    more = False

    def validate(data: Params) -> None:
        nonlocal more
        features = data.get("features")
        more_value = data.get("exceededTransferLimit", False)
        if not isinstance(features, list) or type(more_value) is not bool:
            raise ShapeError(
                "ArcGIS page requires features and a boolean transfer limit"
            )
        more = more_value
        if len(features) > cap:
            raise ShapeError("ArcGIS page exceeds the layer result cap")
        for feature in features:
            attributes = (
                feature.get("attributes") if isinstance(feature, dict) else None
            )
            if not isinstance(attributes, dict) or type(attributes.get(oid)) is not int:
                raise ShapeError("ArcGIS feature requires integer object-ID attributes")
            value = cast(int, attributes[oid])
            if not pagination and value in page_ids:
                raise ShapeError("ArcGIS page repeats an object ID")
            if pagination and (page_ids or previous is not None):
                last = page_ids[-1] if page_ids else previous
                if last is not None and value <= last:
                    raise ShapeError("ArcGIS pagination is not ordered by object ID")
            if "oid_min" in task.params and not cast(
                int, task.params["oid_min"]
            ) <= value <= cast(int, task.params["oid_max"]):
                raise ShapeError("ArcGIS feature lies outside the object-ID range")
            if window is not None:
                stamp = attributes.get(cast(str, task.source.config["date_field"]))
                if type(stamp) not in {int, float}:
                    raise ShapeError("ArcGIS feature requires a numeric issue date")
                if not start_ms <= cast(float, stamp) < end_ms:
                    raise ShapeError("ArcGIS feature lies outside the date window")
                try:
                    issued = datetime.fromtimestamp(cast(float, stamp) / 1000, UTC)
                except (ValueError, OverflowError, OSError) as error:
                    raise ShapeError(
                        "ArcGIS issue date is outside the calendar"
                    ) from error
                month = issued.date().isoformat()[:7]
                months[month] = months.get(month, 0) + 1
            page_ids.append(value)

    while True:
        page_ids.clear()
        more = False

        params: Params = {"where": where, "outFields": "*", "returnGeometry": True}
        if pagination:
            params.update(
                resultOffset=saved_count,
                resultRecordCount=cap,
                orderByFields=f"{oid} ASC",
            )
        _request(fetch, query, params, validate)
        saved_count += len(page_ids)
        if not pagination and more:
            return _range_split(task, fetch, query, where, total)
        if saved_count > total or not page_ids and (more or saved_count < total):
            return Result(
                Outcome.RETRY,
                saved_count=saved_count,
                expected_count=total,
                note="ArcGIS pages disagree with count query",
            )
        if not more and (saved_count >= total or len(page_ids) < cap) or not pagination:
            break
        if more and saved_count >= total:
            return Result(
                Outcome.RETRY,
                saved_count=saved_count,
                expected_count=total,
                note="ArcGIS transfer limit exceeds reported count",
            )
        if partition:
            return _range_split(task, fetch, query, where, total)
        previous = page_ids[-1]
    if saved_count != total:
        return Result(
            Outcome.RETRY,
            saved_count=saved_count,
            expected_count=total,
            note="ArcGIS saved and reported counts differ",
        )
    return Result(
        Outcome.DONE,
        saved_count=saved_count,
        expected_count=total,
        month_counts=months if window is not None else None,
    )
