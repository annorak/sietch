"""Prove one archived nonempty staging window on each of three vendor portals."""

import json
import os
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from functools import partial
from pathlib import Path
from threading import Event
from urllib.parse import unquote, urlsplit
from uuid import uuid4

import psycopg
import pytest
from psycopg.rows import dict_row
from pydantic import TypeAdapter

from permits.checks.tier1 import run_tier1
from permits.cli.fetches import read_fetches
from permits.connectors.registry import build_registry
from permits.core import OPENGOV_PORTAL_SUFFIXES
from permits.core.config import load_settings
from permits.core.models import Outcome, Task
from permits.core.platforms import VendorPlatform, load_platforms
from permits.db.hosts import Hosts
from permits.db.queue import Queue
from permits.fetch.fetcher import open_fetcher
from permits.fetch.replay import ReplayFetcher, read_raw_body
from permits.storage.client import create_s3_client
from permits.storage.raw import RawStore, raw_key
from permits.storage.staging import Staging
from permits.worker.runtime import _dispatch, _finish_task, _wait_for_task


class SmokeStaging(Staging):
    def __init__(self, connection):
        super().__init__(connection)
        self.fetch_ids = set()

    def insert(self, record, *, file_format=None):
        super().insert(record, file_format=file_format)
        self.fetch_ids.add(record.fetch_id)


def _claim_records(records, fetch_ids):
    assert fetch_ids, "Successful smoke claim staged no fetches"
    selected = [record for record in records if record.fetch_id in fetch_ids]
    assert (
        len(selected) == len(fetch_ids)
        and {record.fetch_id for record in selected} == fetch_ids
    ), "Fresh claim fetch IDs are missing from the durable ledger"
    return selected


def _task_ids(platform, environ):
    names = [f"PERMITS_LIVE_{platform.upper()}_TASK_{slot}" for slot in (1, 2, 3)]
    if not any(name in environ for name in names):
        return None
    missing = [name for name in names if not environ.get(name)]
    assert not missing, (
        "Requested vendor smoke requires all three task IDs: " + ", ".join(missing)
    )
    values = [environ[name] for name in names]
    assert all(
        value.isascii() and value.isdecimal() and int(value) > 0 for value in values
    ), "Vendor smoke task IDs must be positive decimal integers"
    ids = [int(value) for value in values]
    assert len(set(ids)) == 3, "Choose three distinct task IDs"
    return ids


def _portal_identity(platform, config):
    assert isinstance(config, dict), "The staging source needs verified portal metadata"
    target = config.get("url") or config.get("base_url") or config.get("entry_url")
    assert isinstance(target, str), "The staging source needs its verified portal URL"
    portal = urlsplit(target)
    assert (
        portal.scheme in {"http", "https"}
        and portal.hostname
        and not portal.username
        and not portal.password
    ), "Choose a verified public portal URL"
    domain = portal.hostname.lower()
    if platform == "accela" and domain in {"aca-prod.accela.com", "aca.accela.com"}:
        agency = unquote(portal.path).strip("/").lower().split("/")[0]
        assert agency, "Hosted Accela sources need an agency path"
        return "accela.com", agency
    if platform == "energov":
        headers = config.get("tenant_headers")
        assert isinstance(headers, dict) and isinstance(
            headers.get("Tyler-TenantUrl"), str
        ), "EnerGov needs verified public tenant headers"
        tenant = headers["Tyler-TenantUrl"].strip().strip("/").casefold()
        assert tenant, "EnerGov tenant URL must be nonempty"
        for ending in ("-energovweb.tylerhost.net", "-energovpub.tylerhost.net"):
            if domain.endswith(ending):
                return "tylerhost.net", domain.removesuffix(ending), tenant
        return domain, tenant
    if platform == "opengov":
        for ending in OPENGOV_PORTAL_SUFFIXES:
            if domain.endswith(ending):
                tenant = domain.removesuffix(ending)
                assert tenant and "." not in tenant, (
                    "Choose a native public OpenGov tenant host with one tenant label"
                )
                return "opengov", tenant
        raise AssertionError("Choose a native public OpenGov tenant host")
    return domain, ""


def _automatic_windows(db, platform):
    rows = db.execute(
        """
        SELECT candidate.task_id, s.source_id, s.config
        FROM sources s
        JOIN LATERAL (
            SELECT t.task_id, t.expected_count, t.params
            FROM tasks t JOIN hosts h USING(host)
            WHERE t.source_id=s.source_id AND t.kind='window'
              AND t.status='ready'
              AND t.attempts<t.max_attempts AND t.next_attempt_at<=now()
              AND NOT h.manual_hold
              AND (h.paused_until IS NULL OR h.paused_until<=now())
              AND h.next_slot_at<=now()+interval '5 seconds'
              AND h.min_interval_ms>=1000
            ORDER BY (coalesce(t.expected_count,0)>0) DESC,
                     t.params->>'to' DESC NULLS LAST, t.task_id
            LIMIT 3
        ) candidate ON true
        WHERE s.platform=%s AND s.status='active'
        ORDER BY (coalesce(candidate.expected_count,0)>0) DESC,
                 s.source_id, candidate.params->>'to' DESC NULLS LAST,
                 candidate.task_id
        LIMIT 300
        """,
        (platform,),
    ).fetchall()
    groups = {}
    identities = {}
    for task_id, source_id, config in rows:
        try:
            identity = _portal_identity(platform, config)
        except (AssertionError, ValueError):
            continue
        if identity not in groups:
            if source_id in identities.values() or len(groups) == 3:
                continue
            groups[identity] = []
            identities[identity] = source_id
        if identities[identity] == source_id:
            groups[identity].append(task_id)
    assert len(groups) == 3, (
        f"Staging needs three distinct eligible {platform} agency portals; found {len(groups)} within the bounded candidate selection"
    )
    return list(groups.values())


def _select_windows(db, platform, requested, cache):
    if requested is not None:
        return [[task_id] for task_id in requested]
    if platform not in cache:
        cache[platform] = _automatic_windows(db, platform)
    return cache[platform]


@pytest.fixture(scope="session")
def vendor_smoke_selection():
    return {}


def _load_task(db, task_id):
    with db.cursor(row_factory=dict_row) as cursor:
        row = cursor.execute(
            "SELECT t.*, to_jsonb(s) AS source FROM tasks t JOIN sources s USING(source_id) WHERE t.task_id=%s",
            (task_id,),
        ).fetchone()
    assert row is not None, f"Task {task_id} does not exist"
    return TypeAdapter(Task).validate_python(row)


def _validate_selection(platform, ids, tasks):
    assert {task.task_id for task in tasks} == set(ids), (
        "All three requested task IDs must exist"
    )
    assert all(
        task.source.platform == platform and task.kind == "window" for task in tasks
    ), "Choose window tasks belonging to the requested vendor"
    assert len({task.source_id for task in tasks}) == 3, (
        "Choose windows on three distinct registered sources"
    )
    assert (
        len({_portal_identity(platform, task.source.config) for task in tasks}) == 3
    ), "Choose three distinct agency portals"


def _run_claimed(queue, task, connector, fetcher_for):
    lease_lost = Event()
    with ThreadPoolExecutor(
        max_workers=1, thread_name_prefix="smoke-connector"
    ) as pool:
        work = pool.submit(
            _dispatch, task, {task.source.platform: connector}, fetcher_for, lease_lost
        )
        assert _wait_for_task(queue, task, work, lease_lost), (
            "Smoke task lost its lease; no completion was recorded"
        )
        _finish_task(queue, task, work, Event())


def _verify_archived_window(task, connector, records, read_body):
    assert task.status == "done" and task.kind == "window", (
        "Archive evidence must belong to a completed window"
    )
    assert (
        type(task.saved_count) is int
        and task.saved_count > 0
        and task.saved_count == task.expected_count
    ), "A smoke pass requires positive reconciled stored window counts"
    records = [
        record for record in records if record.connector_version == connector.version
    ]
    assert records, "No archived responses match the current connector version"
    assert all(
        record.task_id == task.task_id
        and record.source_id == task.source_id
        and record.connector == task.source.platform
        and record.task_kind == task.kind
        and record.origin == "crawler"
        and record.task_params == task.params
        and record.s3_key == raw_key(record.sha256)
        for record in records
    ), "Archived response provenance does not match the window"
    sizes = {}
    for record in records:
        assert record.sha256 not in sizes or sizes[record.sha256] == record.bytes, (
            "Archived byte sizes disagree"
        )
        sizes[record.sha256] = record.bytes
    read_hashes = set()

    def read(digest):
        body = read_body(digest)
        length = len(body) if isinstance(body, bytes) else body.seek(0, 2)
        if not isinstance(body, bytes):
            body.seek(0)
        if length != sizes[digest]:
            if not isinstance(body, bytes):
                body.close()
            raise AssertionError("Archived object length differs from its ledger row")
        read_hashes.add(digest)
        return body

    with closing(ReplayFetcher(records, read)) as replay:
        result = connector.run(task, replay)
    assert result.outcome is Outcome.DONE, (
        f"Archived window no longer validates: {result.note}"
    )
    assert result.saved_count == result.expected_count == task.saved_count, (
        "Archived count differs from the stored successful window"
    )
    assert result.month_counts == task.month_counts, (
        "Archived month counts differ from stored window evidence"
    )
    evidence = [
        record
        for record in records
        if record.sha256 in read_hashes
        and record.bytes > 0
        and record.url
        and urlsplit(record.url).path != "/robots.txt"
    ]
    assert evidence, "Replayed window read no archived portal data"
    return {
        "source_id": task.source_id,
        "portal_identity": _portal_identity(task.source.platform, task.source.config),
        "connector_version": connector.version,
        "archived_connector_versions": sorted(
            {
                record.connector_version
                for record in records
                if record.connector_version is not None
            }
        ),
        "window": task.params,
        "window_task_id": task.task_id,
        "saved_count": task.saved_count,
        "expected_count": task.expected_count,
        "fetch_ids": [str(record.fetch_id) for record in records],
        "latest_fetch_at": max(record.fetched_at for record in evidence).isoformat(),
        "pending_detail_specs": len(result.next_tasks),
    }


@pytest.mark.live
@pytest.mark.parametrize(
    "platform",
    [
        platform
        for platform, entry in load_platforms(
            Path(__file__).resolve().parents[2] / "config/platforms.yaml"
        ).items()
        if isinstance(entry, VendorPlatform)
    ],
)
@pytest.mark.parametrize("slot", [1, 2, 3])
def test_saved_vendor_window(platform, slot, vendor_smoke_selection):
    requested = _task_ids(platform, os.environ)
    settings = load_settings()
    assert settings.environment == "staging", (
        "Vendor smoke requires PERMITS_ENV=staging"
    )
    connector = build_registry()[platform]
    worker = f"smoke-{uuid4()}"
    connect = partial(
        psycopg.connect,
        settings.database_url.get_secret_value(),
        autocommit=True,
        connect_timeout=10,
    )
    with (
        connect() as db,
        connect() as fetch_db,
        Hosts(fetch_db).sending() as hosts,
        closing(create_s3_client(settings)) as s3,
    ):
        groups = _select_windows(db, platform, requested, vendor_smoke_selection)
        ids = [group[0] for group in groups]
        _validate_selection(platform, ids, [_load_task(db, task_id) for task_id in ids])
        queue = Queue(
            db,
            max_claim_seconds=settings.max_claim_seconds,
            backfill_as_of=settings.backfill_as_of,
            on_source_finished=partial(
                run_tier1,
                empty_month_neighbor_threshold=settings.empty_month_neighbor_threshold,
            ),
        )
        raw, staging = RawStore(s3, settings.s3_bucket), SmokeStaging(fetch_db)

        def fetcher_for(task, version, lease_lost):
            return open_fetcher(
                task, version, hosts, raw, staging, lease_lost=lease_lost
            )

        pending = deque(groups[slot - 1])
        for _ in range(32):
            if not pending:
                break
            task_id = pending.popleft()
            task = _load_task(db, task_id)
            fresh = False
            if requested is None and task.status == "done":
                continue
            if task.status == "split":
                pending.extend(
                    row[0]
                    for row in db.execute(
                        "SELECT task_id FROM tasks WHERE parent_task_id=%s AND kind='window' ORDER BY task_id",
                        (task_id,),
                    )
                )
                continue
            if task.status != "done":
                assert task.status == "ready", (
                    f"Window {task_id} must be ready or completed; resolve {task.status} normally"
                )
                (interval,) = db.execute(
                    "SELECT min_interval_ms FROM hosts WHERE host=%s", (task.host,)
                ).fetchone()
                assert interval >= 1000, (
                    "Use the default or a slower staging host budget"
                )
                task = queue.claim(task.lane, worker, task_id=task_id)
                assert task is not None, (
                    f"Window {task_id} is not claimable; check source status, retry time, attempts, and host pause/budget"
                )
                claimed = task
                fresh = True
                staging.fetch_ids.clear()
                _run_claimed(queue, claimed, connector, fetcher_for)
                task = _load_task(db, task_id)
                if (
                    task.status == "ready"
                    and claimed.lane != "browser"
                    and task.lane == "browser"
                ):
                    pending.appendleft(task_id)
                    continue
                assert task.status in {"done", "split"}, (
                    f"Smoke work preserved its normal queue transition: {task.status}; {task.last_error}; next attempt {task.next_attempt_at}"
                )
                if task.status == "split":
                    pending.appendleft(task_id)
                    continue
            if task.saved_count:
                records = read_fetches(db, settings, task=task_id)
                if fresh:
                    records = _claim_records(records, staging.fetch_ids)
                evidence = _verify_archived_window(
                    task,
                    connector,
                    records,
                    lambda digest: read_raw_body(s3, settings.s3_bucket, digest),
                )
                print(
                    json.dumps(
                        {
                            "platform": platform,
                            "mode": "fresh_live" if fresh else "archive_recheck",
                            "fresh_live_acceptance": fresh,
                            **evidence,
                        },
                        sort_keys=True,
                    )
                )
                return
        pytest.fail(
            "No nonempty verified window found within 32 cached candidates and children. Supply populated staging sources or resolve their normal queue states"
        )
