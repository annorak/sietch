# Task lifecycle

[Queue SQL, §9.7](../../PROJECT.md#97-the-task-queue-in-postgres) and [outcomes, §9.3](../../PROJECT.md#93-what-the-framework-does-with-each-outcome) define the transitions.

| TLC rule | SQL that enforces it in §9.7 |
|---|---|
| `TerminalOnlyByReopen`, `RecoveryScope` | Only operator recovery can reset a terminal task to ready. Retry selects dead tasks. Reopen selects done, dead and blocked tasks, retains split parents, and rejects blocked or gone sources. |
| `AttemptsBound` | Claim checks `t.attempts < t.max_attempts` before incrementing. Postpone refunds one attempt on an owned running row. Reopen sets `attempts = 0`. |
| `OneFinishPerClaim`, `OwnedFinish` | Finish requires `worker_id = %(worker_id)s AND status = 'running'`, clears ownership and changes status in the same update. Zero returned rows rolls back the transaction. |
| `RunningEventuallyEnds` (liveness) | Claim fixes `claim_deadline`; heartbeat caps `lease_until` with `LEAST(..., claim_deadline)`. A recurring reaper releases running rows where `lease_until < now()`. The model assumes time advances and a continuously eligible row is eventually reaped. |
| `ActiveSourceAtClaim` | Claim requires an active source. Recovery reactivates a completed source and preserves a paused or broken source's status. |

```mermaid
stateDiagram-v2
    [*] --> ready
    ready --> running : claim when active, due, and attempts remain
    running --> running : heartbeat up to claim deadline
    running --> running : stale finish returns zero rows
    running --> done : DONE
    running --> split : SPLIT
    running --> blocked : BLOCKED
    running --> dead : BROKEN or GONE
    running --> ready : RETRY with backoff or expired lease reaped
    running --> dead : RETRY or reap at attempt limit
    running --> ready : postpone until due and refund attempt
    done --> ready : reopen
    blocked --> ready : reopen
    dead --> ready : retry or reopen
```

The model tracks one task and two distinct, serial workers as in §9.8. Each can resubmit its last finish until it claims again. Reaping keeps the old worker's request available. If A expires and B claims the task, A's finish must affect zero rows. The finish count resets only when that worker starts its next claim. Reuse of a worker ID while an older request with that ID is still in flight requires a separate ownership guarantee.

The fixture allows two attempts, a two-tick lease and a three-tick claim deadline. Zero is exactly due; a negative lease is expired. Retry and postpone represent any future timestamp by a delay that a tick clears. The diagram omits ticks and independent source changes. Child rows, host scheduling and downstream side effects are outside this one-row model.

From this directory, point `TLA2TOOLS` at the TLC jar and run:

```sh
java -cp "$TLA2TOOLS" tlc2.TLC -workers 1 -metadir "$(mktemp -d)" -config TaskLifecycle.cfg TaskLifecycle.tla
```
