"""Platform connector for static bulk downloads."""

from dataclasses import replace
from typing import cast
from urllib.parse import urlsplit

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
from permits.fetch.validators import validate_bulk_file

platform = "bulk_file"
version = "1"


def _file(url: object, file_format: object) -> TaskSpec:
    if not isinstance(url, str):
        raise ShapeError("Bulk files need a download URL")
    try:
        parsed = urlsplit(url)
        _ = parsed.port
    except ValueError as error:
        raise ShapeError("Invalid bulk file URL") from error
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.fragment
        or any(char.isspace() for char in url)
    ):
        raise ShapeError("Expected a public HTTP or HTTPS file URL")
    if file_format is None:
        file_format = parsed.path.rsplit(".", 1)[-1].lower()
    if file_format not in ("csv", "xls", "xlsx", "zip"):
        raise ShapeError("Bulk files require a csv, xls, xlsx or zip format")
    assert isinstance(file_format, str)
    return TaskSpec(
        kind="file", params={"url": url, "format": file_format}, host=parsed.hostname
    )


def probe(url: str, fetch: Fetcher) -> ProbeResult:
    """Identify the source and public access conditions for static bulk downloads."""
    spec = _file(url, None)
    file_format = cast(str, spec.params["format"])
    page = fetch.get(url, validate=validate_bulk_file(file_format))
    return ProbeResult(
        ok=True,
        platform=platform,
        config={"url": url, "format": file_format},
        access="public",
        issuer_hint=None,
        earliest_date=None,
        reported_total=None,
        notes=f"Public {file_format} download at {page.final_url}. Publisher and record coverage require review.",
    )


def file_tasks(params: Params) -> list[TaskSpec]:
    """Validate one declared URL or a fixed list using the same file contract."""
    if "urls" not in params:
        return [_file(params.get("url"), params.get("format"))]
    if "url" in params:
        raise ShapeError("Configure either url or urls for a bulk source")
    urls = params.get("urls")
    if not isinstance(urls, list) or not urls:
        raise ShapeError("A bulk file set requires a nonempty list of URLs")
    files = [_file(url, params.get("format")) for url in urls]
    if len({spec.params["url"] for spec in files}) != len(files):
        raise ShapeError("Bulk file URLs must be unique")
    return files


def plan(source: Source) -> list[TaskSpec]:
    """Describe initial download tasks for static bulk downloads."""
    if source.date_from and source.date_from > load_settings().backfill_as_of:
        return []
    if "urls" in source.config:
        files = file_tasks(source.config)
        if len(files) == 1:
            return files
        params: Params = {
            k: source.config[k] for k in ("urls", "format") if k in source.config
        }
        return [TaskSpec(kind="files", params=params, host=files[0].host)]
    return file_tasks(source.config)


def run(task: Task, fetch: Fetcher) -> Result:
    """Save and validate one slice for static bulk downloads."""
    if task.source.date_from and task.source.date_from > load_settings().backfill_as_of:
        raise ShapeError("Bulk source starts after BACKFILL_AS_OF")
    if task.kind == "files":
        children = [
            replace(spec, lane=task.lane, priority=task.priority)
            for spec in file_tasks(task.params)
        ]
        return Result(
            Outcome.SPLIT, next_tasks=children, note=f"{len(children)} fixed file URLs"
        )
    if task.kind != "file":
        raise ShapeError(f"Unsupported bulk file task {task.kind!r}")
    spec = _file(task.params.get("url"), task.params.get("format"))
    fetch.download_file(
        cast(str, spec.params["url"]), file_format=cast(str, spec.params["format"])
    )
    return Result(Outcome.DONE)
