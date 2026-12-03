# Backfill operations

Run `permits` from the installed release. From a checkout, prefix it with `uv run --locked`. Set `DATABASE_URL`, the catalog, bucket, crawler identity and `BACKFILL_AS_OF` for the intended environment. Check the AWS account and Kubernetes namespace before changing a queue. In the examples, set the upper-case shell variables to the actual incident values.

## Start monitoring locally

From the repository root, start the monitoring profile. Compose starts Postgres and MinIO, applies migrations and provisions the read-only Grafana login.

```sh
docker compose --profile monitoring up -d --build
uv run --locked permits report progress
```

Open Grafana on the loopback address published by `docker compose port grafana 3000`. The **Permits** folder contains the six dashboards. For an existing Grafana, create datasources with UIDs `permits-postgres` and `permits-prometheus`, then import the dashboard JSON files. [Local login, alert routing and exporter configuration](../deploy/monitoring/README.md)

```sh
docker compose exec -T prometheus promtool check rules /etc/prometheus/alerts.yml
docker compose logs --tail=30 grafana prometheus
```

## Daily on-call check

1. Open **Backfill overview**. Compare completions per hour with yesterday. Inspect new dead tasks and sources that became broken, blocked or gone. Event history starts at migration 0009.
2. Open **Coverage** for active cell counts by status, level and state. Population weighting counts the issuer population once per applicable cell. Check missing population counts alongside percentages.
3. Open **Sources** for slow sources and the largest backlogs. The discovery and download ETAs cover the work currently in the queue. A blank ETA means the reporter lacks a measured rate.
4. Open **Hosts** for elapsed pauses, HTTP failure rates and the busiest hosts. Open **Storage** for daily retained raw bytes and objects, the oldest staged row, and reconciliation results. Storage dates are UTC object modification dates from the selected inventory.
5. Open **Records requests** for open requests, statutory deadlines, follow-ups and fees paid. List today's follow-ups with `permits requests due`.
6. Send three lines to the team channel with progress, problems and asks. Use the relevant playbook below for each new incident.

```sh
permits report progress
permits report coverage --permit-type building
permits report sources
permits tasks list --status dead --limit 50
permits hosts list
permits requests due
psql "$DATABASE_URL" -c 'SELECT checked_at, inventory_at, missing_objects, orphan_objects FROM ops_monitor_reconciliation'
```

The reporter commits one snapshot per UTC hour. A rerun in that hour returns the stored snapshot. Use `permits report coverage` for a fresh coverage query. To inspect a reporter execution, run `kubectl -n "$NAMESPACE" get jobs --sort-by=.metadata.creationTimestamp`, then `kubectl -n "$NAMESPACE" logs "job/$JOB"`.

## Alert response

| Signal | When to act | Response |
| --- | --- | --- |
| Committer lag | A staged row is older than 30 minutes, including rows already assigned to a batch | Page on-call. Follow P8. |
| Throughput stopped | Claimable work persists for 15 minutes with zero successful completions | Page on-call. Inspect ready tasks, held hosts and worker logs. |
| Missing raw objects | The latest published reconciliation found any missing object | Page on-call at severity 1. Preserve the comparison and its inventory cutoff. Check object versions and recent writer activity with the storage owner. |
| Worker crash loop | A worker container restarts at least three times in 15 minutes | Page on-call. Inspect the previous container log and the termination reason. |
| Dead task spike | More than 500 transitions to dead in the last hour | Open a ticket. Group failures by source and outcome. Follow P1. |
| Host paused too long | A current host pause has lasted over six hours | Open a ticket. Check the incident note before releasing the hold. Follow P5 or P12. |
| Postgres pressure | CPU above 80% for 15 minutes or storage over 80% used | Open a ticket. Page when both apply to the same database. Check active queries, disk growth and remaining space. |
| Complaint or legal notice | Any mail to the crawler contact address, including aliases | Configure the mailbox to retain the message and page the crawler owner on receipt. Test the rule with an internal message before enabling collection. Follow P5 or P12. |

```sh
permits tasks list --status ready --limit 50
kubectl -n "$NAMESPACE" get pods
kubectl -n "$NAMESPACE" logs "$POD" -c worker --previous
kubectl -n "$NAMESPACE" describe pod "$POD"
```

## Incident playbooks

### P1. Diagnose a dead task

```sh
permits tasks show "$TASK"
permits fetches --task "$TASK"
```

Read the outcome, attempts, last error and saved responses. Use the task, source or issuer filter to narrow an Iceberg search. The fetch limit caps the number of rows printed. If the outage has ended, run `permits tasks retry "$TASK"`. Use P2 for a connector or page change and P3 for a missing source. Keep the task ID and fetch history.

### P2. Repair a broken source

```sh
permits sources show "$SOURCE"
permits sources replay "$SOURCE" --task "$TASK"
```

Replay uses saved bytes and the current connector. Use a read-only diagnostics session. For a fresh sample, select the corresponding source and task in staging. Use its normal workers, host budget and crawler identity. Perform these commands against the **staging** database and bucket, then inspect the newly fetched response.

```sh
permits hosts list
permits sources resume "$STAGING_SOURCE"
permits tasks retry "$STAGING_TASK"
permits tasks show "$STAGING_TASK"
permits fetches --task "$STAGING_TASK"
```

Remove personal data before saving the sample as a fixture. Fix the connector, increment its version and run `uv run --locked python tests/verify_connector.py "$PLATFORM"`. After the reviewed fix is deployed, recover the affected production work.

```sh
permits sources resume "$SOURCE"
permits tasks retry --source "$SOURCE" --outcome broken
```

### P3. Find a moved or missing source

```sh
permits fetches --source "$SOURCE" --limit 10
permits discover issuer "$ISSUER"
```

Check the final URLs and issuer homepage. Use P10 for a verified replacement and retain the old source as gone. If the online history is missing, document the gap and draft a request using P4.

### P4. Handle a login or CAPTCHA

Confirm the barrier in a normal browser. Keep automated collection blocked. A person can obtain an authorized public bulk export under the site's terms. Record its provenance.

```sh
permits manual ingest --issuer "$ISSUER" --permit-type "$TYPE" --file "$FILE" --how "$ACQUISITION_NOTE"
```

For missing records, draft a letter and ask the agency about bulk access. Review the letter, send it through the approved channel, then record the filing with its exact letter.

```sh
permits requests new --issuer "$ISSUER" --types "$TYPE" --from "$FROM" > "$LETTER"
permits requests file "$REQUEST_ID" --channel email --letter "$LETTER"
```

### P5. Respond to rate limiting or a complaint

For rate limiting alone, apply a timed pause, record the incident and reduce the rate. Allow at least 24 hours before collection resumes.

```sh
permits hosts pause "$HOST" --hours 24 --reason "$INCIDENT"
permits hosts set-rate "$HOST" --min-interval-ms 5000
```

For a complaint, omit the expiry. The hold stays in force until the agency agrees to resume. Reply within one business day, identify the crawler, apologize and offer slower collection or a bulk export. Record the agreement in the resume reason.

```sh
permits hosts pause "$HOST" --reason "$INCIDENT"
permits hosts set-rate "$HOST" --min-interval-ms 5000
permits hosts list
# After the agency agrees:
permits hosts resume "$HOST" --reason "$AGREEMENT"
```

### P6. Resolve a one-day result cap

```sh
permits tasks show "$TASK"
permits sources replay "$SOURCE" --task "$TASK"
```

Check whether the platform can split by permit type, status or permit number. Verify the smaller slices with the connector fixture suite under P11. If no split preserves completeness, keep the slice broken, record the cap and request an export under P4.

### P7. Reopen a false success

Fix the validator and add the archived bad response as a fixture. After deploying the fix, reopen the affected inclusive date range. If work is running, pause the source, let existing claims finish, then reopen and resume it.

```sh
permits tasks reopen --source "$SOURCE" --from "$FROM" --to "$TO"
permits tasks list --source "$SOURCE" --status ready
```

Reopening selects completed, dead and blocked work on eligible sources. It preserves split parents and uses each child's own or inherited date window. For a source with undated files, review the full-source command in P9. Reopening clears stale result counts and refreshes coverage. Existing manifest rows remain evidence of the earlier attempts. Review access before reopening a previously blocked task.

### P8. Diagnose committer lag

Find the latest committer job and inspect its Glue or Iceberg error. The following query identifies holders and waiters in the same database using the advisory-lock key from `permits.storage.staging`.

```sh
kubectl -n "$NAMESPACE" get jobs --sort-by=.metadata.creationTimestamp
kubectl -n "$NAMESPACE" logs "job/$JOB" -c committer
psql "$DATABASE_URL" -c "SELECT pid, granted, mode, pg_blocking_pids(pid) AS blockers FROM pg_locks WHERE locktype='advisory' AND database=(SELECT oid FROM pg_database WHERE datname=current_database()) AND objsubid=1 AND ((classid::bigint << 32) | objid::bigint)=31636739527898227"
permits commit --once --verbose
```

Use the committer identity for the last command. It prints its Postgres PID before waiting for the lock. Check that only the intended committer is scheduled. A retry recovers durable batches before claiming new rows. Preserve staging rows and existing Iceberg snapshots.

### P9. Rerun a source

```sh
permits sources replan "$SOURCE"
```

Planning adds missing tasks. For a deliberate full download, drain running claims, then run the following command. Resume a deliberately paused source after the reset.

```sh
permits tasks reopen --source "$SOURCE" --all
```

### P10. Add a source by hand

```sh
permits cells generate
permits sources add --issuer "$ISSUER" --platform "$PLATFORM" --config "$CONFIG_JSON" --cells "$CELLS"
permits sources verify "$SOURCE"
permits sources show "$SOURCE"
permits sources plan "$SOURCE"
```

Use the ID printed by `sources add`. Supply `--url` if the config has neither a single URL nor a base URL. Use comma-separated permit types in `CELLS` or `issuer_id:permit_type` for a different issuing authority. A discovery worker runs the probe. Wait for verification to succeed before planning.

### P11. Add a connector

Register the connector, its discovery fingerprint and platform terms. Add fixtures for the outcomes in Appendix B. Run the offline verification from the repository root.

```sh
uv run --locked python tests/verify_connector.py "$PLATFORM"
```

Run the platform's configured live smoke in staging at its default rate. Require fresh evidence from the intended source, review, then deploy. Requeue candidate verification with `permits sources verify "$SOURCE"`. The staging gate documents its environment and selection rules. [Connector smoke tests](../tests/README.md)

### P12. Handle a legal notice or takedown

Place an indefinite hold on **every** affected host, including redirect and file hosts. Pause each active source. Record the case ID and identify any in-flight requests. Review current holds.

```sh
permits hosts pause "$HOST" --reason "$CASE_ID"
permits sources show "$SOURCE"
permits sources pause "$SOURCE"
permits hosts list
```

Forward the original notice to counsel and the owner the same day. Preserve objects, versions and manifest rows. Counsel decides disposition. Any authorized raw deletion requires the break-glass process, two-person approval and a written reason.

## Production setup

1. Apply the foundation changes before the cluster changes. Use separate staging and production accounts and refresh the foundation's `cluster_inputs` output. The reconciler uses the restricted Athena workgroup and the completed S3 Inventory delivery. The `permits-<environment>-replay-read` policy is for the approved human diagnostics role. Run replay as an unprivileged process in an isolated environment.
2. Apply migrations before rolling out the new workloads. Drain all old workers before applying an indefinite hold. Older workers do not recognize that field. Keep holds in place through rollback by stopping collection until all workers enforce them.
3. Run `psql "$ADMIN_DATABASE_URL" -v ON_ERROR_STOP=1 -f deploy/monitoring/provision-readers.sql`. Provision separate login roles, store credentials in AWS Secrets Manager and rotate them quarterly. Use TLS with `sslmode=verify-full` and the RDS CA. Grant the Grafana login `permits_monitor` and the metrics login `permits_metrics_reader`. Keep the local login bootstrap and local Grafana settings confined to Compose.
4. Supply the workload database Secrets named in the manifests. Grant the hourly reporter login `permits_reporter`. The reconciliation login needs schema usage and INSERT on `ops_reconciliations`. Configure `S3_INVENTORY_BUCKET` in `permits-config`. The weekly job runs `permits reconcile --publish`. It saves exact mismatch counts before exiting 1 for missing objects. Its log shows up to 100 example keys and the Athena URI of the complete report. A failed comparison leaves the previous measurement available. Check `checked_at` and `inventory_at` on the latest reconciliation when evaluating storage totals.
5. In your private monitoring stack, scrape the annotated worker and ops-metrics pods. Configure kube-state-metrics for container restart totals. Configure the CloudWatch exporter for RDS CPUUtilization and FreeStorageSpace with the DBInstanceIdentifier dimension. Update the storage denominator if you resize the 100 GiB RDS volume. Keep the Grafana and Prometheus endpoints private.
6. Route `severity=page` to the on-call pager and `severity=ticket` to the ticket receiver in both Grafana and Alertmanager. Supply contact secrets through the deployment secret store. The local receivers log test notifications. Verify production routing with the on-call owner before enabling collection.
7. Confirm encrypted storage, CloudTrail raw write/delete events, S3 versioning, RDS point-in-time recovery and image scanning in the target account. Use the locked release image. Workers keep conditional upload access; only the committer writes the warehouse. [Infrastructure deployment and recovery](../infra/README.md)
