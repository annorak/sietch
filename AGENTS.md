# US permit data backfill

- Backfill public US permit records once, through the cutoff set by `BACKFILL_AS_OF`.
- Identify each issuer, the permit types it issues, and where it publishes records.
- Store each file unchanged in S3 by SHA-256 and log each download in the Iceberg manifest `raw.fetches`.
- File public records requests, including federal FOIA requests, for missing records.
- Report the years covered and explain gaps for every expected issuer and permit type pair.

`docs/PROJECT.md` is the source of truth. If that path is absent, read the root `PROJECT.md`.

## Design rules

1. **Raw is immutable.** Nothing under `raw/` is ever modified or deleted. A bucket policy enforces it.
2. **Files are named by their content.** The key is `raw/sha256/<first 2 hex chars>/<sha256 of the body bytes>`. The same bytes always get the same key, so storing a file twice is impossible.
3. **Bytes first, then the ledger row.** Upload to S3 first. Only after the upload succeeds, write the manifest row. A manifest row must never point at a missing file.
4. **Tasks may run twice, and that's fine.** If a worker dies, its task runs again. Because files are content-addressed and every manifest row has a unique `fetch_id`, running a task twice is harmless. Don't build "exactly once" machinery.
5. **Connectors only know their platform.** They never talk to S3, Postgres or the network directly. They use the Fetcher and return a Result.
6. **Politeness is global.** Every request to a host goes through that host's budget in Postgres, no matter which worker sends it.
7. **Never mark doubtful work as done.** Validate every response. If in doubt, return `RETRY` or `BROKEN`, never `DONE`.
8. **Everything has provenance.** Every raw file traces back to a fetch (URL, time, task, connector version) or to a person (manual or records-request ingest, with their name and a note).
9. **The as-of date is config.** One setting, `BACKFILL_AS_OF`.
10. **Boring technology.** Postgres, S3, Iceberg, Python. No Kafka, no Temporal, no Spark in this project. Add them later only if a measured problem demands it.

## Stack and conventions

- Use Python 3.12 and uv. Keep the package in `src/permits`.
- Use Typer for the `permits` CLI and pydantic-settings for configuration.
- Use httpx for HTTP. Use Playwright only in the browser lane.
- Use psycopg 3 for Postgres and plain SQL in Alembic migrations.
- Use boto3 for S3 and pyiceberg with pyarrow for Iceberg.
- Use structlog for JSON logs and prometheus-client for metrics.
- Use pytest with respx for HTTP mocks and hypothesis for property tests.
- Use ruff for linting and formatting. Use mypy with strict checking for `src/permits/core`.

## Testing rules

- Unit and fixture tests never touch the network.
- Only smoke tests marked `live` may contact real sites. Use the default request rate.
- Before committing a fixture, replace personal data, including names, phone numbers, and emails, with fake values.

## Definition of done

- ruff, mypy, and pytest pass.
- Tests cover new behavior.
- Update the docs when behavior changes.

## Never

- Never upload to `raw/` without `If-None-Match: *`.
- Never delete objects under `raw/`.
- Never hard-code the value of `BACKFILL_AS_OF`. Read it from configuration.
- Never access S3, Postgres, or the network directly from a connector. Use the Fetcher.
- Never automate around CAPTCHAs or logins. Return `BLOCKED` when either prevents access.
- Never mark a doubtful response `DONE`. Return `RETRY` or `BROKEN` when validation is inconclusive.

## Principles

- DRY. Give each rule one authoritative implementation.
- YAGNI. Add options, flags, and abstractions only when a current requirement needs them.
- KISS. Choose the simplest solution that meets the requirement. Prefer deleting code to adding it.

## Patterns

Use a pattern from [Refactoring Guru's design patterns](https://refactoring.guru/design-patterns) only when it removes duplication or replaces a growing conditional.
Name the pattern in the PR description. If it shapes a module boundary, also name it in `docs/ARCHITECTURE.md`.

- **Strategy** selects among per-platform connectors, finders, or behaviors in a policy table.
- **Template Method** keeps the steps of a run in one place. The `run_window` helper delegates counting and export to the connector.
- **Adapter** puts third-party APIs behind project interfaces.
- **Proxy** applies policy checks before a request reaches the network.
- **Chain of Responsibility** orders the validators and the steps in the discovery ladder.

## Code smells to reject in review

Reject changes that introduce these [Refactoring Guru code smells](https://refactoring.guru/refactoring/smells).

| Category | Smells |
| --- | --- |
| Bloaters | Long Method, Large Class, Primitive Obsession, Long Parameter List, Data Clumps |
| Object-Orientation Abusers | Switch Statements, Temporary Field, Refused Bequest, Alternative Classes with Different Interfaces |
| Change Preventers | Divergent Change, Shotgun Surgery, Parallel Inheritance Hierarchies |
| Dispensables | Duplicate Code, Dead Code, Lazy Class, Data Class, Speculative Generality, comments that explain unclear code |
| Couplers | Feature Envy, Inappropriate Intimacy, Message Chains, Middle Man |

## Coverage rules

- Never drop a record silently. Count every exclusion by reason in the source's Tier 1 evidence, including undated rows, rows after `BACKFILL_AS_OF`, and skipped links.
- Keep raw snapshots whole, including undated and post-cutoff rows. Apply the cutoff to requested date windows and leave snapshot date filtering to the parser.
- If one item fails, record the failure and continue with the remaining items unless the escalation policy requires stopping the source.
- Route every automated network request for discovery and collection through the Fetcher so host politeness, applicable robots.txt rules, and response validation apply.

## Bug workflow

Reproduce the bug with a regression test. Run it and confirm it fails for the reported behavior before changing the code. Fix the bug and rerun the test.
