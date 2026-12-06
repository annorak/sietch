from dataclasses import replace
from datetime import date, timedelta
from unittest.mock import Mock

import pytest

from permits.connectors.window import Window, run_window
from permits.core.models import Outcome


@pytest.mark.parametrize(
    ("start", "end"),
    [
        ("2020-01-01", "2020-01-02"),
        ("2020-02-28", "2020-03-01"),
        ("2019-12-31", "2020-01-31"),
        ("2000-01-01", "2020-12-31"),
    ],
)
def test_split_children_exactly_partition_parent_preserving_task_metadata(
    task, start, end
):
    parent = replace(
        task, params={"from": start, "to": end, "permit_type": "building"}, priority=17
    )
    portal = Mock(max_results=10)
    portal.count.return_value = 11
    result = run_window(parent, Mock(), portal)
    assert result.outcome is Outcome.SPLIT
    left, right = result.next_tasks
    assert left.scope == right.scope == "item"
    first, last = Window.from_params(left.params), Window.from_params(right.params)
    assert first.start == date.fromisoformat(start)
    assert last.end == date.fromisoformat(end)
    assert first.end + timedelta(days=1) == last.start
    assert first.start <= first.end < last.start <= last.end
    assert all(child.params["permit_type"] == "building" for child in result.next_tasks)
    assert all(
        (child.kind, child.lane, child.host, child.priority)
        == (parent.kind, parent.lane, parent.host, 17)
        for child in result.next_tasks
    )
    portal.export.assert_not_called()


def test_single_day_over_cap_is_broken_without_export(task):
    portal = Mock(max_results=10)
    portal.count.return_value = 11
    result = run_window(
        replace(task, params={"from": "2020-01-01", "to": "2020-01-01"}), Mock(), portal
    )
    assert result.outcome is Outcome.BROKEN
    assert result.expected_count == 11
    assert not result.next_tasks
    assert result.note
    portal.export.assert_not_called()


@pytest.mark.parametrize(
    "params",
    [
        {},
        {"from": "2020-01-01", "to": 20200102},
        {"from": "bad", "to": "2020-01-01"},
        {"from": "2020-01-02", "to": "2020-01-01"},
    ],
)
def test_invalid_windows_fail_without_fetching(task, params):
    portal = Mock(max_results=10)
    result = run_window(replace(task, params=params), Mock(), portal)
    assert result.outcome is Outcome.BROKEN
    assert result.note
    portal.count.assert_not_called()


@pytest.mark.parametrize(
    ("count", "saved", "outcome"),
    [
        (0, 0, Outcome.DONE),
        (10, 10, Outcome.DONE),
        (5, 4, Outcome.RETRY),
        (5, 6, Outcome.RETRY),
    ],
)
def test_completion_requires_exact_count(task, count, saved, outcome):
    portal = Mock(max_results=10)
    portal.count.return_value = count
    portal.export.return_value = {"2020-01": saved}
    result = run_window(task, Mock(), portal)
    assert result.outcome is outcome
    assert result.expected_count == count
    assert result.saved_count == saved


def test_negative_count_is_broken_without_export(task):
    portal = Mock(max_results=10)
    portal.count.return_value = -1
    result = run_window(task, Mock(), portal)
    assert result.outcome is Outcome.BROKEN
    assert result.note
    portal.export.assert_not_called()
