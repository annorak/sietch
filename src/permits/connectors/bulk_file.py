"""Platform connector for static bulk downloads."""

from dataclasses import replace
from typing import cast

from permits.core.bulk_files import declared_file_tasks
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
version = "3"
task_budgets = {"file": 6 * 60 * 60}


def probe(url: str, fetch: Fetcher) -> ProbeResult:
    """Identify the source and public access conditions for static bulk downloads."""
    spec = file_tasks({"url": url})[0]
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
    try:
        return declared_file_tasks(params)
    except (TypeError, ValueError) as error:
        raise ShapeError(str(error)) from error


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
            replace(spec, scope="item", lane=task.lane, priority=task.priority)
            for spec in file_tasks(task.params)
        ]
        return Result(
            Outcome.SPLIT, next_tasks=children, note=f"{len(children)} fixed file URLs"
        )
    if task.kind != "file":
        raise ShapeError(f"Unsupported bulk file task {task.kind!r}")
    spec = file_tasks(
        {"url": task.params.get("url"), "format": task.params.get("format")}
    )[0]
    fetch.download_file(
        cast(str, spec.params["url"]), file_format=cast(str, spec.params["format"])
    )
    return Result(Outcome.DONE)
