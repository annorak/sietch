# Phase 2 exit tests

## Connector smoke tests in staging

Set `PERMITS_LIVE_<PLATFORM>_URL_1`, `_URL_2`, and `_URL_3` to three public
permit sources for each of `BULK_FILE`, `SOCRATA`, `ARCGIS`, and `CKAN`.
Use a direct file URL, Socrata dataset, ArcGIS feature layer, or CKAN package,
respectively. Choose Socrata sources with an identifiable issue-date field and
manageable bulk files or CKAN resources. Unset URLs skip their individual cases.

```sh
uv run --locked pytest -m live -v -rs tests/connectors/test_live.py
```

Run with the staging database and crawler settings. The smoke tests use normal
Postgres host budgets, validate and hash responses, and keep smoke fetches out
of the permit manifest. They exercise a single day on Socrata, up to 16 object
IDs on ArcGIS, a resource on CKAN, and a full file on bulk sources. The default
pytest run excludes live tests.

Run these commands from the repository root with Python 3.12, uv, and Docker Compose. All HTTP traffic in these tests stays on the local machine. The database fixtures create and drop uniquely named test databases. The chaos fixture retains its MinIO bucket and prints its name. Identical synthetic payloads share a content-addressed object.

## CI-sized run

```sh
uv sync --locked
docker compose up -d --wait postgres minio
docker compose run --rm create-bucket
PHASE2_EXIT=1 PHASE2_CHAOS_TASKS=1000 PHASE2_CHAOS_WORKERS=10 \
  PHASE2_CHAOS_POSTGRES=postgresql://permits:permits@127.0.0.1:5432 \
  PHASE2_POLITE_WORKERS=3 PHASE2_POLITE_REQUESTS=3 PYTHONPATH=src:tests \
  uv run --locked pytest -q -s tests/chaos tests/politeness
```

The CI workflow runs these gates after the ordinary suite. To run the ordinary checks locally, use `uv run ruff check .`, `uv run ruff format --check .`, `uv run mypy`, and `uv run pytest -q`.

## Full-size local run

Use native-architecture Linux containers for the million-task run. The isolated Compose project puts the workers, Postgres and MinIO on one network. This keeps one million conditional PUTs off the host's forwarded ports. Allow Docker at least 8 GiB of memory. Postgres accepts 160 connections for the workers, controller and committer.

```sh
docker compose -p sietch-chaos -f tests/chaos/compose.yml run --build --rm exit-tests
docker compose -p sietch-chaos -f tests/chaos/compose.yml stop
docker compose up -d --wait postgres
PHASE2_EXIT=1 PYTHONPATH=src:tests uv run --locked pytest -s tests/politeness
```

The chaos test seeds one million tasks. A repeatable random sample of ten workers receives SIGKILL after claiming work, uploading bytes, or staging a fetch. Set `PHASE2_CHAOS_SEED` to change the sample. Survivors reclaim work after actual lease expiry and reaping. The test checks every task, derives the expected fetch IDs independently, scans Iceberg, then reads and hashes each distinct referenced S3 object. Separate tests kill the committer after its durable claim, append, and staging deletion.

The politeness test records arrival times at the mock portal. It checks adjacent arrivals to the same host across worker processes, including delayed sends, redirects, and transport retries. `PHASE2_POLITE_WORKERS` and `PHASE2_POLITE_REQUESTS` select the number of processes and requests per process.

## Run the mock portal

```sh
uv run uvicorn --app-dir tests mockportal.app:app --host 127.0.0.1 --port 8000
```

The portal serves synthetic records dated January 1–10, 2020. `/search` accepts inclusive `from`, `to`, and `page` parameters. Its total includes every match. Its pages and CSV `/export` stop at the result cap. `/requests` returns per-host arrival times. Set the `fault` query parameter to `rate_limit`, `flaky`, `login`, `fake_success`, or `slow` to exercise the corresponding response.

Register a source with platform `mock`, host `127.0.0.1`, a date range, and config `{"base_url":"http://127.0.0.1:8000","max_results":10}`. The connector's `probe` discovers the result cap. Its `plan` makes the initial window and respects `BACKFILL_AS_OF`. The CLI integration test seeds a local source and drives an actual worker process, its metrics endpoint, SIGTERM, reaping, and reporting.

The connector validates the first search page before saving it. Records must not exceed the reported total or result cap, and a positive total requires a nonempty first page. A nonempty page may contain fewer records than the total or cap because search is paginated. Contradictory responses fail validation without uploading bytes or staging a fetch.

## Worker and scheduled jobs

Run `uv run alembic upgrade head` before starting the workers. Each worker listens on `METRICS_PORT` (default 9090) and processes one lane. Use a different port for each local process, or set the port to zero to allocate one and read it from the JSON startup log.

```sh
uv run permits worker --lane http
uv run permits worker --lane browser
uv run permits worker --lane discovery
uv run permits reap
uv run permits commit
uv run permits report coverage
```

The worker heartbeats every five minutes. SIGTERM stops new claims and drains the active task. Shutdown leaves unfinished host cooldown markers set so replacement workers wait a fresh full interval. An expired claim returns to the queue when the reaper runs. `MAX_CLAIM_SECONDS` defaults to 3600. Allow enough Kubernetes termination grace for the claim, its next heartbeat, and cleanup.

Build with `docker build -t permits:phase2 .`. Render the six workload manifests with `kubectl kustomize deploy/k8s`. Set the image to the published build in a Kustomize overlay. In the target namespace, provide a `permits-config` ConfigMap with the deployment settings in `.env.example` and a `permits-database` Secret with `DATABASE_URL`. Terraform provisions the worker and committer service accounts. Each worker uses three database connections: queue operations, fetching and staging, and host gates. The reaper and reporter use only the database. Drain workers using an older send protocol before deploying the monotonic cooldown version; drain the new workers before rolling back.
