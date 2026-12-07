"""Download resources from a validated snapshot of a CKAN package listing."""

import csv
import json
from collections import Counter
from io import TextIOWrapper
from typing import BinaryIO, cast
from urllib.parse import urlsplit

from permits.connectors.probes import probe_ckan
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
from permits.fetch.errors import BlockedError, GoneError, ShapeError
from permits.fetch.fetcher import Fetcher
from permits.fetch.validators import iter_json_events, validate_bulk_file, validate_pdf

platform = "ckan"
version = "2026.12.7.1"
task_budgets = {"resource": 6 * 60 * 60}
_FORMATS = {"csv", "zip", "xls", "xlsx", "pdf", "json"}


def _url(value: object) -> str:
    if not isinstance(value, str):
        raise ShapeError("CKAN requires an absolute public resource URL")
    try:
        parsed = urlsplit(value)
        valid = (
            parsed.scheme in {"http", "https"}
            and bool(parsed.hostname)
            and parsed.username is None
            and parsed.password is None
            and not parsed.fragment
        )
        _ = parsed.port
    except ValueError as error:
        raise ShapeError("CKAN resource URL is invalid") from error
    if not valid:
        raise ShapeError("CKAN requires an absolute HTTP URL without credentials")
    return value


def _config(source: Source) -> tuple[str, str]:
    base = _url(source.config.get("base_url")).rstrip("/")
    if urlsplit(base).query:
        raise ShapeError("CKAN base_url must not contain a query")
    dataset = source.config.get("dataset_id")
    if not isinstance(dataset, str) or not dataset.strip():
        raise ShapeError("CKAN requires a dataset_id")
    return base, dataset


def _resource(value: object) -> Params:
    if not isinstance(value, dict):
        raise ShapeError("CKAN resource must be an object")
    resource_id, file_format = value.get("id"), value.get("format")
    if not isinstance(resource_id, str) or not resource_id.strip():
        raise ShapeError("CKAN resource requires an ID")
    if not isinstance(file_format, str) or file_format.lower() not in _FORMATS:
        raise ShapeError("CKAN resource has an unsupported or missing format")
    result: Params = {
        "id": resource_id,
        "url": _url(value.get("url")),
        "format": file_format.lower(),
    }
    if value.get("datastore_active") is True:
        result["datastore_active"] = True
    size = value.get("size")
    if size is not None:
        if type(size) is not int or size < 0:
            raise ShapeError("CKAN resource size must be a nonnegative integer")
        result["size"] = size
    return result


def probe(url: str, fetch: Fetcher) -> ProbeResult:
    """Require public permit record evidence, rather than a download link alone."""
    return probe_ckan(url, fetch)


def plan(source: Source) -> list[TaskSpec]:
    """Inspect one complete package without inventing a date filter for its files."""
    base, _ = _config(source)
    if (
        source.date_from is not None
        and source.date_from > load_settings().backfill_as_of
    ):
        return []
    return [TaskSpec(kind="package", params={}, host=urlsplit(base).hostname)]


def _resource_tasks(task: Task, published: list[object]) -> list[TaskSpec]:
    ids = Counter(
        value["id"]
        for value in published
        if isinstance(value, dict) and isinstance(value.get("id"), str)
    )
    children = []
    valid = 0
    for index, value in enumerate(published):
        host: str | None
        try:
            params = _resource(value)
            if ids[cast(str, params["id"])] > 1:
                raise ShapeError("CKAN package repeats a resource ID")
        except ShapeError as error:
            reason = str(error)
            kind, host = "invalid_resource", task.host
            params = {
                "package_task_id": task.task_id,
                "resource_index": index,
                "reason": reason,
            }
        else:
            valid += 1
            kind, host = "resource", urlsplit(cast(str, params["url"])).hostname
        children.append(
            TaskSpec(
                kind,
                params,
                scope="item",
                host=host,
                lane=task.lane,
                priority=task.priority,
            )
        )
    if not valid:
        raise ShapeError(
            "CKAN package has no usable resource: " + str(children[0].params["reason"])
        )
    return children


def _package(task: Task, fetch: Fetcher) -> Result:
    base, dataset = _config(task.source)
    children: list[TaskSpec]

    def validate(body: BinaryIO) -> None:
        nonlocal children
        try:
            data = json.load(body)
        except (ValueError, UnicodeError) as error:
            raise ShapeError("CKAN package_show is not valid JSON") from error
        if not isinstance(data, dict):
            raise ShapeError("CKAN package_show requires an object")
        api_error = data.get("error")
        if isinstance(api_error, dict):
            if api_error.get("__type") == "Authorization Error":
                raise BlockedError("CKAN package requires authorization")
            if api_error.get("__type") == "Not Found Error":
                raise GoneError("CKAN package no longer exists")
        package = data.get("result")
        if data.get("success") is not True or not isinstance(package, dict):
            raise ShapeError("CKAN package_show did not succeed")
        if package.get("private") is True:
            raise BlockedError("CKAN package is private")
        if dataset not in (package.get("id"), package.get("name")):
            raise ShapeError("CKAN package ID differs from the requested dataset")
        published = package.get("resources")
        if not isinstance(published, list) or not published:
            raise ShapeError("CKAN package requires published resources")
        reported = package.get("num_resources")
        if reported is not None and (
            type(reported) is not int or reported != len(published)
        ):
            raise ShapeError("CKAN resource list contradicts its reported total")
        children = _resource_tasks(task, published)

    fetch.get(
        base + "/api/3/action/package_show",
        params={"id": dataset},
        validate=validate,
        expected_content_type="application/json",
    )
    return Result(
        Outcome.SPLIT,
        next_tasks=children,
        note=f"Package snapshot contains {len(children)} resources; permit row counts unknown",
    )


def _datastore_count(task: Task, fetch: Fetcher, resource_id: str) -> int:
    base, _ = _config(task.source)
    total = 0

    def validate(body: BinaryIO) -> None:
        nonlocal total
        try:
            data = json.load(body)
        except (ValueError, UnicodeError) as error:
            raise ShapeError("CKAN datastore count is not valid JSON") from error
        if not isinstance(data, dict) or data.get("success") is not True:
            raise ShapeError("CKAN datastore count did not succeed")
        result = data.get("result")
        if not isinstance(result, dict):
            raise ShapeError("CKAN datastore count requires a result object")
        reported = result.get("total")
        if type(reported) is not int or reported < 0:
            raise ShapeError("CKAN datastore count requires a nonnegative total")
        if result.get("total_was_estimated", False) is not False:
            raise ShapeError("CKAN datastore count requires an exact total")
        if result.get("records") != []:
            raise ShapeError("CKAN datastore count ignored the zero record limit")
        if "resource_id" in result and result["resource_id"] != resource_id:
            raise ShapeError("CKAN datastore count returned a different resource")
        total = reported

    fetch.get(
        base + "/api/3/action/datastore_search",
        params={"resource_id": resource_id, "limit": 0},
        validate=validate,
        expected_content_type="application/json",
    )
    return total


def _csv_count(body: BinaryIO) -> int:
    text = TextIOWrapper(body, encoding="utf-8-sig", newline="")
    try:
        rows = csv.reader(text, strict=True)
        header = next(rows, [])
        if (
            not header
            or any(not name.strip() for name in header)
            or len(header) != len(set(header))
        ):
            raise ShapeError("CKAN CSV resource requires unique nonempty column names")
        count = 0
        for row in rows:
            if not row:
                continue
            if len(row) != len(header):
                raise ShapeError("CKAN CSV resource has a malformed record")
            count += 1
        return count
    except (UnicodeError, csv.Error) as error:
        raise ShapeError("CKAN CSV resource is not valid UTF-8 CSV") from error
    finally:
        text.detach()


def _json_count(body: BinaryIO) -> int:
    """Validate a JSON record array without retaining the complete document."""
    events = iter_json_events(body)
    if next(events, (None, None))[0] != "start_array":
        raise ShapeError("CKAN JSON resource requires an array of record objects")
    depth, count = 1, 0
    for event, _ in events:
        if depth == 1 and event not in {"start_map", "end_array"}:
            raise ShapeError("CKAN JSON resource requires an array of record objects")
        if depth == 1 and event == "start_map":
            count += 1
        if event in {"start_array", "start_map"}:
            depth += 1
        elif event in {"end_array", "end_map"}:
            depth -= 1
    return count


def _download(task: Task, fetch: Fetcher) -> Result:
    resource = _resource(task.params)
    file_format = cast(str, resource["format"])
    expected = (
        _datastore_count(task, fetch, cast(str, resource["id"]))
        if resource.get("datastore_active") is True and file_format in {"csv", "json"}
        else None
    )
    rows: int | None = None

    def validate(body: BinaryIO) -> None:
        nonlocal rows
        if file_format == "pdf":
            validate_pdf(body)
        elif file_format == "json":
            count = _json_count(body)
            if expected is not None:
                rows = count
        else:
            validate_bulk_file(file_format)(body)
            if file_format == "csv" and expected is not None:
                body.seek(0)
                rows = _csv_count(body)
        if "size" in resource and rows == expected:
            body.seek(0, 2)
            if body.tell() != resource["size"]:
                raise ShapeError("CKAN resource bytes differ from its declared size")

    fetch.get(cast(str, resource["url"]), validate=validate)
    if rows != expected:
        return Result(
            Outcome.RETRY,
            saved_count=rows,
            expected_count=expected,
            note=f"Downloaded {rows} resource records, datastore reported {expected}",
        )
    return Result(Outcome.DONE, saved_count=rows, expected_count=expected)


def run(task: Task, fetch: Fetcher) -> Result:
    """Split a validated package snapshot or save one validated resource unchanged."""
    if (
        task.source.date_from is not None
        and task.source.date_from > load_settings().backfill_as_of
    ):
        return Result(Outcome.BROKEN, note="CKAN source begins after BACKFILL_AS_OF")
    if task.kind == "package":
        return _package(task, fetch)
    if task.kind == "resource":
        return _download(task, fetch)
    if task.kind == "invalid_resource":
        return Result(Outcome.BROKEN, note=cast(str, task.params["reason"]))
    return Result(Outcome.BROKEN, note=f"Unsupported CKAN task kind {task.kind!r}")
