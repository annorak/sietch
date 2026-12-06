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
the configured host interval, normally 200 ms. The first arrival is the shared
robots.txt refresh. The gate includes it in the spacing check, requires exactly
one refresh per origin, and checks that every worker sent a content request.
Scenarios cover ordinary requests, same-host redirects, transport retries,
a stalled sender, and a killed sender. The retry scenario requires two extra
requests, and the redirect scenario requires two requests per fetch.

The clock-skew regression uses two independent database-backed Fetchers and a
one-second host interval. After the first request completes, only the later
sender's wall clock moves two seconds ahead. The test also runs with no offset,
aligns its baseline clock with Postgres, and checks actual portal arrivals. It
uses sequential requests so sender ordering does not depend on process scheduling.

The database-clock-step regression moves only the fixture host's `next_slot_at`
back two seconds between two real Fetcher requests. This simulates a forward
database-clock step for the budget comparison, without taking an advisory lock
during the update. The portal arrivals must still be at least 950 ms apart.

Each worker keeps one `Hosts(...).sending()` scope open across its Fetchers.
That scope owns a dedicated Postgres connection and a background cooldown thread.
The Fetcher commits `request_in_flight` before sending. After response headers
arrive, it records the next allowed time and keeps the advisory lock for a full
host interval measured by a monotonic timer. Only then does the background thread
clear the marker and release the lock. Response bodies and requests to other
hosts can proceed during the cooldown. Contending workers queue on a second
per-host advisory lock so that one worker at a time can take over an expired
cooldown. The queue test starts eight senders behind one owner and checks that
each receives its turn within the shared wait limit.

Shutdown closes the dedicated connection without waiting for unfinished
cooldowns, leaving their markers set. A replacement sender waits a fresh full
interval before clearing an abandoned marker. Intervals longer than 60 seconds
run in the background while the task is postponed. Repeated deferrals keep the
same postponement time. Lock contention is bounded by 60 seconds and raises
`HostBusyError` without consuming a task attempt.

Apply migration `0004_host_send_gate` before starting these workers. Drain all
workers using earlier send protocols, including those that release the lock at
response headers, before deploying the monotonic cooldown implementation. For
rollback, drain these workers before starting an older version. Keep the additive
column during rollback and drop it only after no worker requiring it remains.
