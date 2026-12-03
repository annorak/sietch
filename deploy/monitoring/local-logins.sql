-- LOCAL COMPOSE ONLY. Never execute this file against staging or production.
DO $$ BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='permits_grafana') THEN
    CREATE ROLE permits_grafana LOGIN PASSWORD 'grafana-local-only'
      NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION;
  END IF;
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='permits_metrics') THEN
    CREATE ROLE permits_metrics LOGIN PASSWORD 'metrics-local-only'
      NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION;
  END IF;
END $$;
GRANT permits_monitor TO permits_grafana;
GRANT permits_metrics_reader TO permits_metrics;
ALTER ROLE permits_grafana SET default_transaction_read_only=on;
ALTER ROLE permits_grafana SET statement_timeout='5s';
ALTER ROLE permits_grafana SET timezone='UTC';
ALTER ROLE permits_metrics SET default_transaction_read_only=on;
ALTER ROLE permits_metrics SET statement_timeout='5s';
ALTER ROLE permits_metrics SET timezone='UTC';
