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
permits review list
permits tasks list --status dead --limit 50
permits hosts list
permits requests due
psql "$DATABASE_URL" -c 'SELECT checked_at, inventory_at, missing_objects, orphan_objects FROM ops_monitor_reconciliation'
```

The reporter commits one snapshot per UTC hour. A rerun in that hour returns the stored snapshot. Use `permits report coverage` for a fresh coverage query. To inspect a reporter execution, run `kubectl -n "$NAMESPACE" get jobs --sort-by=.metadata.creationTimestamp`, then `kubectl -n "$NAMESPACE" logs "job/$JOB"`.

## Generate the M1 sign-off report

Use the operator connection for the backfill. Apply migrations and finish manifest commits before running the checks. Set `BACKFILL_AS_OF` to the cutoff used by the crawl.

```sh
uv run --locked alembic upgrade head
permits commit
permits checks run --tier 1
permits checks run --tier 2 --bps-seed annual-units.csv
permits reconcile --publish
permits report signoff --output signoff.md
```

Run the report even if a check fails. It writes Markdown and exits 1 while any criterion is red. Without `--output` it prints the same report to stdout. Rerun after correcting the evidence. A green report goes to the owner for approval.

Finalize all staged fetches before running Tier 2. A later manifest batch invalidates earlier Tier 2 measurements across the archive.

### Configure a source's structured records

Store the reviewed field mapping under `tier2` in the source configuration. This CSV example selects successful crawler file downloads and compares permits with annual housing-unit totals.

When the publisher uses more than one numbering system, declare an independently documented exception under `number_gaps.nonsequential` with its `pattern` and `reason`. Tier 2 reports the number of excluded records. Numbers outside both patterns still fail validation.

```yaml
tier2:
  format: csv
  task_kinds: [file]
  request_params: {}
  permit_id_field: permit_number
  issued_date_field: issued
  number_gaps:
    applicable: true
    field: permit_number
    pattern: '^B-([0-9]+)$'
    reset_each_year: false
  bps_benchmark:
    applicable: true
    type_field: work
    new_residential_values: [New residential]
    housing_units_field: units
    scope: complete_place
    scope_reason: The issuer publishes all new residential building permits in this file.
```

Use one numeric capture group for the sequential part of a permit number. Set `reset_each_year` for annual sequences or supply `group_fields` for independently numbered series. Only interior gaps between observed endpoints can be measured. A missing fraction of exactly 2% requires investigation.

For JSON, set `format: json`. Use `records_path: [features, attributes]` to read ArcGIS feature attributes and `issued_date_format: epoch_ms` for millisecond dates. For Socrata record arrays, use `records_path: []` and `request_params: {"$select": "*, :id"}` to exclude count responses from the same window. Use `permits fetches` to inspect the source's archived request parameters before choosing a selector.

The annual seed is a CSV with the header `issuer_id,year,housing_units` and one nonnegative integer total per place and full calendar year. Match the issuer IDs to the BPS place registry. Keep the Census release and the normalized CSV with the evidence for the run. Each benchmark records the seed SHA-256. The benchmark sums housing units for distinct new residential permits. For a source covering multiple BPS places, specify `issuer_id_field` containing the matched issuer ID. An applicable source without a complete year or required seed row needs review. If a BPS place has no usable type field, record `bps_benchmark: {applicable: false, reason: ...}` with the source-specific reason.

Inspect the stored comparison and permit sample with `permits sources show "$SOURCE"`. Investigate a difference over 20% using the sampled permits and their raw hashes. If Census reports zero units, any observed units require investigation. The report lists up to 100 permit examples from discrepant place/years and up to 100 missing number ranges. Document the investigation or the sequence-gap explanation on the specific failed check. Existing waiver fields are `completeness_checks.waived_by` and `waiver_reason`. Use the reported `check_id` when recording a waiver. A later run produces a new result.

### Supply review decisions

Use the failure event ID shown in the report when accepting a dead task. A failure that predates event tracking has `failure_event_id: null`. A later failure gets a new event ID and needs its own decision.

After a source drains, open the `task_states` check to see its unresolved task IDs and exclusion counts. A cell's `evidence.tier1.missing_items` lists each missing item's parameters and failure reason by source. Accepting the dead task at signoff retains the partial cell and its evidence.

Run `permits report signoff --review review.yaml --output signoff.md` to include human evidence. The review's `backfill_as_of` must match the configured cutoff. Supply only decisions someone has made. The report accepts a filed request or a written decision for each blocked, partial, or no-online-source cell. A draft alone leaves the cell red.

For a bulk source with a known limitation, record the missing history or omitted records in `bulk_review.history_gap`. Supply `date_from` and `date_to` only for a documented interval. Tier 1 checks that a successful file task exists for each declared URL and format. The source can finish while the linked cell remains `partial`. The cell retains the limitation when checks rerun. Review the combined sources and resolve each recorded gap when additional records establish full coverage.

Use `permits requests new --issuer "$ISSUER" --types "$TYPE" --all-history` to draft a request from the earliest available record through the cutoff. The tracker leaves the start date open. A complete receipt for the whole request can satisfy that range. The command creates a local draft for coordinator review.

```yaml
backfill_as_of: 2024-12-31  # Example only. Use the crawl's configured cutoff.
coverage:
  publication:
    published_by: Example reviewer
    location: reports/2024/coverage.md
  federal_online_scope:
    reviewed_by: Example reviewer
    evidence: reviews/federal-publishers.md
    note: Checked source links and offline classifications against the agency inventory.
  target_misses:
    - metric: building_population
      reviewed_by: Example reviewer
      reason: Two high-population issuers supplied only paper records.
      evidence: reviews/building-coverage.md
dead_task_acceptances:
  - task_id: 123
    failure_event_id: 456
    reviewer: Example reviewer
    reason: The publisher retired the endpoint and confirmed the records were lost.
decisions_not_to_file:
  - issuer_id: example-city
    permit_type: building
    reviewer: Example reviewer
    reason: The agency supplied a written determination for this permit type.
```

The coverage table measures all six section 5.4 targets. Document each miss under its own metric, one of `building_population`, `federal_online`, `federal_state`, `tier1`, or `precision`. All expected cells must have final statuses. Each failed required check needs its own written disposition.

For the precision target, add `coverage.precision_audit` with `reviewed_by`, `evidence`, `sample_method`, and `samples`. Include 100 distinct sampled sources. Each sample records `source_id`, `issuer_id`, `permit_type`, `issuer_correct`, and `permit_type_correct`. The report checks each attribution against the active source-cell links.

The ledger line uses the latest published comparison. Either a missing object or an orphan blocks M1. Pending staging rows or a comparison that predates the final manifest batch also block M1. In production, wait for a completed S3 Inventory delivery covering that batch, then publish a fresh comparison. The first report after migration 0011 needs a new comparison.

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

If public access to the original gone or blocked source returns, use `permits sources resume "$SOURCE" --reason "$VERIFIED_CHANGE"`. The reason is stored in `ops_source_events`. Inspect the dead tasks, including siblings marked `source_stopped`, and reopen the work that is eligible again.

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

After deploying automatic planning, run `permits sources plan --all` to recover active sources that have no tasks. The command skips platforms disabled in this environment and reports how many tasks it added for each platform it checked. You can rerun it after an interruption.

After a connector version changes, use `replan` to add any tasks its new plan requires.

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
permits sources show "$SOURCE"
```

Use the ID printed by `sources add`. Supply `--url` if the config has neither a single URL nor a base URL. Use comma-separated permit types in `CELLS` or `issuer_id:permit_type` for a different issuing authority. A discovery worker runs the probe and plans the download tasks when it verifies the source. F1 registry entries follow the same path. Use `permits sources verify "$SOURCE"` to retry a failed verification.

Run `permits review list` for candidates awaiting verification review and sources paused by a planning error. Each entry includes the source ID and the reason. If a connector needs a reviewed start date, confirm the earliest available records with the publisher and record that date in `sources.date_from`. Once you have corrected the cause and are ready for collection to start, run `permits sources resume "$SOURCE"`. A successful retry releases the hold and queues any missing tasks in the same transaction. A failed retry updates the reason and keeps the source paused.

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

For a discovery worker with a restricted database login, grant `SELECT (source_id, event_id, reason)` and `UPDATE (reason)` on `ops_source_events`. The worker records the planning error on the pause event. It also checks for planning holds before drafting a records request because the verified source still provides public access.
