# Connector and infrastructure tests

## Phase 5 vendor smoke tests in staging

Run the gate with the actual staging database, raw bucket, Iceberg catalog,
crawler contact, user agent, and `BACKFILL_AS_OF`. Set `PERMITS_ENV=staging`.
Missing staging configuration is a failure. The gate never substitutes local
fixtures for staging or skips a selected vendor because task IDs are absent.

```sh
uv run --locked pytest -m live -q -s -rs tests/connectors/test_vendor_live.py
```

The command requires three distinct eligible agency portals for each vendor.
With no task-ID variables set for a vendor, selection is automatic and cached for
that pytest invocation. It selects only claim-eligible ready windows, preferring
positive expected counts and then recent windows. It never substitutes existing
completed tasks for a fresh automatic live run. Selection reads at most three
candidates per source and 300 candidates per vendor. Each
slot may inspect at most 32 candidates and split children before failing.

Use `-k accela`, `-k energov`, `-k etrakit`, or `-k opengov` to select one vendor. The ordinary
`-m 'not live'` suite deselects these tests. Run the staging gate serially, without
xdist, and keep selected ready windows available to this runner.

Every positive result is verified by replaying this connector version against
its ordinary fetch ledger and immutable raw objects. The reader checks SHA-256
and byte length. Replay must reproduce the persisted positive saved, reported,
and monthly counts. Output lists the source, portal identity, window bounds, counts,
evidence fetch IDs, capture time, and connector version. Freshly fetched evidence
prints `mode=fresh_live` and `fresh_live_acceptance=true`. The fresh receipt uses
only fetch IDs acknowledged by staging during that claim, selected again from
the durable ledger. Earlier attempts cannot supply its response bodies. A replay,
checksum, provenance, or count failure fails that slot immediately and is never
hidden by trying a different candidate.

After the three fresh runs pass for one vendor, record its receipts in the
platform registry. [Recording staging receipts](../docs/connectors/vendor-arena.md#staging-acceptance)

Explicit IDs may also select completed positive windows for a repeatable,
read-only archive recheck without portal requests, queue resets, new tasks, or raw
writes. Those responses must have been saved by the current connector version.
Rechecks print `mode=archive_recheck` and `fresh_live_acceptance=false`; they do not
satisfy a fresh live-acceptance requirement. General replay of older compatible
versions remains available through `permits sources replay`. Incompatible,
incomplete, or older-version gate evidence fails without a network fallback.

For ready windows, the runner claims work normally, heartbeats the lease through
the ordinary worker path, and uses separate queue and fetch database connections.
Host postponement, bounded retry, browser handoff, and failure transitions remain
owned by the worker and queue. A failed live smoke preserves those transitions
and fails the gate. It does not force a postponed or failed task back to ready.
A fresh live pass proves one newly saved nonempty reconciled window per portal. Sibling windows and
required detail tasks remain queued for workers and source sign-off.

Operators can override automatic selection with three positive decimal task IDs.
All three variables for that vendor must be present, distinct, and identify
windows on three different registered sources and agency portals. Partial or
repeated IDs fail. Known aliases of the same Accela or OpenGov tenant count as one
portal. Native OpenGov public hosts are `<tenant>.viewpointcloud.com` and
`<tenant>.portal.opengov.com`. Employee hosts under `*.workflow.opengov.com` are
not public tenant evidence.

| Platform | Optional task ID overrides |
| --- | --- |
| Accela | `PERMITS_LIVE_ACCELA_TASK_1`, `PERMITS_LIVE_ACCELA_TASK_2`, `PERMITS_LIVE_ACCELA_TASK_3` |
| EnerGov | `PERMITS_LIVE_ENERGOV_TASK_1`, `PERMITS_LIVE_ENERGOV_TASK_2`, `PERMITS_LIVE_ENERGOV_TASK_3` |
| eTRAKiT | `PERMITS_LIVE_ETRAKIT_TASK_1`, `PERMITS_LIVE_ETRAKIT_TASK_2`, `PERMITS_LIVE_ETRAKIT_TASK_3` |
| OpenGov | `PERMITS_LIVE_OPENGOV_TASK_1`, `PERMITS_LIVE_OPENGOV_TASK_2`, `PERMITS_LIVE_OPENGOV_TASK_3` |

Verification plans reviewed sources automatically. For existing active sources
without tasks, run `uv run permits sources plan --all`. The query below
lists only ready windows matching `Queue.claim` eligibility and the default
or slower host budget. It excludes exhausted attempts, future retry times, paused
hosts, indefinite incident holds, missing host rows, and inactive sources.

```sql
SELECT s.platform, s.source_id, t.task_id, t.params, t.lane
FROM tasks t
JOIN sources s USING (source_id)
JOIN hosts h ON h.host = t.host
WHERE s.platform IN ('accela', 'energov', 'etrakit', 'opengov')
  AND s.status = 'active' AND t.status = 'ready' AND t.kind = 'window'
  AND t.attempts < t.max_attempts AND t.next_attempt_at <= now()
  AND NOT h.manual_hold
  AND (h.paused_until IS NULL OR h.paused_until <= now())
  AND h.next_slot_at <= now() + interval '5 seconds'
  AND h.min_interval_ms >= 1000
ORDER BY s.platform, s.source_id, t.task_id;
```

Use publisher evidence to choose populated modules and months. Manteca Building
in November 2026 and Richmond permits in June 2024 are recorded examples, not
proof that other modules or months are populated and not hard-coded selections.
Three successful cases per vendor remain required. Sources must have reviewed
public access and terms. Excluded portals remain blocked; provide permitted
sources or agency-furnished records instead of bypassing restrictions.

For JavaScript-only pages, install Chromium on the smoke runner with
`uv run --locked playwright install --with-deps --only-shell chromium`.
Build the browser worker with
`docker build --target browser-worker -t permits:browser .`.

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

Run these commands from the repository root with Python 3.12, uv, and Docker Compose. All HTTP traffic in these tests stays on the local machine. The database fixtures create and drop uniquely named test databases. Storage, manual ingest, seed and records-request fixtures write to the dedicated `permits-local-test-fixtures` bucket. Use the `raw_fixture_bucket` fixture when adding a test that writes raw objects. The chaos fixture retains its MinIO bucket and prints its name. Identical synthetic payloads share a content-addressed object.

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

The worker heartbeats every five minutes. SIGTERM stops new claims and drains the active task. Shutdown leaves unfinished host cooldown markers set so replacement workers wait a fresh full interval. An expired claim returns to the queue when the reaper runs. Ordinary claims use `MAX_CLAIM_SECONDS` (3,600 by default). Large download and verification tasks declare six-hour budgets. Worker pods allow six hours and ten minutes to drain.

Build the `worker` and `browser-worker` Dockerfile targets. Render the release with `kubectl kustomize deploy/k8s/overlays/staging` or the corresponding `prod` overlay. Each overlay pins both ECR images by digest. [Configuration, connection check and deploy steps](../docs/RUNBOOK.md#deploy-the-collection-workers)

Each worker holds three database connections for queue operations, fetching and staging, and host gates. A robots-cache refresh can open a fourth. Drain workers using an older send protocol before deploying the monotonic cooldown version. Drain the newer workers before rolling back.
