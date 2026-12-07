"""Offline smoke-gate regressions. No staging connection or portal traffic."""

import json
import os
import subprocess
import sys
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import httpx
import pytest
import test_vendor_live as smoke

from permits.core.models import Outcome, Result
from permits.core.platforms import VendorPlatform, load_platforms
from permits.core.smoke_receipt import SmokeReceipt, validate_receipts
from permits.db.queue import Queue
from permits.fetch.errors import BrowserRequired, HostBusyError, RateLimitedError


def env_ids(*values):
    return {
        f"PERMITS_LIVE_ACCELA_TASK_{index}": value
        for index, value in enumerate(values, 1)
    }


@pytest.mark.parametrize(
    "environ",
    [
        env_ids("1"),
        env_ids("1", "2", ""),
        env_ids("1", "1", "3"),
        env_ids("1", "0", "3"),
        env_ids("1", "-2", "3"),
        env_ids("1", "1.5", "3"),
    ],
)
def test_incomplete_invalid_or_repeated_ids_fail(environ):
    with pytest.raises(AssertionError):
        smoke._task_ids("accela", environ)


def test_three_valid_ids_are_kept_in_slot_order():
    assert smoke._task_ids("accela", env_ids("31", "8", "2")) == [31, 8, 2]


@pytest.mark.parametrize(
    "platform,left,right",
    [
        (
            "accela",
            {"url": "https://aca-prod.accela.com/Agency/Default.aspx"},
            {"url": "https://aca.accela.com/AGENCY/Cap/CapHome.aspx"},
        ),
        (
            "opengov",
            {"url": "https://town.viewpointcloud.com/"},
            {"url": "https://town.portal.opengov.com/"},
        ),
        (
            "energov",
            {
                "url": "https://city-energovweb.tylerhost.net/apps/selfservice/",
                "tenant_headers": {"Tyler-TenantUrl": "City"},
            },
            {
                "url": "https://city-energovpub.tylerhost.net/apps/selfservice/",
                "tenant_headers": {"Tyler-TenantUrl": "city"},
            },
        ),
    ],
)
def test_known_host_aliases_do_not_count_as_distinct_portals(platform, left, right):
    assert smoke._portal_identity(platform, left) == smoke._portal_identity(
        platform, right
    )


@pytest.mark.parametrize(
    "url",
    [
        "https://city.workflow.opengov.com/",
        "https://employee.city.workflow.opengov.com/",
        "https://staff.city.portal.opengov.com/",
        "https://admin.opengov.com/",
    ],
)
def test_opengov_employee_or_unrecognized_hosts_are_not_public_portals(url):
    with pytest.raises((AssertionError, pytest.fail.Exception)):
        smoke._portal_identity("opengov", {"url": url})


def test_selection_rejects_same_source_and_wrong_vendor(make_task):
    tasks = [
        make_task(
            "accela",
            {"url": f"https://aca-prod.accela.com/AGENCY{identity}/"},
            kind="window",
        )
        for identity in (1, 2, 3)
    ]
    tasks = [replace(task, task_id=identity) for identity, task in enumerate(tasks, 1)]
    with pytest.raises(AssertionError, match="distinct registered sources"):
        smoke._validate_selection("accela", [1, 2, 3], tasks)
    distinct = [
        replace(task, source=replace(task.source, source_id=f"source{index}"))
        for index, task in enumerate(tasks, 1)
    ]
    smoke._validate_selection("accela", [1, 2, 3], distinct)
    with pytest.raises(AssertionError, match="requested vendor"):
        smoke._validate_selection("energov", [1, 2, 3], distinct)


@pytest.fixture
def archived_window(make_task, open_portal):
    task = make_task(
        "energov",
        {
            "url": "https://synthetic.example.gov/",
            "tenant_headers": {"Tyler-TenantUrl": "City"},
        },
        kind="window",
        params={"from": "2020-01-01", "to": "2020-01-31", "module": "permit"},
        host="synthetic.example.gov",
    )
    payload = json.dumps(
        {"total": 2, "records": ["SYNTHETIC-1", "SYNTHETIC-2"]}
    ).encode()
    with open_portal(
        task,
        lambda _: httpx.Response(
            200, content=payload, headers={"Content-Type": "application/json"}
        ),
    ) as (fetch, _, staging, _):
        fetch.get(
            "https://synthetic.example.gov/window",
            expected_content_type="application/json",
        )
        record = staging.insert.call_args.args[0]
    task = replace(
        task,
        status="done",
        saved_count=2,
        expected_count=2,
        month_counts={"2020-01": 2},
    )

    def run(work, fetcher):
        value = json.load(fetcher.get("https://synthetic.example.gov/window").body)
        return Result(
            Outcome.DONE,
            saved_count=len(value["records"]),
            expected_count=value["total"],
            month_counts={"2020-01": len(value["records"])},
        )

    return (
        task,
        SimpleNamespace(version=record.connector_version, run=run),
        record,
        payload,
    )


def test_completed_window_evidence_replays_repeatedly_without_new_portal_requests(
    archived_window,
):
    task, connector, record, payload = archived_window
    for _ in range(2):
        read = Mock(return_value=payload)
        evidence = smoke._verify_archived_window(task, connector, [record], read)
        assert evidence.get("portal_identity") == ("synthetic.example.gov", "city")
        assert evidence["saved_count"] == evidence["expected_count"] == 2
        assert evidence["fetch_ids"] == [str(record.fetch_id)]
        read.assert_called_once_with(record.sha256)


@pytest.fixture
def fresh_receipt(archived_window):
    task, connector, record, payload = archived_window
    evidence = smoke._verify_archived_window(
        task, connector, [record], lambda _: payload
    )
    return json.loads(
        json.dumps(
            {
                "platform": task.source.platform,
                "mode": "fresh_live",
                "fresh_live_acceptance": True,
                **evidence,
            }
        )
    )


@pytest.mark.parametrize(
    "change",
    [
        {"mode": "archive_recheck"},
        {"fresh_live_acceptance": False},
        {"fresh_live_acceptance": "true"},
        {"window_task_id": True},
        {"source_id": ""},
        {"portal_identity": []},
        {"portal_identity": ["synthetic.example.gov", "CITY"]},
        {"portal_identity": ["synthetic.example.gov", ""]},
        {"platform": "opengov", "portal_identity": ["opengov", ""]},
        {"platform": "opengov", "portal_identity": ["other", "city"]},
        {"saved_count": 0, "expected_count": 0},
        {"expected_count": 1},
        {"archived_connector_versions": ["previous-version"]},
        {"window": {"to": "2020-01-01"}},
        {"window": {"from": "2020-01-02", "to": "2020-01-01"}},
        {"window": {"from": 0, "to": 0}},
        {"fetch_ids": []},
        {"fetch_ids": ["invalid"]},
        {"latest_fetch_at": "2020-01-01T00:00:00"},
        {"latest_fetch_at": 0},
        {"pending_detail_specs": -1},
    ],
)
def test_rejects_malformed_fresh_receipt(fresh_receipt, change):
    with pytest.raises(ValueError):
        SmokeReceipt.model_validate(fresh_receipt | change)


def test_new_vendor_can_record_a_portal_on_its_own_domain(fresh_receipt):
    platform = "new_vendor"
    identity = smoke._portal_identity(platform, {"url": "https://agency.example.gov"})
    receipt = SmokeReceipt.model_validate(
        fresh_receipt | {"platform": platform, "portal_identity": identity}
    )
    assert receipt.portal_identity == ("agency.example.gov", "")
    validate_receipts(platform, [receipt])


@pytest.mark.parametrize(
    "repeated", ["source_id", "portal_identity", "window_task_id", "fetch_ids"]
)
def test_receipts_must_identify_distinct_portals_tasks_and_fetches(
    fresh_receipt, repeated
):
    second = fresh_receipt | {
        "source_id": "another-source",
        "portal_identity": ["another.example.gov", "county"],
        "window_task_id": fresh_receipt["window_task_id"] + 1,
        "fetch_ids": [str(uuid4())],
    }
    first = SmokeReceipt.model_validate(fresh_receipt)
    validate_receipts(first.platform, [first, SmokeReceipt.model_validate(second)])
    with pytest.raises(ValueError, match="distinct|duplicate"):
        validate_receipts(
            first.platform,
            [
                first,
                SmokeReceipt.model_validate(
                    second | {repeated: fresh_receipt[repeated]}
                ),
            ],
        )


@pytest.mark.parametrize(
    "change",
    [
        {"saved_count": 0, "expected_count": 0},
        {"saved_count": 1, "expected_count": 1},
        {"saved_count": 2, "expected_count": 3},
    ],
)
def test_zero_or_false_persisted_counts_do_not_pass(archived_window, change):
    task, connector, record, payload = archived_window
    with pytest.raises(AssertionError):
        smoke._verify_archived_window(
            replace(task, **change), connector, [record], lambda _: payload
        )


@pytest.mark.parametrize(
    "change",
    [
        {"task_id": 999},
        {"s3_key": "raw/wrong"},
        {"bytes": 1},
    ],
)
def test_misidentified_missing_or_wrong_size_archive_cannot_pass(
    archived_window, change
):
    task, connector, record, payload = archived_window
    with pytest.raises(AssertionError):
        smoke._verify_archived_window(
            task, connector, [replace(record, **change)], lambda _: payload
        )


def test_archive_checksum_reader_failure_is_not_ignored(archived_window):
    task, connector, record, _ = archived_window

    def corrupt(_):
        raise ValueError("Archived object does not match SHA-256")

    with pytest.raises(ValueError, match="SHA-256"):
        smoke._verify_archived_window(task, connector, [record], corrupt)


def test_claimed_smoke_uses_worker_heartbeat_and_normal_completion(
    make_task, monkeypatch
):
    from permits.worker import runtime

    task = make_task("energov", {}, kind="window")
    queue = Mock(spec=Queue)
    queue.heartbeat.return_value = True
    queue.finish.return_value = True
    waits = []

    def wait(futures, timeout=None):
        waits.append(timeout)
        return SimpleNamespace(done=set() if len(waits) == 1 else set(futures))

    monkeypatch.setattr(runtime, "wait", wait)
    connector = SimpleNamespace(
        version="synthetic",
        run=lambda task, fetch: Result(Outcome.DONE, saved_count=1, expected_count=1),
    )
    smoke._run_claimed(queue, task, connector, lambda *args: nullcontext(object()))
    queue.heartbeat.assert_called_once_with(task)
    assert queue.finish.call_args.args[1].outcome is Outcome.DONE


@pytest.mark.parametrize(
    "error",
    [
        RateLimitedError("HTTP429", 60),
        HostBusyError(datetime(2020, 1, 1, tzinfo=UTC)),
        BrowserRequired("JavaScript required"),
    ],
)
def test_retry_postpone_and_browser_handoff_keep_worker_contracts(make_task, error):
    task = make_task("energov", {}, kind="window")
    queue = Mock(spec=Queue)
    queue.finish.return_value = queue.postpone.return_value = (
        queue.move_to_browser.return_value
    ) = True
    connector = SimpleNamespace(version="synthetic", run=Mock(side_effect=error))
    smoke._run_claimed(queue, task, connector, lambda *args: nullcontext(object()))
    if isinstance(error, RateLimitedError):
        result = queue.finish.call_args.args[1]
        assert result.outcome is Outcome.RETRY and result.retry_after_s == 60
    elif isinstance(error, HostBusyError):
        queue.postpone.assert_called_once_with(task, until=error.send_at)
        queue.finish.assert_not_called()
    else:
        queue.move_to_browser.assert_called_once_with(task)
        queue.finish.assert_not_called()


def test_lost_lease_is_not_finished(make_task, monkeypatch):
    task = make_task("energov", {}, kind="window")
    queue = Mock(spec=Queue)
    monkeypatch.setattr(smoke, "_wait_for_task", lambda *args: False)
    connector = SimpleNamespace(
        version="synthetic", run=lambda task, fetch: Result(Outcome.DONE)
    )
    with pytest.raises(AssertionError, match="lost its lease"):
        smoke._run_claimed(queue, task, connector, lambda *args: nullcontext(object()))
    queue.finish.assert_not_called()


def test_explicit_live_selection_without_ids_fails_without_staging_access():
    environment = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("PERMITS_LIVE_") and key.casefold() != "permits_env"
    }
    environment["PERMITS_ENV"] = "local"
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-m",
            "live",
            str(Path(smoke.__file__)),
            "-k",
            "accela",
        ],
        env=environment,
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 1
    assert "3 failed" in result.stdout
    assert "PERMITS_ENV=staging" in result.stdout
    assert "skipped" not in result.stdout


def test_default_marker_deselects_live_vendor_gate():
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", str(Path(smoke.__file__))],
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 5
    entries = load_platforms(
        Path(smoke.__file__).resolve().parents[2] / "config/platforms.yaml"
    )
    vendors = sum(isinstance(entry, VendorPlatform) for entry in entries.values())
    assert f"{3 * vendors} deselected" in result.stdout


def test_no_ids_requests_automatic_staging_selection():
    assert smoke._task_ids("accela", {}) is None


def test_public_tenant_names_are_not_guessed_employee_hosts():
    assert smoke._portal_identity(
        "opengov", {"url": "https://admin.portal.opengov.com/"}
    ) == ("opengov", "admin")
    assert smoke._portal_identity(
        "opengov", {"url": "https://employee.viewpointcloud.com/"}
    ) == ("opengov", "employee")


def test_automatic_selection_is_cached_and_collapses_aliases():
    db = Mock()
    db.execute.return_value.fetchall.return_value = [
        (1, "town", {"url": "https://town.viewpointcloud.com/"}),
        (2, "alias", {"url": "https://town.portal.opengov.com/"}),
        (3, "town", {"url": "https://town.viewpointcloud.com/"}),
        (4, "other", {"url": "https://other.portal.opengov.com/"}),
        (5, "third", {"url": "https://third.viewpointcloud.com/"}),
    ]
    cache = {}
    assert smoke._select_windows(db, "opengov", None, cache) == [[1, 3], [4], [5]]
    db.execute.return_value.fetchall.return_value = []
    assert smoke._select_windows(db, "opengov", None, cache) == [[1, 3], [4], [5]]
    assert db.execute.call_count == 1


def test_automatic_selection_fails_when_three_distinct_portals_are_unavailable():
    db = Mock()
    db.execute.return_value.fetchall.return_value = [
        (1, "town", {"url": "https://town.viewpointcloud.com/"})
    ]
    with pytest.raises(AssertionError, match="three distinct eligible"):
        smoke._select_windows(db, "opengov", None, {})


def test_older_archive_cannot_satisfy_current_version_staging_gate(archived_window):
    task, connector, record, payload = archived_window
    record = replace(record, connector_version="earlier-recording")
    with pytest.raises(AssertionError, match="current connector version"):
        smoke._verify_archived_window(task, connector, [record], lambda _: payload)


def test_present_but_empty_id_override_does_not_silently_enable_automatic_selection():
    with pytest.raises(AssertionError, match="all three"):
        smoke._task_ids("accela", env_ids(""))


def test_fresh_claim_cannot_replay_an_earlier_success_instead_of_its_own_bytes(
    archived_window,
):
    task, connector, earlier, payload = archived_window
    newer_payload = json.dumps({"total": 1, "records": ["SYNTHETIC-NEW"]}).encode()
    current = replace(
        earlier,
        fetch_id=uuid4(),
        fetched_at=earlier.fetched_at + timedelta(seconds=1),
        sha256=sha256(newer_payload).hexdigest(),
        bytes=len(newer_payload),
    )
    current = replace(current, s3_key=smoke.raw_key(current.sha256))
    bodies = {earlier.sha256: payload, current.sha256: newer_payload}
    assert (
        smoke._verify_archived_window(
            task, connector, [earlier, current], bodies.__getitem__
        )["saved_count"]
        == 2
    )
    selected = smoke._claim_records([earlier, current], {current.fetch_id})
    assert selected == [current]
    with pytest.raises(AssertionError, match="Archived count"):
        smoke._verify_archived_window(task, connector, selected, bodies.__getitem__)


def test_missing_durable_fresh_claim_row_fails():
    with pytest.raises(AssertionError, match="durable ledger"):
        smoke._claim_records([], {uuid4()})


def test_staging_tracks_ids_only_after_a_successful_durable_insert(
    archived_window, monkeypatch
):
    _, _, record, _ = archived_window

    def insert(self, row, *, file_format=None):
        if row.fetch_id != record.fetch_id:
            raise RuntimeError("Staging write failed")

    monkeypatch.setattr(smoke.Staging, "insert", insert)
    staging = smoke.SmokeStaging(Mock())
    staging.insert(record)
    assert staging.fetch_ids == {record.fetch_id}
    with pytest.raises(RuntimeError, match="write failed"):
        staging.insert(replace(record, fetch_id=uuid4()))
    assert staging.fetch_ids == {record.fetch_id}
    staging.fetch_ids.clear()
    assert not staging.fetch_ids
