"""Exercise command validation and recovery selection without external services."""

from datetime import date
from unittest.mock import MagicMock

import pytest
from typer.testing import CliRunner

from permits.cli import app
from permits.cli.recovery import reopen_ids
from permits.db.hosts import Hosts


def task(task_id, status, params, parent=None):
    return {
        "task_id": task_id,
        "status": status,
        "params": params,
        "parent_task_id": parent,
    }


def test_reopen_preserves_split_tree_and_inherits_parent_window():
    tasks = [
        task(1, "split", {"from": "2020-01-01", "to": "2020-02-29"}),
        task(2, "done", {"from": "2020-01-01", "to": "2020-01-31"}, 1),
        task(3, "done", {"id": "permit"}, 2),
        task(4, "dead", {"from": "2020-02-01", "to": "2020-02-29"}, 1),
        task(5, "running", {"from": "2020-01-01", "to": "2020-01-31"}),
        task(6, "ready", {"from": "2020-01-01", "to": "2020-01-31"}),
        task(7, "blocked", {"from": "2020-02-15", "to": "2020-02-15"}, 1),
    ]
    assert reopen_ids(tasks, date(2020, 1, 31), date(2020, 1, 31)) == [2, 3]
    assert reopen_ids(tasks, None, None) == [2, 3, 4, 7]
    tasks[1]["status"] = tasks[2]["status"] = "ready"
    assert reopen_ids(tasks, date(2020, 1, 31), date(2020, 1, 31)) == []


def test_range_reopen_refuses_undated_work_instead_of_guessing():
    with pytest.raises(ValueError, match="Undated tasks require --all"):
        reopen_ids([task(1, "done", {})], date(2020, 1, 1), date(2020, 1, 31))


def test_range_reopen_refuses_unknown_cross_source_parent():
    with pytest.raises(ValueError, match="Undated tasks require --all"):
        reopen_ids(
            [task(1, "done", {}, parent=999)], date(2020, 1, 1), date(2020, 1, 31)
        )


@pytest.mark.parametrize(
    "args",
    [
        ["tasks", "retry", "--source", "city"],
        ["tasks", "retry"],
        ["tasks", "retry", "1", "--source", "city", "--outcome", "broken"],
        ["tasks", "reopen", "--source", "city"],
        ["tasks", "reopen", "--source", "city", "--from", "2020-01-01"],
        [
            "tasks",
            "reopen",
            "--source",
            "city",
            "--from",
            "2020-02-01",
            "--to",
            "2020-01-01",
        ],
        ["tasks", "reopen", "--source", "city", "--all", "--from", "2020-01-01"],
        ["hosts", "pause", "example.test", "--hours", "0"],
        ["hosts", "set-rate", "example.test", "--min-interval-ms", "0"],
        ["fetches", "--limit", "0"],
    ],
)
def test_invalid_cli_selection_does_not_connect(args, monkeypatch):
    monkeypatch.setattr(
        "psycopg.connect", lambda *a, **kw: pytest.fail("Unexpected DB use")
    )
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 2, result.output


@pytest.mark.parametrize(
    "args", [["--help"], ["tasks", "reopen", "--help"], ["fetches", "--help"]]
)
def test_cli_help_includes_operations_commands(args):
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 0, result.output


@pytest.mark.parametrize(
    "host",
    [
        "https://example.test",
        "example.test/path",
        "user@example.test",
        "example.test:443",
        "bad host",
        "",
    ],
)
def test_host_controls_reject_non_host_input(host):
    db = MagicMock()
    with pytest.raises(ValueError, match="hostname"):
        Hosts(db).pause(host, hours=None, reason=None)
    db.execute.assert_not_called()
