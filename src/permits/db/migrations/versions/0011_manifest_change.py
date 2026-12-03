"""Invalidate sign-off evidence when a committer finalizes a manifest batch."""

from alembic import op

revision = "0011_manifest_change"
down_revision = "0010_storage_daily"


def upgrade() -> None:
    op.execute("""
        ALTER TABLE ops_history ADD COLUMN last_manifest_change_at timestamptz
            NOT NULL DEFAULT statement_timestamp();
        CREATE FUNCTION public.ops_mark_manifest_change() RETURNS trigger
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
        BEGIN
            UPDATE public.ops_history SET last_manifest_change_at = clock_timestamp()
            WHERE id = 1;
            RETURN NULL;
        END;
        $$;
        REVOKE ALL ON FUNCTION public.ops_mark_manifest_change() FROM PUBLIC;
        CREATE TRIGGER ops_mark_manifest_change AFTER DELETE ON fetch_staging
            FOR EACH STATEMENT EXECUTE FUNCTION public.ops_mark_manifest_change();
    """)


def downgrade() -> None:
    op.execute("""
        DROP TRIGGER ops_mark_manifest_change ON fetch_staging;
        DROP FUNCTION public.ops_mark_manifest_change();
        ALTER TABLE ops_history DROP COLUMN last_manifest_change_at;
    """)
