"""Durable per-source checks and atomic completion from task evidence."""

from calendar import monthrange
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, timedelta
from functools import cache
from itertools import pairwise
from typing import Any, NotRequired, TypedDict, cast

from psycopg import Connection
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from permits.core.bulk_files import declared_file_tasks
from permits.core.config import DEFAULT_EMPTY_MONTH_NEIGHBOR_THRESHOLD, load_settings
from permits.core.coverage import legacy_arcgis_snapshot, plan_counted_source
from permits.core.models import Json, Params, Source, TaskScope, TaskSpec

TIER1_CHECK_NAMES = ("slice_counts", "window_coverage", "empty_months", "task_states")
COUNTED_PLATFORMS = {"socrata", "arcgis"}


def required_tier1_checks(platform: str) -> tuple[str, ...]:
    if platform in COUNTED_PLATFORMS:
        return (*TIER1_CHECK_NAMES, "total_reconciles")
    return TIER1_CHECK_NAMES


class TaskEvidence(TypedDict):
    """The persisted fields consumed by completeness checks."""

    task_id: int
    parent_task_id: int | None
    kind: NotRequired[str]
    scope: NotRequired[TaskScope]
    outcome: NotRequired[str | None]
    last_error: NotRequired[str | None]
    stopped_by_task_id: NotRequired[int | None]
    params: dict[str, Any]
    status: str
    saved_count: int | None
    expected_count: int | None
    month_counts: dict[str, int] | None
    reconciliation: NotRequired[dict[str, int] | None]


@dataclass(frozen=True)
class CheckResult:
    """One named check and the durable evidence supporting its verdict."""

    name: str
    passed: bool
    details: Params


def evaluate_checks(
    tasks: list[TaskEvidence],
    date_from: date | None,
    date_to: date | None,
    *,
    empty_month_neighbor_threshold: int = DEFAULT_EMPTY_MONTH_NEIGHBOR_THRESHOLD,
    module_bounds: dict[str, date | None] | None = None,
    empty_modules: set[str] | None = None,
    snapshot_config: Params | None = None,
    reconciliation_plan: list[TaskSpec] | None = None,
    legacy_snapshot: Params | None = None,
) -> list[CheckResult]:
    """Evaluate successful leaf slices, retaining unresolved work as failures."""
    if empty_month_neighbor_threshold < 0:
        raise ValueError("empty month neighbor threshold must be nonnegative")
    leaves = [task for task in tasks if task["status"] != "split"]
    children: dict[int, list[TaskEvidence]] = {}
    by_id = {task["task_id"]: task for task in tasks}
    for task in tasks:
        if (parent_id := task["parent_task_id"]) is not None:
            children.setdefault(parent_id, []).append(task)

    @cache
    def saved(task_id: int) -> int | None:
        task = by_id[task_id]
        if task["status"] != "split":
            return task["saved_count"] if task["status"] == "done" else None
        counts = [saved(child["task_id"]) for child in children.get(task_id, [])]
        if not counts or any(count is None for count in counts):
            return None
        return sum(count for count in counts if count is not None)

    mismatches = [
        task["task_id"]
        for task in tasks
        if task["expected_count"] is not None
        and saved(task["task_id"]) != task["expected_count"]
    ]
    unresolved = [
        task["task_id"]
        for task in tasks
        if task["status"] not in {"done", "split"}
        or task["status"] == "split"
        and not children.get(task["task_id"])
    ]
    # A pagination chain can be thousands of pages deep without any split partitions.
    coverage_tasks = leaves
    invalid_partitions: list[int] = []
    if len(leaves) != len(tasks):
        coverage_tasks, invalid_partitions = _coverage_tasks(tasks, children, saved)
    mismatches.extend(invalid_partitions)
    exclusions: Counter[str] = Counter()
    excluded_links: Counter[str] = Counter()
    missing_items: list[Json] = []
    for task in tasks:
        if task["status"] in {"done", "split"}:
            excluded_links.update(
                {
                    reason.removeprefix("excluded_links_"): count
                    for reason, count in (task.get("reconciliation") or {}).items()
                    if reason.startswith("excluded_links_")
                }
            )
        if task["status"] != "dead":
            continue
        if task.get("stopped_by_task_id") is not None or (
            task.get("outcome") is None and task.get("last_error") == "source_stopped"
        ):
            exclusions["source_stopped"] += 1
        elif task.get("scope") == "item":
            outcome = task.get("outcome")
            kind = "exhausted" if outcome == "retry" else outcome or "unknown"
            exclusions[kind] += 1
            missing_items.append(
                {
                    "task_id": task["task_id"],
                    "kind": task.get("kind"),
                    "params": task["params"],
                    "outcome": kind,
                    "reason": task.get("last_error"),
                }
            )
    if reconciliation_plan and reconciliation_plan[0].kind == "snapshot":
        spec = reconciliation_plan[0]
        coverage = CheckResult(
            "window_coverage",
            any(
                t.get("kind") == "snapshot"
                and t["status"] == "done"
                and t["params"] == spec.params
                for t in coverage_tasks
            )
            and not invalid_partitions,
            {"applicable": False, "scope": "Unfiltered snapshot"},
        )
    elif snapshot_config is not None:
        coverage = _snapshot_coverage(tasks, snapshot_config)
    else:
        if reconciliation_plan:
            window = next(spec for spec in reconciliation_plan if spec.kind == "window")
            date_from = date.fromisoformat(cast(str, window.params["from"]))
            date_to = date.fromisoformat(cast(str, window.params["to"]))
        coverage = _module_coverage(
            coverage_tasks,
            date_from,
            date_to,
            invalid_partitions,
            module_bounds,
            empty_modules,
        )
    results = [
        CheckResult(
            "slice_counts",
            not mismatches and bool(tasks),
            {"mismatched_task_ids": [task_id for task_id in mismatches]},
        ),
        coverage,
        _check_months(leaves, empty_month_neighbor_threshold),
        CheckResult(
            "task_states",
            not unresolved and bool(tasks),
            {
                "unresolved_task_ids": [task_id for task_id in unresolved],
                "task_count": len(tasks),
                "excluded_by_reason": dict(exclusions),
                "excluded_links_by_reason": dict(excluded_links),
                "missing_items": missing_items,
            },
        ),
    ]
    if reconciliation_plan is not None:
        results.append(
            _total_reconciles(
                tasks,
                reconciliation_plan,
                saved,
                set(mismatches + unresolved),
                coverage.passed,
                legacy_snapshot,
            )
        )
    return results


def _total_reconciles(
    tasks: list[TaskEvidence],
    plan: list[TaskSpec],
    saved: Callable[[int], int | None],
    invalid: set[int],
    coverage_passed: bool,
    legacy_snapshot: Params | None,
) -> CheckResult:
    """Reconcile independently counted exclusions with completed, counted download trees."""
    expected = {spec.kind: spec.params for spec in plan}
    roots: dict[str, TaskEvidence] = {}
    by_id = {task["task_id"]: task for task in tasks}
    for task in tasks:
        kind = task.get("kind", "")
        parent_id = task["parent_task_id"]
        if kind != "reconcile" and (
            task["expected_count"] is None or task["expected_count"] < 0
        ):
            invalid.add(task["task_id"])
        if parent_id is None:
            if kind == "snapshot" and task["params"] == legacy_snapshot:
                # Keep v2 count and task-state failures; only the full snapshot supplies rows.
                continue
            if kind in roots or expected.get(kind) != task["params"]:
                invalid.add(task["task_id"])
            else:
                roots[kind] = task
        else:
            parent = by_id.get(parent_id)
            if (
                parent is None
                or parent["status"] != "split"
                or not (
                    kind == parent.get("kind")
                    or kind == "export"
                    and parent.get("kind") == "window"
                )
            ):
                invalid.add(task["task_id"])
    missing = sorted(expected.keys() - roots.keys())
    details: Params = {
        "missing_tasks": list(missing),
        "invalid_task_ids": [task_id for task_id in sorted(invalid)],
    }
    if "snapshot" in expected:
        snapshot = roots.get("snapshot")
        actual = saved(snapshot["task_id"]) if snapshot else None
        total = snapshot["expected_count"] if snapshot else None
        details.update(
            expected["snapshot"],
            mode="snapshot",
            unfiltered_total=total,
            snapshot_rows=actual,
        )
        matched = total is not None and actual == total
    else:
        dated = saved(roots["window"]["task_id"]) if "window" in roots else None
        undated = saved(roots["undated"]["task_id"]) if "undated" in roots else None
        audit = roots.get("reconcile")
        counts = (
            audit.get("reconciliation") if audit and audit["status"] == "done" else None
        )
        counts = counts or {}
        total = counts.get("unfiltered_total")
        before = counts.get("before_date_from")
        after = counts.get("after_cutoff")
        matched = (
            type(total) is int
            and type(before) is int
            and before >= 0
            and type(after) is int
            and after >= 0
            and dated is not None
            and undated is not None
            and dated + undated + before + after == total
        )
        details.update(
            expected["reconcile"],
            mode="window",
            dated_rows=dated,
            undated_rows=undated,
            unfiltered_total=total,
            before_date_from=before,
            after_cutoff=after,
        )
    return CheckResult(
        "total_reconciles",
        matched and coverage_passed and not invalid and not missing,
        details,
    )


def _snapshot_coverage(tasks: list[TaskEvidence], config: Params) -> CheckResult:
    """A history-limited bulk download finishes only when every declared file finishes."""
    try:
        files = {
            (cast(str, f.params["url"]), cast(str, f.params["format"]))
            for f in declared_file_tasks(config)
        }
    except (TypeError, ValueError) as error:
        return CheckResult("window_coverage", False, {"error": str(error)})
    finished = set()
    for task in tasks:
        if task.get("kind") == "file" and task["status"] == "done":
            url, fmt = task["params"].get("url"), task["params"].get("format")
            if isinstance(url, str) and isinstance(fmt, str):
                finished.add((url, fmt))
    missing = sorted(url for url, fmt in files if (url, fmt) not in finished)
    return CheckResult(
        "window_coverage",
        bool(files) and not missing,
        {
            "applicable": False,
            "declared_files": len(files),
            "missing_files": [*missing],
            "scope": "Whole-file snapshot; issuer history remains partial",
        },
    )


def _coverage_tasks(
    tasks: list[TaskEvidence],
    children: dict[int, list[TaskEvidence]],
    saved: Callable[[int], int | None],
) -> tuple[list[TaskEvidence], list[int]]:
    """Visit each partition once, emitting one window for a valid OID root."""
    coverage: list[TaskEvidence] = []
    invalid: list[int] = []
    task_ids = {task["task_id"] for task in tasks}

    def visit(task: TaskEvidence, suppressed: bool) -> bool:
        branches = children.get(task["task_id"], [])
        is_range = task["status"] == "split" and (
            task.get("kind") in {"undated", "snapshot"}
            or any(
                "oid_min" in branch["params"] or "oid_max" in branch["params"]
                for branch in [task, *branches]
            )
        )
        complete = (
            task["status"] == "done" or task["status"] == "split" and bool(branches)
        )
        for branch in branches:
            complete = visit(branch, suppressed or is_range) and complete
        if is_range:
            if any(
                "id_before" in child["params"] or "id_from" in child["params"]
                for child in branches
            ):
                complete = _valid_row_id_partition(task, branches) and complete
            else:
                complete = _valid_oid_partition(task, branches) and complete
            complete = (
                task["expected_count"] is not None
                and saved(task["task_id"]) == task["expected_count"]
                and complete
            )
            if not complete:
                invalid.append(task["task_id"])
            elif not suppressed:
                replacement = task.copy()
                replacement["status"] = "done"
                coverage.append(replacement)
        elif task["status"] != "split" and not suppressed:
            coverage.append(task)
        return complete

    for task in tasks:
        if task["parent_task_id"] not in task_ids:
            visit(task, False)
    return coverage, invalid


def _valid_row_id_partition(parent: TaskEvidence, children: list[TaskEvidence]) -> bool:
    """Socrata's opaque ID ranges meet at one exclusive/inclusive boundary."""
    if len(children) != 2 or any(c.get("kind") != parent.get("kind") for c in children):
        return False
    params = parent["params"]
    for left, right in (children, children[::-1]):
        pivot = left["params"].get("id_before")
        if (
            isinstance(pivot, str)
            and pivot
            and pivot not in (params.get("id_from"), params.get("id_before"))
            and left["params"] == params | {"id_before": pivot}
            and right["params"] == params | {"id_from": pivot}
        ):
            return True
    return False


def _valid_oid_partition(parent: TaskEvidence, children: list[TaskEvidence]) -> bool:
    """Require unchanged filters and a complete subdivision of a known parent range."""
    if len(children) < 2:
        return False
    filters = {
        key: value
        for key, value in parent["params"].items()
        if key not in {"oid_min", "oid_max"}
    }
    for child in children:
        params = child["params"]
        if (
            type(params.get("oid_min")) is not int
            or type(params.get("oid_max")) is not int
        ):
            return False
        if params["oid_min"] > params["oid_max"] or child.get("kind") != parent.get(
            "kind"
        ):
            return False
        if {
            key: value
            for key, value in params.items()
            if key not in {"oid_min", "oid_max"}
        } != filters:
            return False
    ordered = sorted(children, key=lambda child: child["params"]["oid_min"])
    if any(
        left["params"]["oid_max"] + 1 != right["params"]["oid_min"]
        for left, right in pairwise(ordered)
    ):
        return False
    params = parent["params"]
    if "oid_min" in params or "oid_max" in params:
        return (
            type(params.get("oid_min")) is int
            and type(params.get("oid_max")) is int
            and ordered[0]["params"]["oid_min"] == params["oid_min"]
            and ordered[-1]["params"]["oid_max"] == params["oid_max"]
        )
    return True


def _module_coverage(
    tasks: list[TaskEvidence],
    date_from: date | None,
    date_to: date | None,
    invalid: list[int],
    module_bounds: dict[str, date | None] | None,
    empty_modules: set[str] | None,
) -> CheckResult:
    if module_bounds is None:
        return _check_windows(tasks, date_from, date_to, invalid)
    errors: list[str] = []
    for module, start in module_bounds.items():
        group = [
            task
            for task in tasks
            if task["params"].get("module") == module and task.get("kind") != "detail"
        ]
        if empty_modules and module in empty_modules:
            if any(task["saved_count"] not in (None, 0) for task in group):
                errors.append(f"{module}: saved records contradict zero-total evidence")
            continue
        if not group:
            errors.append(f"{module}: no window tasks")
            continue
        result = _check_windows(group, start, date_to, invalid)
        if not result.passed:
            errors.append(f"{module}: {result.details['errors']}")
    if any(
        task.get("kind") == "window"
        and task["params"].get("module") not in module_bounds
        for task in tasks
    ):
        errors.append("Window belongs to an unknown module")
    return CheckResult(
        "window_coverage",
        bool(module_bounds) and not invalid and not errors,
        {
            "errors": [error for error in errors],
            "invalid_task_ids": [i for i in invalid],
            "applicable": True,
        },
    )


def _check_windows(
    tasks: list[TaskEvidence],
    date_from: date | None,
    date_to: date | None,
    invalid_partitions: list[int],
) -> CheckResult:
    windows = []
    invalid = list(invalid_partitions)
    for task in tasks:
        params = task["params"]
        if "from" not in params and "to" not in params and task.get("kind") != "window":
            continue
        try:
            start, end = (
                date.fromisoformat(params["from"]),
                date.fromisoformat(params["to"]),
            )
            if start > end:
                raise ValueError("reversed window")
        except (KeyError, TypeError, ValueError):
            invalid.append(task["task_id"])
            continue
        if task["status"] == "done":
            windows.append((start, end, task))
    windows.sort(key=lambda window: (window[0], window[1]))
    coverage_errors: list[str] = []
    if date_from is None or date_to is None or date_from > date_to:
        coverage_errors.append("source coverage bounds require review")
    if invalid:
        coverage_errors.append("invalid date windows")
    if windows and date_from is not None and date_to is not None:
        cursor = date_from.toordinal()
        for start, end, _ in windows:
            if start.toordinal() > cursor:
                coverage_errors.append(
                    f"gap from {date.fromordinal(cursor)} to {start - timedelta(days=1)}"
                )
            if start.toordinal() < cursor:
                coverage_errors.append(
                    f"overlap or out-of-range window starting {start}"
                )
            cursor = max(cursor, end.toordinal() + 1)
        if cursor != date_to.toordinal() + 1:
            coverage_errors.append("windows do not end at source date_to")
    elif not windows and any(
        "from" in task["params"] or "to" in task["params"] for task in tasks
    ):
        coverage_errors.append("no finished windows")

    return CheckResult(
        "window_coverage",
        not coverage_errors and bool(tasks),
        {
            "errors": [error for error in coverage_errors],
            "invalid_task_ids": [task_id for task_id in invalid],
            "applicable": bool(windows) or bool(invalid),
        },
    )


def _check_months(
    leaves: list[TaskEvidence], empty_month_neighbor_threshold: int
) -> CheckResult:
    if not any("module" in task["params"] for task in leaves):
        return _check_month_evidence(leaves, empty_month_neighbor_threshold)
    groups: dict[str, list[TaskEvidence]] = {}
    for task in leaves:
        module = task["params"].get("module")
        key = module if isinstance(module, str) else "unassigned"
        groups.setdefault(key, []).append(task)
    results = {
        module: _check_month_evidence(tasks, empty_month_neighbor_threshold)
        for module, tasks in groups.items()
    }
    return CheckResult(
        "empty_months",
        bool(results) and all(result.passed for result in results.values()),
        {
            "modules": {module: result.details for module, result in results.items()},
            "flagged_months": [
                f"{module}:{month}"
                for module, result in results.items()
                for month in cast(list[str], result.details["flagged_months"])
            ],
            "missing_evidence_task_ids": [
                task_id
                for result in results.values()
                for task_id in cast(
                    list[int], result.details["missing_evidence_task_ids"]
                )
            ],
            "neighbor_threshold": empty_month_neighbor_threshold,
            "applicable": any("from" in task["params"] for task in leaves),
        },
    )


def _check_month_evidence(
    leaves: list[TaskEvidence], empty_month_neighbor_threshold: int
) -> CheckResult:
    months: Counter[str] = Counter()
    covered_days: dict[str, set[int]] = {}
    missing_months = []
    for task in leaves:
        params = task["params"]
        if (
            task.get("kind") == "detail"
            or "from" not in params
            or "to" not in params
            or task["status"] != "done"
        ):
            continue
        try:
            start, end = (
                date.fromisoformat(params["from"]),
                date.fromisoformat(params["to"]),
            )
        except (TypeError, ValueError):
            continue
        counts = task.get("month_counts")
        if counts is None and task["saved_count"] == 0:
            counts = {}
        if (
            counts is None
            and start.isoformat()[:7] == end.isoformat()[:7]
            and task["saved_count"] is not None
        ):
            counts = {start.isoformat()[:7]: task["saved_count"]}
        if counts is None:
            missing_months.append(task["task_id"])
            continue
        month = start.replace(day=1)
        expected_months = set()
        while month <= end:
            key = month.isoformat()[:7]
            expected_months.add(key)
            last = monthrange(month.year, month.month)[1]
            first_day = start.day if month == start.replace(day=1) else 1
            last_day = end.day if month == end.replace(day=1) else last
            covered_days.setdefault(key, set()).update(range(first_day, last_day + 1))
            if month.year == 9999 and month.month == 12:
                break
            month = (month.replace(day=28) + timedelta(days=4)).replace(day=1)
        if (
            not set(counts) <= expected_months
            or any(type(n) is not int or n < 0 for n in counts.values())
            or sum(counts.values()) != task["saved_count"]
        ):
            missing_months.append(task["task_id"])
            continue
        months.update(dict.fromkeys(expected_months, 0))
        months.update(counts)
    ordered = sorted(months)
    complete_months = {
        key
        for key, days in covered_days.items()
        if len(days) == monthrange(int(key[:4]), int(key[5:]))[1]
    }
    month_numbers = {key: int(key[:4]) * 12 + int(key[5:]) for key in ordered}
    flagged = [
        month
        for index, month in enumerate(ordered[1:-1], 1)
        if months[month] == 0
        and month in complete_months
        and month_numbers[month] - month_numbers[ordered[index - 1]] == 1
        and month_numbers[ordered[index + 1]] - month_numbers[month] == 1
        and (months[ordered[index - 1]] + months[ordered[index + 1]]) / 2
        >= empty_month_neighbor_threshold
    ]
    return CheckResult(
        "empty_months",
        not flagged and not missing_months and bool(leaves),
        {
            "flagged_months": [month for month in flagged],
            "missing_evidence_task_ids": [task_id for task_id in missing_months],
            "month_counts": dict(months),
            "neighbor_threshold": empty_month_neighbor_threshold,
            "applicable": any("from" in task["params"] for task in leaves),
        },
    )


def run_tier1(
    connection: Connection,
    source_id: str,
    *,
    empty_month_neighbor_threshold: int = DEFAULT_EMPTY_MONTH_NEIGHBOR_THRESHOLD,
) -> list[CheckResult]:
    """Persist the applicable verdicts and complete eligible sources in one transaction."""
    with connection.transaction(), connection.cursor(row_factory=dict_row) as cursor:
        source = cursor.execute(
            "SELECT * FROM sources WHERE source_id = %s FOR NO KEY UPDATE", (source_id,)
        ).fetchone()
        if source is None:
            raise ValueError(f"Unknown source: {source_id}")
        tasks = cursor.execute(
            "SELECT task_id, parent_task_id, kind, params, status, expected_count, saved_count, month_counts, reconciliation, "
            "scope, outcome, last_error, stopped_by_task_id "
            "FROM tasks WHERE source_id = %s ORDER BY task_id",
            (source_id,),
        ).fetchall()
        module_bounds = None
        empty_modules: set[str] = set()
        modules = source["config"].get("modules")
        if source["platform"] in {"accela", "energov", "opengov"} and isinstance(
            modules, (dict, list)
        ):
            earliest = source["config"].get("module_earliest", {})
            module_bounds = {
                module: date.fromisoformat(earliest[module])
                if module in earliest
                else source["date_from"]
                for module in modules
                if isinstance(module, str)
            }
            totals = source["config"].get("module_reported_total", {})
            cutoff = load_settings().backfill_as_of.isoformat()
            if (
                isinstance(totals, dict)
                and source["config"].get("module_counts_as_of") == cutoff
            ):
                empty_modules = {
                    module
                    for module in module_bounds
                    if type(totals.get(module)) is int and totals[module] == 0
                }
        review = source["config"].get("bulk_review", {})
        gap = review.get("history_gap") if isinstance(review, dict) else None
        limited_bulk = (
            source["platform"] == "bulk_file" and isinstance(gap, str) and gap.strip()
        )
        reconciliation_plan = None
        legacy_snapshot = None
        if source["platform"] in COUNTED_PLATFORMS:
            snapshot = Source(**source)
            cutoff_date = load_settings().backfill_as_of
            reconciliation_plan = plan_counted_source(
                snapshot, snapshot.host, cutoff=cutoff_date
            )
            legacy_snapshot = legacy_arcgis_snapshot(snapshot, cutoff_date)
        results = evaluate_checks(
            cast(list[TaskEvidence], tasks),
            source["date_from"],
            source["date_to"],
            module_bounds=module_bounds,
            empty_modules=empty_modules,
            snapshot_config=source["config"] if limited_bulk else None,
            reconciliation_plan=reconciliation_plan,
            legacy_snapshot=legacy_snapshot,
            empty_month_neighbor_threshold=empty_month_neighbor_threshold,
        )
        for result in results:
            row = cursor.execute(
                "INSERT INTO completeness_checks (source_id, check_name, passed, details, checked_at) "
                "VALUES (%s, %s, %s, %s, statement_timestamp()) RETURNING check_id",
                (source_id, result.name, result.passed, Jsonb(result.details)),
            ).fetchone()
            assert row is not None
        if source["issuer_id"] is None:
            return results
        if source["status"] in {"active", "done"}:
            passed = all(result.passed for result in results)
            cursor.execute(
                "UPDATE sources SET status = %s::source_status WHERE source_id = %s",
                ("done" if passed else "active", source_id),
            )
        elif source["status"] not in {"broken", "gone"} or not any(
            result.name == "task_states" and result.details["missing_items"]
            for result in results
        ):
            return results
        refresh_cells(connection, source_id)
        return results


def refresh_cells(connection: Connection, source_id: str) -> None:
    """Combine completed coverage and item gaps from drained sources under cell locks."""
    with connection.transaction(), connection.cursor(row_factory=dict_row) as cursor:
        cells = cursor.execute(
            "SELECT c.* FROM cells c JOIN source_cells sc USING (issuer_id, permit_type) "
            "WHERE sc.source_id = %s AND c.retired_at IS NULL "
            "ORDER BY c.issuer_id, c.permit_type FOR UPDATE OF c",
            (source_id,),
        ).fetchall()
        # Read after acquiring cell locks so a concurrent finisher's commit is visible.
        contributions = cursor.execute(
            "SELECT sc.issuer_id, sc.permit_type, s.source_id, s.date_from, s.date_to, "
            "CASE WHEN s.platform='bulk_file' THEN nullif(btrim(s.config #>> '{bulk_review,history_gap}'),'') END AS history_gap "
            "FROM source_cells sc JOIN sources s USING (source_id) "
            "JOIN source_cells affected ON (affected.issuer_id, affected.permit_type) = (sc.issuer_id, sc.permit_type) "
            "WHERE affected.source_id = %s AND s.status = 'done' "
            "AND ((s.date_from IS NOT NULL AND s.date_from <= s.date_to) OR "
            "(s.platform='bulk_file' AND nullif(btrim(s.config #>> '{bulk_review,history_gap}'),'') IS NOT NULL)) "
            "ORDER BY sc.issuer_id, sc.permit_type, s.date_from, s.date_to, s.source_id",
            (source_id,),
        ).fetchall()
        groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for row in contributions:
            groups.setdefault((row["issuer_id"], row["permit_type"]), []).append(row)
        gaps_by_cell: dict[tuple[str, str], dict[str, Any]] = {}
        blocked_cells = set()
        for row in cursor.execute(
            "SELECT sc.issuer_id, sc.permit_type, s.source_id, s.status, latest.missing_items "
            "FROM source_cells affected JOIN source_cells sc USING (issuer_id, permit_type) "
            "JOIN sources s ON s.source_id=sc.source_id "
            "LEFT JOIN LATERAL (SELECT details->'missing_items' AS missing_items FROM completeness_checks "
            " WHERE source_id=s.source_id AND check_name='task_states' ORDER BY check_id DESC LIMIT 1) "
            " latest ON true "
            "WHERE affected.source_id=%s AND (s.status='blocked' OR (s.status IN ('active','done','broken','gone') "
            "AND jsonb_array_length(latest.missing_items)>0 AND NOT EXISTS "
            "(SELECT 1 FROM tasks WHERE source_id=s.source_id AND status IN ('ready','running')))) "
            "ORDER BY s.source_id",
            (source_id,),
        ):
            key = (row["issuer_id"], row["permit_type"])
            if row["status"] == "blocked":
                blocked_cells.add(key)
            else:
                gaps_by_cell.setdefault(key, {})[row["source_id"]] = row[
                    "missing_items"
                ]
        for cell in cells:
            evidence = cell["evidence"]
            owned = "tier1" in evidence
            key = (cell["issuer_id"], cell["permit_type"])
            missing = gaps_by_cell.get(key, {})
            if (
                cell["status"] in {"received", "not_public", "not_applicable"}
                or cell["status"] == "blocked"
                and key in blocked_cells
                and missing
                or cell["status"] == "covered"
                and not owned
                and not missing
            ):
                continue
            rows = groups.get(key, [])
            if not rows and not owned and not missing:
                continue
            ranges: list[tuple[date, date]] = []
            for row in rows:
                start, end = row["date_from"], row["date_to"]
                if start is None or end is None:
                    continue
                if ranges and (start - ranges[-1][1]).days <= 1:
                    ranges[-1] = (ranges[-1][0], max(end, ranges[-1][1]))
                else:
                    ranges.append((start, end))
            evidence["tier1"] = {
                "source_ids": [row["source_id"] for row in rows],
                "covered_ranges": [
                    [start.isoformat(), end.isoformat()] for start, end in ranges
                ],
            }
            gaps = list(
                dict.fromkeys(row["history_gap"] for row in rows if row["history_gap"])
            )
            if gaps:
                evidence["tier1"]["history_gaps"] = gaps
            if missing:
                evidence["tier1"]["missing_items"] = missing
                gaps.append(
                    "Some items could not be collected. See tier1.missing_items."
                )
            single_range = len(ranges) == 1
            is_covered = single_range and not gaps
            reason = None
            if gaps:
                reason = " ".join(gaps)
            elif not is_covered:
                reason = (
                    "Tier 1 sources leave coverage gaps"
                    if ranges
                    else "No completed source provides reviewed coverage"
                )
            cursor.execute(
                "UPDATE cells SET status = %s::cell_status, covered_from = %s, covered_to = %s, "
                "reason = %s, evidence = %s, updated_at = now() WHERE issuer_id = %s AND permit_type = %s",
                (
                    "covered" if is_covered else "partial",
                    ranges[0][0] if single_range else None,
                    ranges[0][1] if single_range else None,
                    reason,
                    Jsonb(evidence),
                    cell["issuer_id"],
                    cell["permit_type"],
                ),
            )
