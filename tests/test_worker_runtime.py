from contextlib import nullcontext
from datetime import UTC, datetime
from threading import Event
from unittest.mock import Mock

import pytest
from prometheus_client import REGISTRY
from structlog.testing import capture_logs

from permits.core.models import Outcome, Result, Task
from permits.db.queue import Queue
from permits.fetch.errors import (
    BlockedError,
    BrowserRequired,
    GoneError,
    HostBusyError,
    RateLimitedError,
    ShapeError,
)
from permits.worker.runtime import run_worker


@pytest.fixture
def worker():
    task = Mock(spec=Task, task_id=17, worker_id="worker-A", lane="discovery")
    task.source = Mock(platform="mock")
    queue = Mock(spec=Queue)
    stopping = Event()

    def claim(*, lane, worker_id):
        stopping.set()
        return task

    queue.claim.side_effect = claim
    connector = Mock(version="1")
    return task, queue, stopping, connector


def dispatch(worker):
    task, queue, stopping, connector = worker
    run_worker(
        task.lane,
        task.worker_id,
        queue,
        {"mock": connector},
        lambda _task, _version, lost: nullcontext(lost),
        stopping,
    )
    queue.claim.assert_called_once_with(lane=task.lane, worker_id=task.worker_id)


def test_javascript_handoff_keeps_claim_unfinished(worker):
    task, queue, _, connector = worker
    connector.run.side_effect = BrowserRequired("Search controls require JavaScript")
    dispatch(worker)
    queue.move_to_browser.assert_called_once_with(task)
    queue.finish.assert_not_called()
    queue.postpone.assert_not_called()


@pytest.mark.parametrize(
    ("error", "outcome", "delay"),
    [
        (RateLimitedError("429", 37), Outcome.RETRY, 37),
        (BlockedError("login"), Outcome.BLOCKED, None),
        (GoneError("404"), Outcome.GONE, None),
        (ShapeError("invalid export"), Outcome.BROKEN, None),
        (ValueError("connector bug"), Outcome.RETRY, None),
    ],
)
def test_classified_errors_finish_active_claim(worker, error, outcome, delay):
    task, queue, _, connector = worker
    connector.run.side_effect = error
    with capture_logs() as logs:
        dispatch(worker)
    queue.finish.assert_called_once()
    owned, result = queue.finish.call_args.args
    assert owned is task
    assert (result.outcome, result.retry_after_s) == (outcome, delay)
    assert str(error) in result.note
    if isinstance(error, ValueError):
        assert any(log["event"] == "connector_crash" for log in logs)


def test_busy_host_refunds_claim(worker):
    task, queue, _, connector = worker
    until = datetime.now(UTC)
    connector.run.side_effect = HostBusyError(until)
    dispatch(worker)
    queue.postpone.assert_called_once_with(task, until=until)
    queue.finish.assert_not_called()


@pytest.mark.parametrize("owns_lease", [False, True])
def test_heartbeat_during_drain(worker, monkeypatch, owns_lease):
    task, queue, _, connector = worker
    heartbeat = Event()
    saw_cancellation = Event()

    def renew(claim):
        assert claim is task
        heartbeat.set()
        return owns_lease

    def run(claim, lost):
        assert claim is task
        assert heartbeat.wait(5)
        if not owns_lease:
            assert lost.wait(5)
            saw_cancellation.set()
        return Result(Outcome.DONE)

    queue.heartbeat.side_effect = renew
    connector.run.side_effect = run
    monkeypatch.setattr("permits.worker.runtime._HEARTBEAT_SECONDS", 0.005)
    dispatch(worker)
    if owns_lease:
        queue.finish.assert_called_once_with(task, Result(Outcome.DONE))
    else:
        assert saw_cancellation.is_set()
        queue.finish.assert_not_called()
        queue.postpone.assert_not_called()


def test_reaped_claim_never_counts_as_completed(worker):
    task, queue, _, connector = worker
    queue.finish.return_value = False
    connector.run.return_value = Result(Outcome.DONE)
    labels = {"lane": task.lane, "outcome": "done"}
    metric = "permits_worker_outcomes_total"
    before = REGISTRY.get_sample_value(metric, labels)
    with capture_logs() as logs:
        dispatch(worker)
    assert REGISTRY.get_sample_value(metric, labels) == before
    assert [entry["event"] for entry in logs] == ["lease_lost"]
