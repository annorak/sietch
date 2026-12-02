"""Process targets import no Arrow or Iceberg in the download workers."""

import os
import signal
from contextlib import contextmanager
from datetime import UTC, datetime
from io import BytesIO
from threading import Event
from uuid import UUID, uuid5


def body_for(run_id, ordinal):
    return f"synthetic permit response {run_id} {ordinal % 256}\n".encode()


def fetch_id_for(run_id, ordinal, attempt):
    return uuid5(UUID(run_id), f"{ordinal}:{attempt}")


def s3_client(endpoint):
    import boto3
    from botocore.config import Config

    return boto3.client(
        "s3",
        endpoint_url=endpoint,
        aws_access_key_id="permits-local",
        aws_secret_access_key="permits-local-secret",
        region_name="us-east-1",
        config=Config(
            connect_timeout=5,
            read_timeout=30,
            retries={"max_attempts": 2, "mode": "standard"},
        ),
    )


def run_download_worker(
    database_url, endpoint, bucket, run_id, index, stop, starting, crash, pipe
):
    try:
        _run_download_worker(
            database_url, endpoint, bucket, run_id, index, stop, starting, crash, pipe
        )
    except Exception as error:
        pipe.send((index, "failed", type(error).__name__, str(error)))
        raise


def _run_download_worker(
    database_url, endpoint, bucket, run_id, index, stop, starting, crash, pipe
):
    import logging

    import psycopg
    import structlog

    from permits.core.models import Fetched, FetchRecord, Outcome, Result
    from permits.db.queue import Queue
    from permits.storage.raw import RawStore
    from permits.storage.staging import Staging
    from permits.worker.runtime import run_worker

    structlog.configure(
        wrapper_class=structlog.make_filtering_bound_logger(logging.ERROR)
    )
    with psycopg.connect(database_url, autocommit=True, connect_timeout=10) as conn:
        raw = RawStore(s3_client(endpoint), bucket)
        staging = Staging(conn)
        count = 0

        def wait_for_controller_kill(boundary, task):
            if crash is not None and count == crash[0] and boundary == crash[1]:
                pipe.send(
                    (index, boundary, task.task_id, task.params["n"], task.attempts)
                )
                Event().wait(120)
                raise TimeoutError("controller did not kill the paused worker")

        class SyntheticFetcher:
            def __init__(self, task):
                self.task = task

            def get(self, url):
                task = self.task
                ordinal = task.params["n"]
                body = BytesIO(body_for(run_id, ordinal))
                obj = raw.put(body, content_type="text/plain")
                wait_for_controller_kill("raw", task)
                fetch_id = fetch_id_for(run_id, ordinal, task.attempts)
                staging.insert(
                    FetchRecord(
                        fetch_id=fetch_id,
                        origin="crawler",
                        task_id=task.task_id,
                        task_kind=task.kind,
                        task_params=task.params,
                        source_id=task.source_id,
                        issuer_id=None,
                        request_id=None,
                        url=url,
                        final_url=url,
                        method="GET",
                        request_params=None,
                        status_code=200,
                        response_headers={"content-type": "text/plain"},
                        content_type="text/plain",
                        bytes=obj.size,
                        sha256=obj.sha256,
                        s3_key=obj.s3_key,
                        fetched_at=datetime.now(UTC),
                        connector="chaos",
                        connector_version="1",
                        operator=None,
                        note=None,
                        batch_id=None,
                    )
                )
                wait_for_controller_kill("staged", task)
                return Fetched(
                    fetch_id=fetch_id,
                    final_url=url,
                    status_code=200,
                    headers={"content-type": "text/plain"},
                    body=body,
                    sha256=obj.sha256,
                    s3_key=obj.s3_key,
                )

        class SyntheticConnector:
            version = "1"

            def run(self, task, fetcher):
                fetched = fetcher.get(f"https://synthetic.invalid/{task.params['n']}")
                assert fetched.body.read() == body_for(run_id, task.params["n"])
                return Result(Outcome.DONE, saved_count=1, expected_count=1)

        @contextmanager
        def fetcher_for(task, version, lease_lost):
            nonlocal count
            count += 1
            wait_for_controller_kill("claimed", task)
            yield SyntheticFetcher(task)

        pipe.send((index, "started", os.getpid()))
        if not starting.wait(timeout=600):
            raise TimeoutError("workers did not finish startup")
        run_worker(
            "http",
            f"chaos-{index}",
            Queue(conn, max_claim_seconds=60),
            {"chaos": SyntheticConnector()},
            fetcher_for,
            stop,
        )


def run_crashing_committer(settings_values, boundary, pipe):
    from contextlib import contextmanager

    import psycopg

    from permits.core.config import Settings
    from permits.db.repositories import Repositories
    from permits.iceberg.catalog import Catalog
    from permits.iceberg.committer import commit_once
    from permits.storage.staging import Staging

    settings = Settings(**settings_values)

    def kill_after(method):
        def wrapped(*args, **kwargs):
            result = method(*args, **kwargs)
            pipe.send(boundary)
            os.kill(os.getpid(), signal.SIGKILL)
            return result

        return wrapped

    with psycopg.connect(settings.database_url.get_secret_value()) as conn:
        staging = Staging(conn)
        if boundary != "append_batch":
            setattr(staging, boundary, kill_after(getattr(staging, boundary)))

        @contextmanager
        def open_manifest():
            with Catalog.from_settings(settings) as catalog:
                if boundary == "append_batch":
                    catalog.append_batch = kill_after(catalog.append_batch)
                yield catalog

        commit_once(staging, open_manifest, Repositories(conn))
