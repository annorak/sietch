"""Persist task scope, access retries, item failures and pending loss episodes."""

from alembic import op

revision = "0012_task_scope"
down_revision = "0011_manifest_change"


def upgrade() -> None:
    op.execute("""
        ALTER TABLE sources
            ADD COLUMN item_failure_kind text CHECK (item_failure_kind IN ('gone','blocked','broken','exhausted')),
            ADD COLUMN item_failure_count integer NOT NULL DEFAULT 0 CHECK (item_failure_count BETWEEN 0 AND 10),
            ADD CHECK ((item_failure_count = 0) = (item_failure_kind IS NULL));
        ALTER TABLE tasks
            ADD COLUMN scope text CHECK (scope IN ('source','item')),
            ADD COLUMN plain_403_count integer NOT NULL DEFAULT 0 CHECK (plain_403_count BETWEEN 0 AND 3),
            ADD COLUMN stopped_by_task_id bigint REFERENCES tasks;
        ALTER TABLE ops_source_events ADD COLUMN reason text;
        ALTER TABLE candidates
            ADD COLUMN pending_verification jsonb,
            ADD COLUMN pending_parent_task_id bigint REFERENCES tasks,
            ADD CHECK ((pending_verification IS NULL) = (pending_parent_task_id IS NULL));
        CREATE INDEX candidates_pending_verification ON candidates(candidate_id)
            WHERE pending_verification IS NOT NULL;
        CREATE TABLE pending_rediscovery (
            episode_id uuid PRIMARY KEY,
            issuer_id text NOT NULL REFERENCES issuers,
            trigger_task_id bigint NOT NULL REFERENCES tasks
        );

        UPDATE tasks t SET scope = CASE
            WHEN s.platform IN ('pdf_listing','directory_index') AND t.kind='file' THEN 'item'
            WHEN s.platform IN ('pdf_listing','html_table') AND t.kind='page'
                 AND (t.params->'visited' <> '[]'::jsonb OR t.parent_task_id IS NOT NULL) THEN 'item'
            WHEN s.platform='directory_index' AND t.kind='directory'
                 AND t.parent_task_id IS NOT NULL THEN 'item'
            WHEN s.platform='bulk_file' AND t.kind='file' AND
                 (jsonb_array_length(CASE WHEN jsonb_typeof(s.config->'urls')='array'
                       THEN s.config->'urls' END) > 1 OR EXISTS
                    (SELECT 1 FROM tasks p WHERE p.task_id=t.parent_task_id
                         AND p.source_id=t.source_id AND p.kind='files')) THEN 'item'
            WHEN s.platform='ckan' AND t.kind='resource' THEN 'item'
            WHEN s.platform IN ('accela','energov','opengov') AND t.kind IN ('window','detail') THEN 'item'
            WHEN s.platform IN ('socrata','arcgis','mock')
                 AND (t.params ? 'oid_min' OR (t.kind='window' AND t.parent_task_id IS NOT NULL)) THEN 'item'
            WHEN s.platform='discovery-verify' OR
                 (s.issuer_id IS NULL AND
                  (t.kind IN ('catalog_search','registry_entry','issuer_search')
                   OR t.kind = s.config #>> '{issuer_task,kind}')) THEN 'item'
            WHEN t.parent_task_id IS NULL OR t.kind IN ('package','files','snapshot','probe') THEN 'source'
            ELSE NULL END
        FROM sources s WHERE s.source_id=t.source_id;
        DO $$
        DECLARE ambiguous bigint[];
        BEGIN
            SELECT array_agg(task_id) INTO ambiguous FROM
                (SELECT task_id FROM tasks WHERE scope IS NULL ORDER BY task_id LIMIT 25) sample;
            IF ambiguous IS NOT NULL THEN
                RAISE EXCEPTION USING MESSAGE='Review legacy task scopes before upgrading. Task IDs: ' || ambiguous::text;
            END IF;
        END $$;
        ALTER TABLE tasks ALTER COLUMN scope SET DEFAULT 'source', ALTER COLUMN scope SET NOT NULL;
        WITH stopped AS (
            SELECT s.source_id, CASE WHEN count(t.task_id)=1 THEN min(t.task_id) END AS trigger_id
            FROM sources s LEFT JOIN tasks t ON t.source_id=s.source_id
                AND t.outcome=s.status::text AND t.status IN ('dead','blocked')
            WHERE s.status IN ('broken','blocked','gone') GROUP BY s.source_id
        )
        UPDATE tasks t SET status='dead', last_error='source_stopped',
            stopped_by_task_id=s.trigger_id, outcome=NULL, finished_at=now(),
            worker_id=NULL, lease_until=NULL, claim_deadline=NULL
        FROM stopped s WHERE t.source_id=s.source_id AND t.status IN ('ready','running');
    """)


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT FROM pending_rediscovery) THEN
                RAISE EXCEPTION 'Dispatch pending rediscovery episodes before downgrade';
            END IF;
            IF EXISTS (SELECT FROM candidates WHERE pending_verification IS NOT NULL) THEN
                RAISE EXCEPTION 'Dispatch pending verifications before downgrade';
            END IF;
        END $$;
        DROP TABLE pending_rediscovery;
        ALTER TABLE candidates DROP COLUMN pending_verification, DROP COLUMN pending_parent_task_id;
        ALTER TABLE ops_source_events DROP COLUMN reason;
        ALTER TABLE tasks DROP COLUMN scope, DROP COLUMN plain_403_count, DROP COLUMN stopped_by_task_id;
        ALTER TABLE sources DROP COLUMN item_failure_kind, DROP COLUMN item_failure_count;
    """)
