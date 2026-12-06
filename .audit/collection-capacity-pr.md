## Why

Large permit exports could exceed both the single-PUT size limit and the worker's download deadline. This change streams multipart uploads, binds publication to the content hash, and gives file and verification tasks six-hour claims. The production overlay starts 40 HTTP, eight discovery and four browser workers.

## What the operator must apply

Use separate staging and production accounts. Complete staging, including the S3 probe, before promoting the release to production.

1. **Terraform foundation.** Set `foundation_deployer_role_arn` to the exact role applying the foundation and grant it lifecycle read/write access on the data bucket. Review and apply the raw bucket policy and seven-day abort-only lifecycle rule, the worker web egress rules, and the RDS autoscaling ceiling. Defaults add TCP 6080, 6443, 8080 and 8443 to 80 and 443, and allow the initial 100 GiB database volume to grow to 1,024 GiB. Review any existing lifecycle configuration first. The raw delete denial stays in force.
2. **Terraform cluster.** Refresh the environment's foundation outputs, then plan and apply the worker role changes for multipart initiation, part upload, conditional completion and abort.
3. **Images and Kubernetes configuration.** Publish the Dockerfile's `worker` and `browser-worker` targets to the environment's ECR repository. Set both release digests and repository names in the overlay. Apply `permits-config` and `permits-rds-ca`. Deliver `permits-database`, `permits-metrics-database`, `permits-reporting-database` and `permits-reconciliation-database` from Secrets Manager. Set the real cutoff, crawler identity, bucket names and TLS database URLs. This release requires no new Alembic migration.
4. **Monitoring.** Supply the current `rds_allocated_storage_bytes` gauge with the `dbinstance_identifier` label. Check it alongside free bytes and load the updated Prometheus rules from `deploy/monitoring/alerts.yml`.
5. **Workloads.** Render the chosen overlay and run `deploy/k8s/check_connections.py` against the target DB. With the default allowance, production needs more than 234 usable PostgreSQL slots. Its worker, metrics and scheduled pods request 1,669 GiB of ephemeral storage when the four jobs overlap. Verify node fit, review the diff, apply the rendered manifests and wait for the worker Deployments. Run `permits doctor --s3-only` inside an updated worker pod. Require a fresh successful multipart completion, a duplicate 412 and denied unconditional publication and deletion.

The [deployment runbook](../docs/RUNBOOK.md#deploy-the-collection-workers) has the commands and rollback sequence. The [capacity model](../PROJECT.md#18-capacity-cost-and-timeline-estimates) explains host-limited throughput and connection sizing.

## Blast-radius checks

- A loopback HTTP server returned 503 and then 412. Botocore sent the same body, key and `If-None-Match: *` twice, and `RawStore.put` returned the expected content address. Local MinIO accepted a two-part object and rejected its duplicate. A separate run streamed 5 GiB plus one byte through the production uploader into a test receiver. All 81 part checksums matched and the completion was conditional.
- An expired worker could finish or refund a claim before the reaper acquired it. PostgreSQL now rejects that worker after the deadline, including when its transaction started before expiry. All eight combinations of operation and transaction timing passed. The local connection preflight accepted staging and rejected production against a PostgreSQL instance with 97 usable slots.
- Staging is the first end-to-end check of the AWS bucket and worker policies together. The operator must also check the target RDS settings and allocatable node storage before rollout.

## Verification

All 1,688 offline tests passed across four disjoint groups, including the 10,000-task concurrency test and the worker and committer recovery tests. The 21 live tests were excluded. Ruff lint and formatting, strict mypy, and the Prometheus alert tests passed. Terraform formatting and validation passed for the foundation and cluster roots. `kubectl kustomize` rendered four Deployments and four CronJobs in each overlay. Both lifecycle model checks passed. After the full suite, the 11 focused multipart, expired-claim and deployment checks passed again.
