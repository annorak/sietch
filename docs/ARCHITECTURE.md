# Permit backfill package

The settings loader, `permits doctor`, Postgres task queue, host budgets, HTTP Fetcher, raw storage and staging inserts are implemented. The import test runs without a database, bucket or network connection. [Project plan, sections 7–9](../PROJECT.md#7-architecture)

## Package boundaries

The table lists permitted direct imports across packages. Modules can use helpers in their own package. Platform code's only other project dependencies are `core` and `fetch`. The same restriction applies to discovery finders. Platform and finder code may use standard-library parsing and typing modules listed in the import test. All network and browser access goes through the supplied Fetcher.

| Package | May import |
| --- | --- |
| `core` | No other project package |
| `db`, `storage` | `core` |
| `fetch` | `core`, `db`, `storage` |
| `iceberg` | `core`, `db`, `storage` |
| `connectors` | `core`, `fetch` |
| `worker` | `core`, `db`, `connectors`, `fetch` |
| `discovery` | `core`, `connectors`, `fetch`; only verification needs the connector contract |
| `requests` | `core`, `db`, `storage` |
| `checks` | `core`, `db`, `iceberg`, `storage` |
| `cli` | All packages above |

Package initializers mark namespaces. The three exceptions, `cli`, `discovery.finders`, and `requests.templates`, expose the entry points described below. The package root has no internal dependencies. The test checks static import statements, including relative and type-only imports.

## Module map

| Module | Responsibility |
| --- | --- |
| `core.models` | Defines `Outcome`, `TaskSpec`, `ProbeResult`, and `Result` for connectors. It also defines registry and queue snapshots (`Issuer`, `Cell`, `Candidate`, `Source`, `Task`), the readable `Fetched` response, and the durable `FetchRecord` staging row. |
| `core.config` | Parses the deployment, database, object store, catalog, crawler identity, worker lane and backfill cutoff at startup. |
| `db.queue` | Claims and reaps leased work, postpones busy hosts, and commits task results. The queue owns the transaction covering ownership checks, child insertion, candidates and outcome side effects. |
| `db.hosts` | Reserves send times in Postgres and records failures and pauses against the actual request host, including redirect targets. Every worker using a shared host consumes the same budget. |
| `db.repositories` | Reads issuers, sources, cells and per-source task snapshots. It owns registry updates, verified source-to-cell links, and storage of completeness evidence. |
| `storage.raw` | Hashes unchanged body bytes and conditionally creates the S3 object. Success returns its digest, key and size. |
| `storage.staging` | Inserts download provenance into Postgres `fetch_staging`. Batch claims, cleanup and the advisory lock belong to the planned Iceberg committer. |
| `fetch.fetcher` | Binds the task and connector version to GET and POST. It reserves a host slot for each send, including retries and redirects, validates the response, stores its body, stages provenance, and returns a readable `Fetched`. The browser method is reserved for the browser lane. |
| `fetch.errors` | Defines the temporary, rate-limited, blocked, gone, shape and host-busy errors recognized by the worker. |
| `fetch.validators` | Detects login and soft-error pages and checks expected body formats such as PDF signatures and required JSON fields. Validators inspect the seekable body before the Fetcher saves it. |
| `iceberg.catalog` | Reads batch IDs from snapshot summaries and appends enriched rows to `raw.fetches`. Local and production catalogs share this contract. |
| `iceberg.committer` | Holds the advisory lock, recovers previously claimed batches, and publishes new batches of up to 50,000 rows. It removes staging rows only after the append is known to have succeeded. |
| `iceberg.reconcile` | Compares S3 Inventory keys with manifest keys. It reports missing objects and lists orphaned files for review. |
| `worker.runtime` | Claims work for one lane, heartbeats the lease, dispatches by `task.source.platform`, and sends the result to the queue. A graceful shutdown finishes current work. |
| `worker.outcomes` | Maps classified Fetcher exceptions to connector results with notes and retry hints. The runtime handles host-busy postponement and unexpected crashes separately. |
| `connectors.base` | Defines the structural `Connector` protocol from section 9.2. Platform modules provide `platform`, `version`, `probe(url, fetch)`, `plan(source)`, and `run(task, fetch)`. |
| `connectors.registry` | Indexes the connectors supplied at startup by platform and rejects duplicate names. The CLI supplies both platform and discovery connectors. |
| `connectors.window` | Runs the common count, split, export and count-comparison sequence for inclusive date ranges. A one-day slice above the cap is `BROKEN`; a count mismatch is `RETRY`. |
| `discovery.finders` | Exposes the finder connector contract for discovery-lane sources. Finders put candidates in `Result` and set each task's target host. |
| `discovery.verify` | Calls a matched connector's probe and checks the issuer and access evidence before a candidate can become a source. Ambiguous identity goes to review. |
| `discovery.fingerprints` | Matches reviewed URL and page markers to a possible platform for verification. |
| `discovery.rules` | Applies reviewed state rules and issuer attributes to determine expected permit types. |
| `requests.tracker` | Tracks coordinator updates and follow-up dates. For a received file, it uses raw storage and staging to record the request, operator and note. |
| `requests.templates` | Renders correspondence for an operator to review against the chosen federal or state law. |
| `checks.tier1` | Checks slice counts, date windows, empty months and task states per source, and records the supporting evidence. |
| `checks.tier2` | Checks structured records for permit-number gaps and compares building totals with Census benchmarks. It includes the inventory reconciliation result in sign-off. |
| `cli` | Constructs dependencies and dispatches the Typer commands in section 12.5. Planning resolves the connector and passes its initial task specs to the queue. |

### Platform modules

Each row supplies the same connector interface. A new source on a known platform adds configuration.

| Module | Responsibility |
| --- | --- |
| `connectors.bulk_file` | Saves static bulk exports such as CSV, Excel or ZIP files at configured URLs. |
| `connectors.socrata` | Plans and downloads datasets identified by their Socrata resource IDs. |
| `connectors.arcgis` | Downloads feature layers and follows the transfer-limit signal until a slice is complete. |
| `connectors.ckan` | Identifies CKAN packages and downloads their published resources. |
| `connectors.accela` | Searches public Accela Citizen Access records and uses available exports for bounded windows. |
| `connectors.energov` | Plans and downloads public Tyler EnerGov permit searches. |
| `connectors.opengov` | Plans and downloads public OpenGov permitting records. |
| `connectors.pdf_listing` | Finds permit-report links on a page and schedules downloads of the linked PDFs. |
| `connectors.html_table` | Downloads permit tables published as HTML and handles their pagination. |
| `connectors.directory_index` | Enumerates public directory entries and schedules the permit files they reference. |

## Ownership and recovery

**Fetch.** The Fetcher validates each response and rewinds the body before hashing and storage. Raw storage uses `raw/sha256/<first two hex characters>/<sha256>` and `If-None-Match: *`. A 412 confirms that the bytes already exist. Only then can the Fetcher insert the staging row. `Fetched.body` is seekable at offset zero and stays open until the task's fetch scope closes. `FetchRecord` carries a unique download ID and durable metadata. Two downloads of identical bytes can have different IDs and share one S3 key.

Connectors import `Fetcher` from `permits.fetch.fetcher` and call `get()` or `post()` synchronously. A task-owned HTTP client enforces the 10-second connect and 60-second read timeouts. One 30-minute deadline spans redirects, transport retries and body reads. The Fetcher cancels pending network I/O at that deadline.

The client requests gzip or identity encoding. It verifies each gzip member and spools decoded bodies larger than 1 MiB to disk. An ordinary `.gz` download without a `Content-Encoding` header stays compressed in storage. Login, CAPTCHA and soft-error checks run before the connector's validator. A response declaring `application/pdf` must have a PDF signature. Connectors can pass `expected_content_type` and a `validate` callback to check format, JSON fields or record counts before upload. The JSON-key validator scans the whole document for syntax errors and checks required keys on the top-level object.

**Task.** A claim returns a task joined to its source. The worker stops when a heartbeat loses ownership. `HostBusyError` postpones the task to its next slot and refunds the attempt. For other results the queue checks the running owner and commits all section 9.3 effects together: counts, children, candidate rows, source and cell transitions, and request drafts as applicable. A retry or restart can safely repeat planning because children are unique by source, kind and canonical parameter hash. `SPLIT` children must cover the parent exactly. Inconclusive responses cannot produce `DONE`.

The queue checks the task ID, worker ID, and running status on each ownership update. Each worker processes one claim at a time. A worker ID must remain unique while an earlier process using that ID can still send requests. [Task lifecycle model](statechart/README.md)

**Commit.** The single committer recovers durable batch IDs before claiming new work. A retained snapshot with the ID proves the append happened, so a retry can clear those staging rows. Otherwise it appends that batch with the same ID before cleanup. Snapshot retention must cover the recovery interval (section 9.9 specifies at least seven days). If the recovery evidence has expired, an operator must establish whether the append happened before replay.

**Reconciliation.** A crash after upload and before staging can leave a raw orphan. A repeated download can repair its provenance if the source still serves those bytes. Reconciliation reports persistent orphans and leaves the files in place. A manifest reference to a missing object is a severity-one error.

## Validation

Start the integration services with `docker compose up -d --wait postgres minio`, then run `docker compose run --rm create-bucket`. The migration tests create and drop their own databases. The storage tests use the local MinIO bucket and exercise duplicate downloads and interrupted writes. Run `uv run mypy` to check the entire package in strict mode, `uv run pytest` for the full suite, and `uv run ruff check .` plus `uv run ruff format --check .` to check style.

Run `uv run pytest -q -s tests/test_queue.py::test_concurrent_claim_and_finish` to print the p95 time from claim through committed finish. The test uses 50 connections and 10,000 tasks on one source. It checks every claimed ID and verifies the final task states before reporting latency.

Run `uv run pre-commit install` to enable the local Git hook. Run `uv run pre-commit run --all-files` to run the same quality checks as CI. CI also starts the Compose stack and runs `permits doctor` twice against the same bucket.
