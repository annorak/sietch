-- Run with psql as the database administrator after alembic upgrade head.
-- These cluster roles hold grants only. Create environment-specific login roles
-- separately and store deployment passwords in AWS Secrets Manager.
DO $$ BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='permits_monitor') THEN
    CREATE ROLE permits_monitor NOLOGIN;
  END IF;
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='permits_metrics_reader') THEN
    CREATE ROLE permits_metrics_reader NOLOGIN;
  END IF;
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='permits_reporter') THEN
    CREATE ROLE permits_reporter NOLOGIN;
  END IF;
END $$;

SELECT format('GRANT CONNECT ON DATABASE %I TO permits_monitor, permits_metrics_reader, permits_reporter',
              current_database()) \gexec
GRANT USAGE ON SCHEMA public TO permits_monitor, permits_metrics_reader, permits_reporter;
GRANT SELECT ON ops_monitor_tasks, ops_monitor_task_hours, ops_monitor_sources,
  ops_monitor_source_hours, ops_monitor_source_backlogs, ops_monitor_coverage, ops_monitor_issuers,
  ops_monitor_hosts, ops_monitor_storage, ops_monitor_requests,
  ops_monitor_dead_tasks_hour, ops_monitor_history, ops_monitor_phase_etas,
  ops_monitor_checks, ops_monitor_reconciliation, ops_monitor_source_changes,
  ops_monitor_request_actions, ops_storage_daily
  TO permits_monitor, permits_reporter;
GRANT SELECT, INSERT ON ops_report_snapshots TO permits_reporter;
GRANT SELECT (task_id, source_id, host, lane, status, attempts, max_attempts,
              next_attempt_at, params) ON tasks TO permits_metrics_reader;
GRANT SELECT (source_id, status, platform) ON sources TO permits_metrics_reader;
GRANT SELECT (host, paused_until, manual_hold, next_slot_at) ON hosts
  TO permits_metrics_reader;
GRANT SELECT (status, occurred_at) ON ops_task_events TO permits_metrics_reader;
GRANT SELECT (checked_at, missing_objects, orphan_objects) ON ops_reconciliations
  TO permits_metrics_reader;
