"""Track cell membership, finder work, claims and candidate observations."""

from alembic import op

revision = "0019_discovery_episodes"
down_revision = "0018_f5"


def upgrade() -> None:
    op.execute("""
        CREATE TABLE discovery_episode_cells (
            episode_id uuid NOT NULL, issuer_id text NOT NULL, permit_type text NOT NULL,
            stage int NOT NULL CHECK (stage BETWEEN 1 AND 6),
            disposition text NOT NULL CHECK (disposition IN ('running','review','verified','closed')),
            backfill_as_of date NOT NULL, trigger_task_id bigint REFERENCES tasks,
            request_id bigint UNIQUE REFERENCES records_requests,
            PRIMARY KEY (episode_id,issuer_id,permit_type),
            FOREIGN KEY (issuer_id,permit_type) REFERENCES cells,
            CHECK (disposition <> 'review' OR stage=6)
        );
        CREATE UNIQUE INDEX discovery_current_cell ON discovery_episode_cells(issuer_id,permit_type)
            WHERE disposition IN ('review','running');
        CREATE TABLE discovery_work (
            episode_id uuid NOT NULL, issuer_id text NOT NULL, permit_type text NOT NULL,
            stage int NOT NULL, finder text NOT NULL, task_id bigint REFERENCES tasks,
            reason text, created_at timestamptz NOT NULL DEFAULT now(),
            UNIQUE NULLS NOT DISTINCT (episode_id,issuer_id,permit_type,finder,task_id),
            FOREIGN KEY (episode_id,issuer_id,permit_type) REFERENCES discovery_episode_cells,
            CHECK (task_id IS NOT NULL OR reason IS NOT NULL)
        );
        CREATE INDEX discovery_work_task ON discovery_work(task_id);
        CREATE TABLE discovery_claims (
            task_id bigint NOT NULL REFERENCES tasks, claim_deadline timestamptz NOT NULL,
            ran_at timestamptz NOT NULL DEFAULT clock_timestamp(), outcome text NOT NULL DEFAULT 'running',
            reason text, PRIMARY KEY (task_id,claim_deadline)
        );
        ALTER TABLE candidates ADD COLUMN review_evidence jsonb NOT NULL DEFAULT '{}';
        CREATE TABLE discovery_observations (
            episode_id uuid NOT NULL, issuer_id text NOT NULL, permit_type text NOT NULL,
            candidate_id bigint NOT NULL REFERENCES candidates, task_id bigint REFERENCES tasks,
            evidence jsonb NOT NULL DEFAULT '{}', pending_verification jsonb,
            UNIQUE NULLS NOT DISTINCT (episode_id,issuer_id,permit_type,candidate_id,task_id),
            FOREIGN KEY (episode_id,issuer_id,permit_type) REFERENCES discovery_episode_cells
        );
        CREATE INDEX discovery_observations_pending ON discovery_observations(task_id,candidate_id)
            WHERE pending_verification IS NOT NULL;
        CREATE INDEX discovery_pending_probe_cells ON tasks USING gin ((params->'cells'))
            WHERE source_id='discovery-verify' AND status IN ('ready','running','dead','blocked');
        CREATE INDEX discovery_observations_cell ON discovery_observations(issuer_id,permit_type,candidate_id);
        CREATE INDEX candidates_review_cells ON candidates USING gin ((review_evidence->'cells'))
            WHERE status IN ('new','needs_review');
        CREATE INDEX candidates_pending_cells ON candidates USING gin ((pending_verification #> '{params,cells}'))
    """)


def downgrade() -> None:
    op.execute("""
        DROP TABLE discovery_observations, discovery_claims, discovery_work, discovery_episode_cells;
        DROP INDEX discovery_pending_probe_cells, candidates_review_cells, candidates_pending_cells;
        ALTER TABLE candidates DROP COLUMN review_evidence
    """)
