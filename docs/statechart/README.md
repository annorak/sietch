# Task lifecycle

Below the escalation threshold, an inaccessible PDF ends one download. Its siblings stay claimable. A failed root listing, or ten consecutive item failures with the same outcome on one source, can stop the source. The queue must then close its outstanding work in the same transaction. [Task model](TaskLifecycle.tla) · [Source streak model](SourceStreak.tla)

The diagrams describe the intended queue. The current implementation and its contracts are in [Queue](../../src/permits/db/queue.py), [PROJECT §9.3](../../PROJECT.md#93-what-the-framework-does-with-each-outcome) and [§9.7](../../PROJECT.md#97-the-task-queue-in-postgres).

The original liveness counterexample takes two steps. Claim a root listing, then finish it as `BROKEN` with a sibling PDF still ready. Replaying it against PostgreSQL leaves the PDF at zero attempts. Claim returns no task and reap finds no expired lease. The `source_stopped` transition below closes that sibling even if the source is never repaired.

```mermaid
stateDiagram-v2
    [*] --> Ready : enqueue with fixed source or item scope
    Ready --> Running : worker claims a due task on an active source
    Running --> Done : DONE
    Running --> Split : SPLIT with children
    state AccessBlock <<choice>>
    Running --> AccessBlock : confirmed block or third consecutive plain 403
    AccessBlock --> Blocked : source scope
    AccessBlock --> Dead : item scope
    Running --> Dead : gone, broken or budget exhausted
    Running --> Backoff : retry with attempts left
    Running --> Backoff : plain 403 number one or two with attempts left
    Backoff --> Ready : retry becomes due
    Running --> Ready : reap expired lease with attempts left
    Running --> Backoff : host busy, refund claim until next slot
    Running --> Ready : transfer to browser and refund claim
    Ready --> Cancelled : source stops
    Backoff --> Cancelled : source stops
    Running --> Cancelled : sibling stops source
    state "Dead with source_stopped reason" as Cancelled
    Done --> Ready : operator reopens
    Dead --> Ready : operator retries or reopens
    Blocked --> Ready : operator reopens after access review
    Cancelled --> Ready : operator recovers after source reactivation
```

`Backoff` is a ready row with a future due time. A plain 403 is an HTTP 403 whose page has no recognized login or challenge. The third consecutive plain 403 on the task resolves to `BLOCKED`. Its scope determines whether the task becomes `dead` or `blocked`. A recognized login, challenge, 401 or robots denial resolves to `BLOCKED` immediately. If the first or second plain 403 uses the last attempt, record exhaustion. The diagram omits heartbeats, time passing during a lease, and stale finishes.

```mermaid
stateDiagram-v2
    [*] --> Active
    Active --> Active : item DONE or SPLIT clears the streak
    Active --> Active : different item failure starts a streak at one
    Active --> Active : matching failures two through nine
    Active --> Stopped : source GONE, BLOCKED or BROKEN, or tenth matching item failure
    Stopped --> BlockEffects : blocked, mark linked cells and draft requests
    Stopped --> BrokenEffects : broken, notify with triggering task ID
    Stopped --> NoPublisher : gone, no publishing issuer
    Stopped --> FinderTasks : gone, issuer has usable finder routes
    Stopped --> Pending : gone, issuer has no usable finder route
    Pending --> FinderTasks : discovery enqueues the episode when routes exist
```

The possible item streaks are `gone`, `blocked`, `broken` and `exhausted`. The tenth exhausted item stops the source as `broken`. A source-scoped task that exhausts its own retry budget becomes dead and leaves the source status alone, as in §9.3. Count terminal item outcomes in commit order. A nonterminal retry, refunded claim, stale finish or sibling cancellation contributes no item outcome. Reactivation preserves the streak, so another matching failure in the same streak cannot issue the stop again.

## What TLC checks

TLC checked 4,756 distinct states in `TaskLifecycle` and 5,917 in `SourceStreak`. Both configurations passed. Temporary mutations confirmed that the rules catch a stranded ready sibling, a source stop on the first item failure, blocking on the second plain 403, escalation on the ninth matching item, dropping a pending loss, and failing a `GONE` finish when no route exists.

| Checked rule | Production enforcement required |
|---|---|
| `ScopeIsFixed` | `TaskSpec` supplies scope at enqueue. `Queue._insert_tasks` persists it. Claims, retries, deduplication and operator recovery retain it. |
| `StopPolicy`, `DeadTaskHasReason` | `Queue._stop_source` applies the triggering verdict. Siblings closed by that stop record `source_stopped` and its trigger. Finish/reap retain the actual failure reason on the task that failed. |
| `ItemFailureIsLocal`, `ItemFailureIsolation` | `Queue.finish` and final `Queue.reap` write an item failure to the task. Only a threshold crossing can call `_stop_source` for an item. |
| `StreakShape`, `StreakFollowsCompletions`, `EscalatesOncePerStreak`, `StopEffectsOnce` | Constrain the source count to 0..10, with no failure kind at zero. Under the source-row lock, finish/reap apply one accepted terminal result, reset on item success, and stop the source on the transition from nine to ten. Source effects commit with that transition. |
| `ForbiddenPolicy`, `AttemptsBound` | `Queue.finish` checks the durable plain-403 count and claimed attempt. `claim` increments below the cap. `postpone` and `move_to_browser` refund an owned claim, and explicit recovery starts a fresh budget. |
| `FinishTotal`, `CompletionsEnabled`, `OneFinishPerClaim`, `OwnedFinish` | For each valid outcome and source state, an owned finish has a defined result. A claim can finish during an operator pause. A cancelled, reassigned, or duplicate finish returns false before applying effects. `_rediscover_issuer` handles a missing route as durable work. |
| `StoppedSourceHasNoOpenTask`, `EveryTaskEnds`, `RunningEventuallyEnds` | `_stop_source` closes ready and running siblings. Claim, enqueue, reaper, refunds and recovery serialize with that stop. A claim deadline fences heartbeats, refunds and finishes. The reaper accounts for expired attempts. |
| `ActiveSourceAtClaim`, `TerminalOnlyByReopen`, `RecoveryScope` | Claim requires an active source. Only explicit recovery can reset eligible terminal rows. Retain split parents and require a runnable source before returning a row to ready. |
| `DeliveryCount`, `DurableRediscovery`, `PendingEventuallyQueued` | `_rediscover_issuer` binds a loss episode to its issuer. A discovery transaction locks the pending episode, enqueues all finder jobs under its original ID, and acknowledges it after insertion. A second pickup cannot create a second batch. |
| TLC deadlock check | Idle workers can poll, stale finishes can return false, and discovery can wait for a route. These are valid idle states. Task and rediscovery progress have separate liveness checks. |

The task model follows one task with two workers, four attempts, a two-tick lease and a three-tick claim deadline. A sibling's source stop can cancel the task before or after claim. For an item finish, this model explores both sides of the escalation threshold. The source model checks exactly which serialized completion crosses that threshold. The diagrams omit independent operator holds and repairs.

Eventual task completion assumes the clock and reaper advance, temporary holds end, eligible work gets a worker, and refunds eventually give way to an attempt that finishes or expires. A failed source can stay stopped forever. Pending rediscovery eventually dispatches if a usable route becomes continuously available and discovery serves eligible work. TLC models valid result payloads and atomic database transactions. Network availability, database failures, connector parsing, coverage arithmetic and reuse of a worker ID while its previous finish is still in flight need separate integration coverage.

## Code changes for the implementation

This checklist records the changes identified against the queue at migration `0011_manifest_change`. The current behavior is documented in [PROJECT §9.3](../../PROJECT.md#93-what-the-framework-does-with-each-outcome) and the [task scope inventory](../connectors/README.md).

1. **Persist scope and counters.** Add an Alembic revision after `0011_manifest_change` in `src/permits/db/migrations/versions/`. Store required `source|item` scope and a plain-403 counter on each task. Store the last terminal item failure kind and a count capped at ten on each source. Make the counters start at zero. Record the trigger task and reason for source-stop cancellations. Add durable pending rediscovery keyed by loss episode, including issuer and trigger task. Update typed `TaskSpec`, `Task` and `Source` readers in `src/permits/core/models.py`. Remove `Result.failure_scope` and its catalog overrides.
2. **Set scope at every producer.** Use the table below for both new tasks and the migration. Keep the existing task identity `(source_id, kind, params_hash)`. Deduplication must preserve the first scope. Update every `TaskSpec` call, including fixture factories. Drain old producers and workers for the backfill. Classify legacy rows by platform, kind, parameters and parent provenance, and report ambiguous rows for review before enforcing `NOT NULL`. Fix existing open rows on failure-stopped sources with an explicit cancellation reason. Preserve terminal history and raw fetches. Rollback requires draining the new writers and retaining outstanding rediscovery work.
3. **Classify 403s before discarding the body.** In `src/permits/fetch/fetcher.py`, `_receive` currently calls `_classify` before reading streamed bytes. Inspect the 403 response under existing download limits, reusing the login/challenge recognition in `fetch/validators.py`. Propagate a typed plain-403 signal through `fetch/errors.py`, `worker/outcomes.from_fetch_error`, `worker/runtime._finish_task` and connector-local error translation, especially `CatalogFinder.run`. Count at most once per owned attempt. A committed result other than plain 403 clears the task's 403 count. Postpone, browser transfer and lease expiry supply no new HTTP observation. Reopen clears the count. Use `_retry_delay` for the first two. Emit the resolved outcome in worker metrics and logs.
4. **Serialize source outcomes.** In `src/permits/db/queue.py`, make finish/reap take the source lock before task locks, including issuerless sources and queues without a completion callback. Lock the current database rows, then check ownership before changing outcomes, counters, candidates or side effects. Keep the counters independent of the host breaker in `db/hosts.py`. Retain valid catalog candidates on item-local partial failures. In `_stop_source`, finish the triggering task, close outstanding siblings as `dead` with a `source_stopped` reason, stamp `finished_at`, clear owners and leases, then apply existing source effects once. Record the original failure separately from sibling cancellations.
5. **Close races with producers and recovery.** Coordinate `claim`, `_insert_tasks`, `finish` child insertion, `reap`, `postpone` and `move_to_browser` with source stop. Guard all routes that create ready rows, including `cli/recovery.recover_tasks` and `cli/source_operations.verify_source` and `plan_source`. A new task requires an active source. Restore a completed source as part of a successful replan/reopen. A broken, blocked or gone source needs explicit repair/reactivation before reopening selected tasks. Preserve a deliberate operator pause. A late finish returns false and inserts no children. Ensure `checks/tier1.run_tier1` retains the source-stop verdict and records separate exclusion counts by item failure and cancellation reason.
6. **Finish loss episodes durably.** Replace the missing-route exception in `Queue._rediscover_issuer`. Validate `issuer_task.kind` and `host` at configuration entry. Handle unusable legacy routes during lookup. If the publishing issuer has no usable route, insert its pending episode in the same transaction as the source stop. With usable routes, enqueue once per finder under a shared, stable episode ID. With no publisher, finish the source transition directly. Add a pending-work reconciler alongside `Queue.reconcile_candidates`. Run it after finder registration in `cli/discover.py` and on a recurring discovery pass so existing workers pick up new routes. Concurrent scans and restarts must replay the same deduplication keys. Keep the pending row until the enqueue transaction commits.
7. **Update the contract and reproduce the regressions.** Revise `PROJECT.md` §§9.3, 9.6 and 9.7. Keep required notes, split children, and verification evidence validated at the connector/result boundary before applying a queue transition. A malformed result needs an observable failure. Do not turn a database error into a successful finish.

| Producer under `src/permits/` | Scope assigned at creation |
|---|---|
| `connectors/listing.py`, `pdf_listing.py`, `html_table.py`, `directory_index.py` | First page and root directory are source scope. Continuation pages, nested directories and individual files are item scope. |
| `connectors/ckan.py`, `bulk_file.py`, `core/bulk_files.py` | A root package, directly declared single bulk file or multi-file plan has source scope. Each CKAN resource and each file emitted by a multi-file plan has item scope. |
| `connectors/{socrata,arcgis,accela,accela_portal,energov,opengov,mock,window}.py` | A whole-source query has source scope, including an initial window covering the full configured history. Module windows, split windows, object-ID partitions, paginated export children and detail tasks have item scope. A root schedules multi-page exports in item partitions, retaining the original count for Tier 1. |
| `discovery/finders/{catalogs,registry}.py`, `cli/discover.py`, `db/queue.py` | Each catalog query, cursor, registry entry or issuer search is item scope, including the initial catalog query. |
| `db/discovery.py`, `discovery/verify.py` | A probe owned by a collection source is source scope. A candidate probe under the shared `discovery-verify` queue concerns one candidate. Give that task item scope and preserve candidate-specific verification evidence and access decisions in `apply_verification`. |

Use offline HTTP fixtures in `tests/test_fetcher.py`, `test_validators.py` and `test_worker_runtime.py` for plain 403s, a recognized challenge, robots denial, an interrupted 403 streak and exhaustion before the third 403. Add PostgreSQL tests in `test_queue.py` for two PDF siblings, source-stop cancellation of ready and in-flight tasks, duplicate finish, the ninth/tenth boundary, changed failure kinds, success resets, exhausted leases, and two concurrent finishers. Check cell drafts, notifications, rediscovery and cancellation reasons directly. Extend `test_discovery_queue.py` and `test_discovery_end_to_end.py` for missing/malformed routes, later registration, duplicate pickup, and restart. Check legacy scopes in `test_migrations.py`, operator recovery in `test_operations.py`, and coverage in `test_tier1.py`. Connector fixture tests should assert the emitted scopes on roots and children.

## Reproduce the checks

From this directory, set `TLA2TOOLS` to the path of the installed TLC jar. Each command uses a fresh state directory.

```sh
java -cp "$TLA2TOOLS" tlc2.TLC -workers 1 -metadir "$(mktemp -d)" -config TaskLifecycle.cfg TaskLifecycle.tla
java -cp "$TLA2TOOLS" tlc2.TLC -workers 1 -metadir "$(mktemp -d)" -config SourceStreak.cfg SourceStreak.tla
```
