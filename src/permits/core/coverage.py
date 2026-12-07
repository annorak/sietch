"""Root slices shared by counted portal planners and their completeness checks."""

from datetime import date

from permits.core.models import Params, Source, TaskSpec


def legacy_arcgis_snapshot(source: Source, cutoff: date) -> Params | None:
    """Identify the upper-bound snapshot scheduled by ArcGIS v2."""
    if (
        source.platform != "arcgis"
        or source.date_from is not None
        or not source.config.get("date_field")
    ):
        return None
    return {
        "as_of": cutoff.isoformat(),
        "to": min(source.date_to or cutoff, cutoff).isoformat(),
    }


def date_slice_bounds(source: Source, cutoff: date) -> Params | None:
    date_field = source.config.get("date_field")
    if not isinstance(date_field, str) or not date_field or source.date_from is None:
        return None
    if source.date_from > min(source.date_to or cutoff, cutoff):
        return None
    return {
        "date_field": date_field,
        "date_from": source.date_from.isoformat(),
        "as_of": cutoff.isoformat(),
    }


def plan_counted_source(
    source: Source, host: str | None, *, cutoff: date
) -> list[TaskSpec]:
    bounds = date_slice_bounds(source, cutoff)
    if bounds is None:
        return [TaskSpec("snapshot", {"as_of": cutoff.isoformat()}, host=host)]
    end = min(source.date_to or cutoff, cutoff)
    return [
        TaskSpec(
            "window", {"from": bounds["date_from"], "to": end.isoformat()}, host=host
        ),
        TaskSpec("undated", bounds.copy(), host=host, scope="item"),
        TaskSpec("reconcile", bounds, host=host, scope="source"),
    ]
