# Backfill monitoring

This directory provisions the six dashboards and operational alerts in
PROJECT.md section 12. Grafana queries safe Postgres views for operational state.
Prometheus reads the metrics service, optional workers and deployment-provided
Kubernetes and CloudWatch exporters. All dashboard times and due-date summaries
use UTC.

## Local stack

From the repository root, run:

```sh
docker compose --profile monitoring up --build -d
```

The profile migrates the local database, provisions restricted reader logins,
and starts Grafana, Prometheus, Alertmanager, the operational metrics service
and an alert delivery test receiver. It does not start workers or consume the
existing queue. It uses the normal local Postgres and MinIO services.

| Service | Address | Local authentication |
|---|---|---|
| Grafana | http://127.0.0.1:3000 | `admin` / `monitoring-local-only` |
| Prometheus | http://127.0.0.1:9091 | None, loopback only |
| Alertmanager | http://127.0.0.1:9093 | None, loopback only |
| Alert delivery evidence | http://127.0.0.1:9095/alerts | None, loopback only |

Grafana's **Permits** folder contains Backfill overview, Coverage, Sources, Hosts,
Storage and Records requests. Each dashboard links to the others. Provisioned
datasource UIDs make the JSON files importable into a deployment using the same
provisioning contract.

Page notifications arrive at the test receiver's `/page` route and ticket
notifications at `/ticket`. The receiver retains the last 100 payloads in memory
and writes bounded container logs. This proves local routing; it does not contact
on-call staff or create tickets. Production must replace both local contact-point
URLs and Alertmanager receivers with the team's approved paging and ticket
integrations. Production complaint/legal-notice delivery is a contact-mailbox
integration, owned separately from database and worker telemetry.

Workers require a second, explicit opt-in. This command can consume the local
queue and contact source sites at the configured global host rate:

```sh
PROMETHEUS_WORKER_TARGETS=./deploy/monitoring/worker-targets.opt-in.json \
  docker compose --profile monitoring --profile monitoring-workers up -d
```

The default `worker-targets.json` is empty. Set `PROMETHEUS_WORKER_TARGETS` to a
file containing actual reachable local worker endpoints to monitor workers run
another way. Browser workers require the existing browser-worker image and a
corresponding target; this profile does not start them.

## Security and deployment

Run migrations before `provision-readers.sql`. The latter requires an
administrator with `CREATEROLE` and grants access only to named operational views
and necessary metrics columns. Schema migrations do not create cluster roles.

| Group role | Database grants |
|---|---|
| `permits_monitor` | SELECT on the explicit `ops_monitor_*` views and `ops_storage_daily` |
| `permits_metrics_reader` | Necessary eligibility columns on tasks/sources/hosts; status/time on task events; latest reconciliation fields |
| `permits_reporter` | Same safe views as Grafana; SELECT and INSERT on report snapshots |

Create separate environment-specific login roles and grant the corresponding
group role. Set `default_transaction_read_only=on`, `statement_timeout='5s'`,
and `timezone='UTC'` for Grafana and metrics logins. Do not grant Grafana access
to raw fetches, task parameters, source configuration, requester names, notes,
secrets or warehouse objects. Views intentionally expose source identifiers,
host names and request identifiers needed for triage.

`local-logins.sql`, the Compose passwords and the provisioned datasource's
`sslmode: disable` are local-only. Do not apply or copy these credentials to
staging or production. Store production login passwords in AWS Secrets Manager,
provide them to the relevant service, and require PostgreSQL TLS verification
using the RDS CA. Point Grafana at its environment's database and Prometheus
through deployment-specific datasource provisioning. Keep services inside the
private network. Do not expose the local receiver in production.

## Signal contracts

| Alert | Source and threshold |
|---|---|
| Committer lag | Grafana SQL, `ops_monitor_storage.oldest_pending_seconds > 1800` |
| Throughput stopped | No durable successful task completion for 900 seconds, with continuously claimable work over that interval |
| Missing raw objects | Latest successfully published reconciliation has `missing_objects > 0`; page priority 1 |
| Worker crash loop | At least three container restarts within 15 minutes, sustained for one minute |
| Dead task spike | More than 500 durable dead-transition events in the last hour |
| Host paused too long | Continuous pause age over 21600 seconds |
| Postgres pressure | CPU above 80 percent for 15 minutes or storage above 80 percent; both conditions page |
| Complaint/legal notice | Any incoming contact-mailbox message must page the owner; mailbox integration is required separately |

The SQL alerts use Grafana's managed alert evaluator. Query errors and missing
data alert rather than resolving to healthy values. Aggregate queries produce
zero when a measured set is empty. For a host already paused during migration,
pause age counts from the first observation at migration time.

Prometheus uses `permits_last_done_timestamp_seconds` from durable task events,
not worker counters, for stopped progress. `permits_ready_tasks` is 0 or 1, not
the queue size. It applies the worker claim predicate, including source status,
attempt limits, disabled platforms and host pause/budget eligibility. The
15-minute offset check prevents an immediate stall page when monitoring first
starts. Successful completion means `done`; retries and splits do not reset the
successful-progress clock. Prometheus restart retains history in its volume.

Task and source event history begins at migration 0009. Dashboards expose that
start time and never infer earlier transitions from mutable task rows. Hourly
throughput counts durable completion events, not distinct tasks or permit
records. A repeated successful run counts again. Phase ETA comes from the
canonical SQL view, using currently known ready/running tasks and done events
in the 24-hour window ending at the last completed UTC hour. It is Unknown
until the rate history is complete and nonzero. It excludes future discoveries,
new split tasks and dead/blocked resolution.

Source speed ranks observed successful completions per hour for sources with a
backlog. It includes scheduling effects and is not HTTP response latency.
Host request/failure rates use actual exchanges, including retries and redirects.
Transport errors and HTTP status 400 or above count as HTTP failures; later
validation errors are reflected in task outcomes.

Storage counts are physical object creation by unique content key, rather than
repeated fetched bytes. Committer lag includes claimed batches because those
rows remain pending until Iceberg append/recovery and staging deletion finish.
The reconciler CronJob runs Sundays at 04:15 UTC. It compares the latest
completed inventory with the manifest at the inventory cutoff and publishes
the results. Grafana shows Unknown until that first comparison finishes.

Records-request panels distinguish agency response dates in `due_at` from
human action dates in `next_followup_at`. Only `closed` leaves the action queue.
Paid fees include closed requests, while quoted fees do not count as spent.

## Required production exporters

The local configuration has no invented Kubernetes or AWS targets. Add actual
platform exporter scrape targets to production Prometheus before enabling these
rules. Verify their series in Prometheus and verify scrape health daily.

* kube-state-metrics must expose
  `kube_pod_container_status_restarts_total{namespace,pod,container}`. The rule
  selects namespaces `permits-staging` and `permits-prod`, pod names beginning
  `permits-worker-http-`, `permits-worker-browser-` or
  `permits-worker-discovery-`, and container `worker`. These labels match the
  worker Deployments. If the platform relabels them, update the rule accordingly.
* Prometheus CloudWatch exporter must expose
  `aws_rds_cpuutilization_average` and `aws_rds_free_storage_space_average`, with
  label `dbinstance_identifier` equal to `permits-staging` or `permits-prod`.
  Configure AWS/RDS metrics `CPUUtilization` and `FreeStorageSpace`, statistic
  `Average`, dimension `DBInstanceIdentifier`, and one-minute periods in the
  deployment's AWS region. Grant the exporter its normal read-only CloudWatch
  permissions through its own workload role.
* Publish the current per-instance allocation from `DescribeDBInstances` as
  `rds_allocated_storage_bytes{dbinstance_identifier}`. The API returns
  `AllocatedStorage` in GiB. The Prometheus RDS exporter supplies this gauge in
  bytes; copy its `dbidentifier` label to `dbinstance_identifier` with a metric
  relabel rule. Check both byte gauges for the same instance before loading the
  rules. A missing allocation suppresses the storage alerts. The recording rule
  calculates `1 - free_bytes / allocated_bytes` after each capacity increase.
  [Exporter metric reference](https://github.com/qonto/prometheus-rds-exporter#metrics)
* Combined pressure tests the firing CPU alert and the current storage value.
  It pages immediately when storage crosses its threshold after CPU has already
  qualified. Alertmanager inhibits the two lower-severity pressure tickets for
  that database while the page fires.

Missing exporter series do not mean healthy infrastructure. The on-call check
must include Prometheus target health and freshness alongside the dashboards.

## Offline validation

```sh
uv run pytest tests/test_monitoring_config.py
docker run --rm --network none --entrypoint /bin/promtool \
  -v "$PWD/deploy/monitoring:/rules:ro" -w /rules \
  prom/prometheus:v3.2.1 test rules alerts.test.yml
```

The rule fixtures cover startup history, work becoming unclaimable, successful
progress surviving worker replacement, missing-object paging, exact 80 percent
boundaries and storage crossing its limit after sustained CPU pressure. Real
Grafana datasource evaluation, restricted-role denials and receiver delivery
require the local stack and are separate from these offline checks.
