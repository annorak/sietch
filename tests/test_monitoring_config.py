"""Check cross-file monitoring wiring without contacting infrastructure."""

import json
from pathlib import Path

import yaml

ROOT = Path(__file__).parents[1]
MONITORING = ROOT / "deploy" / "monitoring"


def test_dashboards_use_provisioned_readers_and_unique_links():
    provisioning = MONITORING / "grafana" / "provisioning"
    datasources = yaml.safe_load(
        (provisioning / "datasources" / "sources.yml").read_text()
    )["datasources"]
    datasource_uids = {source["uid"] for source in datasources}
    dashboards = [
        json.loads(path.read_text())
        for path in (MONITORING / "grafana" / "dashboards").glob("*.json")
    ]
    assert len(dashboards) == 6
    dashboard_uids = {dashboard["uid"] for dashboard in dashboards}
    assert len(dashboard_uids) == 6
    for dashboard in dashboards:
        for link in dashboard["links"]:
            assert link["url"].removeprefix("/d/") in dashboard_uids
        for panel in dashboard["panels"]:
            for target in panel.get("targets", []):
                assert target["datasource"]["uid"] in datasource_uids
                if "rawSql" in target:
                    sql = target["rawSql"]
                    # The dedicated login has no raw data grants. A dashboard
                    # that reads a raw table would fail despite valid JSON.
                    assert "FROM ops_monitor_" in sql or "FROM ops_storage_daily" in sql
                    for private_table in (
                        "fetch_staging",
                        "records_requests",
                        "ops_task_events",
                        "ops_source_events",
                    ):
                        assert private_table not in sql


def test_alert_routes_exist_for_every_provisioned_severity():
    prometheus = yaml.safe_load((MONITORING / "alerts.yml").read_text())
    grafana = yaml.safe_load(
        (
            MONITORING / "grafana" / "provisioning" / "alerting" / "sql-rules.yml"
        ).read_text()
    )
    am = yaml.safe_load((MONITORING / "alertmanager.yml").read_text())
    contacts = yaml.safe_load(
        (
            MONITORING / "grafana" / "provisioning" / "alerting" / "contact-points.yml"
        ).read_text()
    )
    receiver_names = {receiver["name"] for receiver in am["receivers"]}
    contact_names = {contact["name"] for contact in contacts["contactPoints"]}
    for configuration in (prometheus, grafana):
        for group in configuration["groups"]:
            for rule in group["rules"]:
                if "record" in rule:
                    continue
                severity = rule["labels"]["severity"]
                assert f"local-{severity}" in receiver_names
                assert f"local-{severity}" in contact_names
    for group in grafana["groups"]:
        for rule in group["rules"]:
            assert rule["noDataState"] == "Alerting"
            assert rule["execErrState"] == "Alerting"
            assert rule["condition"] in {query["refId"] for query in rule["data"]}


def test_monitoring_never_starts_workers_or_scrapes_nonexistent_workers():
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
    for service in ("worker-http", "worker-discovery"):
        assert "monitoring" not in compose["services"][service]["profiles"]
    assert json.loads((MONITORING / "worker-targets.json").read_text()) == []
    prometheus = yaml.safe_load((MONITORING / "prometheus.yml").read_text())
    jobs = {job["job_name"]: job for job in prometheus["scrape_configs"]}
    assert jobs["ops-metrics"]["static_configs"] == [{"targets": ["ops-metrics:9090"]}]
    assert "file_sd_configs" in jobs["workers"]
