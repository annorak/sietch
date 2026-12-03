"""Record operational events and immutable hourly reports."""

from alembic import op

revision = "0009_operations"
down_revision = "0008_records_request_history"


def upgrade() -> None:
    op.execute("""
        ALTER TABLE hosts ADD COLUMN manual_hold boolean NOT NULL DEFAULT false,
                          ADD COLUMN paused_since timestamptz;
        CREATE TABLE ops_history (
            id integer PRIMARY KEY CHECK (id = 1),
            started_at timestamptz NOT NULL DEFAULT statement_timestamp()
        );
        INSERT INTO ops_history (id) VALUES (1);
        UPDATE hosts SET paused_since=(SELECT started_at FROM ops_history)
        WHERE paused_until > statement_timestamp();
        CREATE FUNCTION public.ops_track_host_pause() RETURNS trigger
        LANGUAGE plpgsql SET search_path = pg_catalog AS $$
        BEGIN
            IF NEW.manual_hold OR NEW.paused_until > statement_timestamp() THEN
                IF TG_OP='UPDATE' AND
                   (OLD.manual_hold OR OLD.paused_until > statement_timestamp()) THEN
                    NEW.paused_since := OLD.paused_since;
                ELSE
                    NEW.paused_since := statement_timestamp();
                END IF;
            ELSE
                NEW.paused_since := NULL;
            END IF;
            RETURN NEW;
        END;
        $$;
        CREATE TRIGGER ops_host_pause BEFORE INSERT OR UPDATE OF manual_hold, paused_until
        ON hosts FOR EACH ROW EXECUTE FUNCTION public.ops_track_host_pause();
        CREATE TABLE ops_task_events (
            event_id bigserial PRIMARY KEY,
            task_id bigint NOT NULL,
            source_id text NOT NULL,
            lane text NOT NULL,
            status task_status NOT NULL,
            occurred_at timestamptz NOT NULL DEFAULT statement_timestamp()
        );
        CREATE INDEX ops_task_events_time ON ops_task_events (occurred_at, status);
        CREATE INDEX ops_task_events_hour ON ops_task_events
            ((date_trunc('hour',occurred_at AT TIME ZONE 'UTC') AT TIME ZONE 'UTC'));
        CREATE TABLE ops_source_events (
            event_id bigserial PRIMARY KEY,
            source_id text NOT NULL,
            issuer_id text,
            platform text NOT NULL,
            status source_status NOT NULL,
            occurred_at timestamptz NOT NULL DEFAULT statement_timestamp()
        );
        CREATE INDEX ops_source_events_time ON ops_source_events (occurred_at, status);
        CREATE INDEX ops_source_events_hour ON ops_source_events
            ((date_trunc('hour',occurred_at AT TIME ZONE 'UTC') AT TIME ZONE 'UTC'));
        CREATE TABLE ops_report_snapshots (
            report_hour timestamptz PRIMARY KEY,
            generated_at timestamptz NOT NULL,
            payload jsonb NOT NULL,
            CHECK (report_hour = date_trunc('hour', report_hour AT TIME ZONE 'UTC')
                                AT TIME ZONE 'UTC')
        );
        CREATE TABLE ops_reconciliations (
            checked_at timestamptz NOT NULL DEFAULT statement_timestamp(),
            inventory_at timestamptz,
            missing_objects bigint NOT NULL CHECK (missing_objects >= 0),
            orphan_objects bigint NOT NULL CHECK (orphan_objects >= 0)
        );
        CREATE INDEX ops_reconciliations_time ON ops_reconciliations (checked_at DESC);

        CREATE FUNCTION public.ops_capture_task_event() RETURNS trigger
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
        BEGIN
            IF NEW.status IN ('done', 'dead', 'blocked', 'split') AND
               (TG_OP = 'INSERT' OR NEW.status IS DISTINCT FROM OLD.status) THEN
                INSERT INTO public.ops_task_events (task_id, source_id, lane, status)
                VALUES (NEW.task_id, NEW.source_id, NEW.lane, NEW.status);
            END IF;
            RETURN NEW;
        END;
        $$;
        REVOKE ALL ON FUNCTION public.ops_capture_task_event() FROM PUBLIC;
        CREATE TRIGGER ops_task_event AFTER INSERT OR UPDATE OF status ON tasks
            FOR EACH ROW EXECUTE FUNCTION public.ops_capture_task_event();

        CREATE FUNCTION public.ops_capture_source_event() RETURNS trigger
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
        BEGIN
            IF TG_OP = 'INSERT' OR NEW.status IS DISTINCT FROM OLD.status THEN
                INSERT INTO public.ops_source_events (source_id, issuer_id, platform, status)
                VALUES (NEW.source_id, NEW.issuer_id, NEW.platform, NEW.status);
            END IF;
            RETURN NEW;
        END;
        $$;
        REVOKE ALL ON FUNCTION public.ops_capture_source_event() FROM PUBLIC;
        CREATE TRIGGER ops_source_event AFTER INSERT OR UPDATE OF status ON sources
            FOR EACH ROW EXECUTE FUNCTION public.ops_capture_source_event();

        CREATE VIEW ops_monitor_tasks AS
        SELECT lane, status::text AS status, count(*) AS tasks
        FROM tasks GROUP BY lane, status;

        CREATE VIEW ops_monitor_task_hours AS
        SELECT date_trunc('hour', occurred_at AT TIME ZONE 'UTC') AT TIME ZONE 'UTC' AS time,
               lane, status::text AS status, count(*) AS tasks
        FROM ops_task_events GROUP BY 1, lane, status;

        CREATE VIEW ops_monitor_sources AS
        SELECT platform, status::text AS status, count(*) AS sources
        FROM sources WHERE issuer_id IS NOT NULL GROUP BY platform, status;

        CREATE VIEW ops_monitor_source_hours AS
        SELECT date_trunc('hour', occurred_at AT TIME ZONE 'UTC') AT TIME ZONE 'UTC' AS time,
               platform, status::text AS status, count(*) AS sources
        FROM ops_source_events WHERE issuer_id IS NOT NULL GROUP BY 1, platform, status;

        CREATE VIEW ops_monitor_source_changes AS
        SELECT source_id,platform,status::text AS status,occurred_at FROM ops_source_events
        WHERE issuer_id IS NOT NULL AND status IN ('broken','blocked','gone');

        CREATE VIEW ops_monitor_source_backlogs AS
        WITH completions AS (
            SELECT source_id,count(*) AS tasks FROM ops_task_events
            WHERE status='done' AND occurred_at >=
                (date_trunc('hour',now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC') - interval '24 hours'
              AND occurred_at < date_trunc('hour',now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC'
            GROUP BY source_id
        )
        SELECT s.source_id, s.platform, s.status::text AS status, s.last_success_at,
               s.date_from,s.date_to,count(t.task_id) AS tasks,
               count(t.task_id) FILTER (WHERE t.status IN ('ready','running')) AS backlog,
               count(t.task_id) FILTER (WHERE t.status IN ('dead','blocked')) AS failed_tasks,
               coalesce(c.tasks,0) AS successful_terminal_events_24h
        FROM sources s LEFT JOIN tasks t USING (source_id)
        LEFT JOIN completions c USING (source_id)
        WHERE s.issuer_id IS NOT NULL GROUP BY s.source_id,c.tasks;

        CREATE VIEW ops_monitor_coverage AS
        SELECT i.level::text AS level,
               CASE WHEN i.level='federal' THEN 'US' ELSE i.state_code::text END AS state,
               c.permit_type, c.status::text AS status, count(*) AS cells,
               coalesce(sum(i.population),0) AS population,
               count(i.population) AS known_population_cells
        FROM cells c JOIN issuers i USING (issuer_id) WHERE c.retired_at IS NULL
        GROUP BY i.level, state, c.permit_type, c.status;

        CREATE VIEW ops_monitor_hosts AS
        SELECT host, manual_hold OR coalesce(paused_until > now(),false) AS paused,
               CASE WHEN NOT (manual_hold OR coalesce(paused_until > now(),false)) THEN 0
                    WHEN paused_since IS NULL THEN NULL
                    ELSE greatest(0,extract(epoch FROM now()-paused_since)) END AS paused_seconds,
               consecutive_failures, min_interval_ms
        FROM hosts;

        CREATE VIEW ops_monitor_storage AS
        SELECT count(*) AS pending_rows, coalesce(sum(bytes),0) AS pending_bytes,
               coalesce(greatest(0,extract(epoch FROM now()-min(fetched_at))),0)
                   AS oldest_pending_seconds,
               coalesce(greatest(0,extract(epoch FROM now()-min(fetched_at)
                   FILTER (WHERE batch_id IS NULL))),0) AS oldest_unbatched_seconds
        FROM fetch_staging;

        CREATE VIEW ops_monitor_requests AS
        SELECT status::text AS status, count(*) AS requests,
               count(*) FILTER (WHERE status <> 'closed' AND
                   next_followup_at=(now() AT TIME ZONE 'UTC')::date) AS due,
               count(*) FILTER (WHERE status <> 'closed' AND
                   next_followup_at<(now() AT TIME ZONE 'UTC')::date) AS overdue,
               count(*) FILTER (WHERE status <> 'closed' AND
                   due_at=(now() AT TIME ZONE 'UTC')::date) AS statutory_due,
               count(*) FILTER (WHERE status <> 'closed' AND
                   due_at<(now() AT TIME ZONE 'UTC')::date) AS statutory_overdue,
               coalesce(sum(fee_paid_usd),0) AS fee_paid_usd
        FROM records_requests GROUP BY status;

        CREATE VIEW ops_monitor_request_actions AS
        SELECT request_id,issuer_id,status::text AS status,due_at,next_followup_at
        FROM records_requests WHERE status <> 'closed';

        CREATE VIEW ops_monitor_dead_tasks_hour AS
        SELECT count(*) AS tasks FROM ops_task_events
        WHERE status='dead' AND occurred_at > now()-interval '1 hour';

        CREATE VIEW ops_monitor_history AS SELECT started_at FROM ops_history;

        CREATE VIEW ops_monitor_checks AS
        WITH latest AS (
            SELECT DISTINCT ON (source_id,check_name) source_id,check_name,passed,
                   waived_by,waiver_reason FROM completeness_checks
            ORDER BY source_id,check_name,checked_at DESC,check_id DESC
        )
        SELECT check_name,count(*) AS checks,
               count(*) FILTER (WHERE NOT passed) AS failed,
               count(*) FILTER (WHERE NOT passed AND waived_by IS NOT NULL
                   AND waiver_reason IS NOT NULL) AS waived
        FROM latest GROUP BY check_name;

        CREATE VIEW ops_monitor_reconciliation AS
        SELECT checked_at,inventory_at,missing_objects,orphan_objects FROM ops_reconciliations
        ORDER BY checked_at DESC LIMIT 1;

        CREATE VIEW ops_monitor_phase_etas AS
        WITH clock AS (
            SELECT date_trunc('hour',now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC' AS hour
        ), phases(phase) AS (VALUES ('discovery'),('download')),
        queues AS (
            SELECT CASE WHEN lane='discovery' THEN 'discovery' ELSE 'download' END AS phase,
                   count(*) AS total,
                   count(*) FILTER (WHERE status IN ('ready','running')) AS backlog
            FROM tasks WHERE lane IN ('discovery','http','browser') GROUP BY 1
        ), completions AS (
            SELECT CASE WHEN lane='discovery' THEN 'discovery' ELSE 'download' END AS phase,
                   count(*) AS tasks FROM ops_task_events CROSS JOIN clock
            WHERE status='done' AND occurred_at >= hour-interval '24 hours'
                AND occurred_at < hour AND lane IN ('discovery','http','browser') GROUP BY 1
        )
        SELECT p.phase,coalesce(q.backlog,0) AS ready_running_tasks,
               coalesce(c.tasks,0) AS successful_terminal_events_24h,
               h.started_at <= clock.hour-interval '24 hours' AS history_complete,
               CASE WHEN q.total IS NULL THEN NULL
                    WHEN q.backlog=0 THEN 0
                    WHEN h.started_at > clock.hour-interval '24 hours' OR
                         coalesce(c.tasks,0)=0 THEN NULL
                    ELSE 86400.0*q.backlog/c.tasks END::double precision AS estimated_seconds
        FROM phases p LEFT JOIN queues q USING (phase)
        LEFT JOIN completions c USING (phase) CROSS JOIN clock CROSS JOIN ops_history h;
    """)


def downgrade() -> None:
    op.execute("""
        DROP VIEW ops_monitor_request_actions,ops_monitor_source_changes,
                  ops_monitor_phase_etas, ops_monitor_reconciliation, ops_monitor_checks,
                  ops_monitor_history, ops_monitor_dead_tasks_hour, ops_monitor_requests,
                  ops_monitor_storage, ops_monitor_hosts, ops_monitor_coverage,
                  ops_monitor_source_backlogs, ops_monitor_source_hours,
                  ops_monitor_sources, ops_monitor_task_hours, ops_monitor_tasks;
        DROP TRIGGER ops_host_pause ON hosts;
        DROP FUNCTION public.ops_track_host_pause();
        DROP TRIGGER ops_task_event ON tasks;
        DROP TRIGGER ops_source_event ON sources;
        DROP FUNCTION public.ops_capture_task_event();
        DROP FUNCTION public.ops_capture_source_event();
        DROP TABLE ops_reconciliations, ops_report_snapshots, ops_source_events,
                   ops_task_events, ops_history;
        ALTER TABLE hosts DROP COLUMN paused_since, DROP COLUMN manual_hold;
    """)
