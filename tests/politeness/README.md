# Run the global politeness checks

Start the local Postgres service and run the checks from the repository root.
The tests create and drop isolated databases. They start a local mock portal and
use real Fetcher requests and Postgres host budgets. S3 writes and manifest staging
are stubbed because these checks measure request spacing.

Run the full profile with ten processes and ten fetches per process per scenario.
These are also the defaults when the scale variables are omitted.

```sh
PHASE2_EXIT=1 PHASE2_POLITE_WORKERS=10 PHASE2_POLITE_REQUESTS=10 PYTHONPATH=src:tests uv run pytest -s tests/politeness
```

Use three processes and three fetches per process for CI.

```sh
PHASE2_EXIT=1 PHASE2_POLITE_WORKERS=3 PHASE2_POLITE_REQUESTS=3 PYTHONPATH=src:tests uv run pytest -s tests/politeness
```

Every scenario checks the portal's monotonic arrival timestamps against 95% of
the configured host interval, normally 200 ms. The request log must contain
every worker's ID.
Scenarios cover ordinary requests, same-host redirects, transport retries,
a stalled sender, and a killed sender. The retry scenario requires two extra
requests, and the redirect scenario requires two requests per fetch.

The clock-skew regression uses two independent database-backed Fetchers and a
one-second host interval. After the first request completes, only the later
sender's wall clock moves two seconds ahead. The test also runs with no offset,
aligns its baseline clock with Postgres, and checks actual portal arrivals. It
uses sequential requests so sender ordering does not depend on process scheduling.

The Fetcher holds a Postgres session advisory lock until response headers arrive.
It commits `request_in_flight` before sending and clears the marker when it
records the next allowed time. A replacement sender that finds an abandoned
marker waits one fresh host interval. Normal response bodies can stream after
the lock is released. Lock contention is bounded by 60 seconds and raises
`HostBusyError` without consuming a task attempt. Future budgets retain their
exact postponement time and repeated deferrals do not reserve more slots.

Apply migration `0004_host_send_gate` before starting new workers. Drain old
workers before enabling the new sender. Old workers ignore the advisory lock,
so mixed old and new senders cannot enforce this invariant. For rollback, stop
new workers before starting old workers. Keep the additive column during the
rollback and drop it only after no new worker remains.
