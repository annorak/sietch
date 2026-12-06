"""Widen the shared host interval and the monitoring view that exposes it."""

from alembic import op

revision = "0014_host_interval"
down_revision = "0013_robots_cache"


def _set_interval_type(data_type: str) -> None:
    # PostgreSQL cannot change a view's result type in place.
    op.execute(f"""
        DO $$
        DECLARE
            view_oid oid := 'ops_monitor_hosts'::regclass;
            view_sql text := pg_get_viewdef(view_oid);
            owner_name text;
            grants text[];
            command text;
        BEGIN
            SELECT pg_get_userbyid(relowner) INTO owner_name FROM pg_class WHERE oid=view_oid;
            WITH permissions AS (
                SELECT coalesce(relacl, acldefault('r',relowner)) AS acl, '' AS columns
                FROM pg_class WHERE oid=view_oid
                UNION ALL
                SELECT attacl, '(' || quote_ident(attname) || ')' FROM pg_attribute
                WHERE attrelid=view_oid AND attacl IS NOT NULL
            )
            SELECT array_agg('GRANT ' || privilege_type || columns || ' ON ops_monitor_hosts TO ' ||
                CASE WHEN grantee=0 THEN 'PUBLIC' ELSE quote_ident(pg_get_userbyid(grantee)) END ||
                CASE WHEN is_grantable THEN ' WITH GRANT OPTION' ELSE '' END)
            INTO grants FROM permissions CROSS JOIN LATERAL aclexplode(acl);

            DROP VIEW ops_monitor_hosts;
            ALTER TABLE hosts ALTER COLUMN min_interval_ms TYPE {data_type};
            EXECUTE 'CREATE VIEW ops_monitor_hosts AS ' || view_sql;
            EXECUTE 'ALTER VIEW ops_monitor_hosts OWNER TO ' || quote_ident(owner_name);
            -- Current default privileges may differ from those at original creation.
            FOR command IN
                SELECT DISTINCT 'REVOKE ALL ON ops_monitor_hosts FROM ' ||
                    CASE WHEN grantee=0 THEN 'PUBLIC' ELSE quote_ident(pg_get_userbyid(grantee)) END
                FROM pg_class c CROSS JOIN LATERAL aclexplode(coalesce(c.relacl,acldefault('r',c.relowner)))
                WHERE c.oid='ops_monitor_hosts'::regclass
            LOOP EXECUTE command; END LOOP;
            FOREACH command IN ARRAY coalesce(grants, ARRAY[]::text[])
            LOOP EXECUTE command; END LOOP;
        END $$
    """)


def upgrade() -> None:
    _set_interval_type("bigint")


def downgrade() -> None:
    op.execute("""
        LOCK TABLE hosts IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN
            IF EXISTS (SELECT FROM hosts WHERE min_interval_ms NOT BETWEEN -2147483648 AND 2147483647) THEN
                RAISE EXCEPTION 'Review host intervals outside the integer range before downgrade';
            END IF;
        END $$
    """)
    _set_interval_type("integer")
