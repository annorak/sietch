"""Check a rendered worker release against the target database before deployment."""

import argparse
import sys

import psycopg
import yaml


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--other-sessions",
        type=int,
        default=20,
        help="Peak sessions for monitoring, operators and clients outside this release",
    )
    args = parser.parse_args()
    if args.other_sessions < 0:
        parser.error("--other-sessions must be nonnegative")
    workers = {
        obj["metadata"]["name"]: obj["spec"]["replicas"]
        for obj in yaml.safe_load_all(sys.stdin)
        if obj
        and obj["kind"] == "Deployment"
        and obj["metadata"]["name"].startswith("permits-worker-")
    }
    if set(workers) != {
        f"permits-worker-{lane}" for lane in ("http", "browser", "discovery")
    }:
        parser.error("expected the three worker Deployments on stdin")
    # libpq takes the target and credentials from PGSERVICE or PG* variables.
    with psycopg.connect(connect_timeout=10) as db:
        limit, reserved = next(
            db.execute("""
            SELECT current_setting('max_connections')::int,
                   sum(setting::int) FROM pg_settings
            WHERE name IN ('superuser_reserved_connections', 'reserved_connections',
                           'rds.rds_reserved_connections')
        """)
        )
    replicas = sum(workers.values())
    # Four single-job CronJobs and up to two metrics pods during a rolling update.
    required = 4 * replicas + 6 + args.other_sessions
    available = limit - reserved
    print(
        f"{replicas} workers require {4 * replicas} sessions at peak. "
        f"Including jobs, metrics and other clients: {required} of {available} "
        f"usable connections ({limit} max, {reserved} reserved)."
    )
    if required >= available:
        raise SystemExit(
            "Insufficient connection headroom. Reduce replicas or resize RDS."
        )


if __name__ == "__main__":
    main()
