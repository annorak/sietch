# Permit backfill package

The backfill can fetch and store raw files, stage their provenance, publish it to Iceberg, and reconcile the manifest with object storage. The import test runs without a database, bucket or network connection. [Project plan, sections 7–9](../PROJECT.md#7-architecture)

## Package boundaries

The table lists permitted direct imports across packages. Platform modules can use their own helpers, core values and the Fetcher. Discovery finders can use the shared finder and matching modules, core discovery values, the reviewed registry entry type at F1, and the pure `match_platform` fingerprint function. The import test lists the allowed parsing and typing modules. All network and browser access goes through the supplied Fetcher.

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
| `db.queue` | Claims and reaps leased work, postpones busy hosts, and commits results. Its Strategy table maps task scope and resolved outcome to task state, item streak and source stop. Ownership checks, children, candidates and source effects share one transaction. |
| `db.hosts` | Reserves send times in Postgres and records failures and pauses against the actual request host, including redirect targets. Every worker using a shared host consumes the same budget. |
| `db.repositories` | Reads issuers, sources, cells and per-source task snapshots. It owns registry updates, verified source-to-cell links, and storage of completeness evidence. |
| `storage.raw` | Hashes unchanged body bytes and conditionally creates the S3 object. Success returns its digest, key and size. |
| `storage.staging` | Inserts download provenance into Postgres and owns the session advisory lock, durable batch claims and cleanup. |
| `fetch.fetcher` | Binds the task and connector version to GET and POST. It reserves a host slot for each send, including retries and redirects, validates the response, stores its body, stages provenance, and returns a readable `Fetched`. The browser method is reserved for the browser lane. |
| `fetch.robots` | A Proxy checks crawl requests before each send. It uses the origin's shared Postgres policy and raises the host budget interval for a matching Crawl-delay. `fetch.policy` declares which platforms crawl and which use documented APIs or downloads. |
| `fetch.errors` | Defines the temporary, rate-limited, blocked, gone, shape and host-busy errors recognized by the worker. |
| `fetch.validators` | Detects login and soft-error pages and checks expected body formats such as PDF signatures and required JSON fields. Validators inspect the seekable body before the Fetcher saves it. |
| `iceberg.catalog` | Reads batch IDs from snapshot summaries and appends enriched rows to `raw.fetches`. Local and production catalogs share this contract. |
| `iceberg.committer` | Holds the advisory lock, recovers previously claimed batches, and publishes new batches of up to 50,000 rows. It removes staging rows only after the append is known to have succeeded. |
| `iceberg.reconcile` | Compares S3 Inventory keys with manifest keys. It reports missing objects and lists orphaned files for review. |
| `worker.runtime` | Claims work for one lane, heartbeats the lease, dispatches by `task.source.platform`, and sends the result to the queue. A graceful shutdown finishes current work. |
| `worker.outcomes` | Maps classified Fetcher exceptions to connector results with notes and retry hints. The runtime handles host-busy postponement and unexpected crashes separately. |
| `connectors.base` | Defines the structural `Connector` protocol from section 9.2. Platform modules provide `platform`, `version`, `probe(url, fetch)`, `plan(source)`, and `run(task, fetch)`. |
| `connectors.registry` | Indexes the connectors supplied at startup by platform and rejects duplicate names. The CLI supplies both platform and discovery connectors. |
| `connectors.window` | Uses Template Method to count, split and export date windows and null-date ID ranges. Socrata and ArcGIS supply the platform queries. Their independent total and exclusion counts are committed with the reconciliation task. |
| `discovery.finders` | Owns the Finder Template Method. F1 and F2 extract observations for the same `run(task, fetch)` entry point. The base turns reviewed entries or matched records into candidates with evidence URLs, platform guesses and confidence. |
| `discovery.finders.matching` | Resolves publisher identity and permit-type evidence for inferred records. Reviewed F1 declarations supply explicit service-area cells. |
| `discovery.finders.publications` | Plans reviewed publication queries for the certificate and Common Crawl adapters. Each lookup retains the publisher declaration and index evidence. |
| `discovery.finders.website` | Follows links on official issuer sites and saves page outcomes and the frontier with queue completion. |
| `discovery.finders.planned` | Runs F5 with a search provider and a classifier. The Brave Search and Anthropic Messages Adapters live in `discovery.search_providers`. |
| `core.discovery` | Defines the values shared by the planned ladder, including episodes, per-cell attempts, request and budget identities, review subjects and audit findings. |
| `db.discovery` | Persists candidates, snapshots evidence for verification and applies probe results in the owned-finish transaction. |
| `db.ladder` | Admits cells, associates tasks and observations with their episode, advances stages, and rechecks eligibility before the records-request workflow creates a draft. |
| `db.reviews`, `cli.review_decisions` | Project pending human work and apply revision-checked decisions in one transaction. |
| `db.recall` | Freezes the recall sample and its evidence, imports findings, and supplies the signoff measurement. |
| `discovery.verify` | Calls a matched connector's probe and checks the issuer and access evidence before a candidate can become a source. Ambiguous identity goes to review. |
| `discovery.fingerprints` | Matches reviewed URL and page markers to a possible platform for verification. |
| `discovery.rules` | Applies national expectations and jurisdiction rules to issuer attributes and BPS membership to determine expected permit types. |
| `requests.tracker` | Tracks coordinator updates and follow-up dates. For a received file, it uses raw storage and staging to record the request, operator and note. |
| `requests.templates` | Renders correspondence for an operator to review against the chosen federal or state law. |
| `checks.tier1` | Checks slice counts, date windows, empty months and task states. Socrata and ArcGIS also reconcile saved rows and exclusions with the unfiltered source count using the same root plan as the collectors. |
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

**Discovery.** The Chain of Responsibility runs F1 through F6 for each cell. The coordinator admits new cells and pending rediscovery at F1. Stages share issuer searches across eligible permit types. The queue records each cell's attempts and waits for pending pages, verifications and human decisions before advancing unresolved cells. PostgreSQL retains progress across worker restarts.

The Fetcher owns response reuse and spending checks at the send boundary. A cache hit attaches the original fetch to this search. A miss consumes the finder's request and dollar allowances as well as the destination host's existing budget. F6 uses the unified review queue. Recording a confirmed absence and its request draft is one database transaction. Verification and Tier 1 retain their respective authority over source identity and downloaded coverage. [Discovery ladder and recovery](DISCOVERY.md)

**Fetch.** The Fetcher validates each response and rewinds the body before hashing and storage. Raw storage uses `raw/sha256/<first two hex characters>/<sha256>` and `If-None-Match: *`. A 412 confirms that the bytes already exist. Only then can the Fetcher insert the staging row. `Fetched.body` is seekable at offset zero and stays open until the task's fetch scope closes. `FetchRecord` carries a unique download ID and durable metadata. Two downloads of identical bytes can have different IDs and share one S3 key.

Connectors import `Fetcher` from `permits.fetch.fetcher` and call `get()` or `post()` synchronously. A task-owned HTTP client enforces the 10-second connect and 60-second read timeouts. PostgreSQL records a fixed deadline when the worker claims the task. The Fetcher shares the remaining time across requests, host waits and retries, reserving up to five minutes for persistence. It checks wire throughput on long response bodies and cancels I/O at the download deadline.

The client requests gzip or identity encoding. It verifies each gzip member and spools decoded bodies larger than 1 MiB to disk. An ordinary `.gz` download without a `Content-Encoding` header stays compressed in storage.

HTML validation uses a Chain of Responsibility. An interstitial challenge takes priority over connector content. Each HTML fetch declares the evidence it needs, such as report links, a permit table or public search controls. If that check passes, the Fetcher accepts the page even when it contains a staff login or a site-wide CAPTCHA script. When the content has the wrong shape, the Fetcher looks for a login, interactive CAPTCHA or server error message. A reCAPTCHA v3 loader alone leaves the original shape error intact. Replay applies the same checks to archived bytes and uses the recorded final URL to resolve relative links.

A response declaring `application/pdf` must have a PDF signature. Connectors can pass `expected_content_type` and a `validate` callback to check format, JSON fields or record counts before upload. The JSON-key validator scans the whole document for syntax errors and checks required keys on the top-level object.

**Task.** A claim returns a task joined to its source. The worker stops when a heartbeat loses ownership. `HostBusyError` postpones the task to its next slot and refunds the attempt. For other results the queue checks the running owner and commits all section 9.3 effects together: counts, children, candidate rows, source and cell transitions, and request drafts as applicable. A retry or restart can safely repeat planning because children are unique by source, kind and canonical parameter hash. `SPLIT` children must cover the parent exactly. Inconclusive responses cannot produce `DONE`.

The queue checks the task ID, worker ID, and running status on each ownership update. Each worker processes one claim at a time. A worker ID must remain unique while an earlier process using that ID can still send requests. [Task lifecycle model](statechart/README.md)

**Commit.** `permits commit --once` takes a Postgres session advisory lock, recovers unfinished batches, then claims up to 50,000 new rows, oldest first. Plain `permits commit` repeats until staging is empty. Each claim commits before the append. Iceberg publishes the entire batch and its snapshot marker together. Postgres deletes the staging rows after publication.

A restart checks the batch ID in the current snapshot's ancestry. If the marker has expired, the committer looks for the batch ID in the current table. This works because the manifest is append-only and claim membership is fixed. When neither check finds the batch, the committer appends against the Iceberg head it checked. A concurrent head change fails the append so the next run repeats recovery. New tables request seven days of snapshot retention.

The guarantee covers retries of the committer against durable staging. The Fetcher assigns a fresh `fetch_id` to each download. Re-inserting a previously finalized ID or restoring Postgres to a point before its claim requires comparing the affected IDs with Iceberg before resuming.

**Reconciliation.** `permits reconcile` prints each missing or orphaned key and both counts. It exits with status 1 for missing objects and succeeds for orphans alone. A worker crash between upload and staging can leave an orphan. Both commands preserve the raw files.

Locally, reconciliation compares a manifest snapshot with paginated MinIO listings. In staging and prod it uses Athena and the latest completed daily S3 Inventory delivery. Missing-object checks include rows committed before that delivery's scan began. Later commits can still account for apparent orphans. The command prints the Athena result URI.

## Validation

Start the integration services with `docker compose up -d --wait postgres minio`, then run `docker compose run --rm create-bucket`. The migration tests create and drop their own databases. The storage tests use the local MinIO bucket and exercise duplicate downloads and interrupted writes. Run `uv run mypy` to check the entire package in strict mode, `uv run pytest` for the full suite, and `uv run ruff check .` plus `uv run ruff format --check .` to check style.

Run `uv run pytest -q -s tests/test_queue.py::test_concurrent_claim_and_finish` to print the p95 time from claim through committed finish. The test uses 50 connections and 10,000 tasks on one source. It checks every claimed ID and verifies the final task states before reporting latency.

Run `uv run pre-commit install` to enable the local Git hook. Run `uv run pre-commit run --all-files` to run the same quality checks as CI. CI also starts the Compose stack and runs `permits doctor` twice against the same bucket.
