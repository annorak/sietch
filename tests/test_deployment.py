"""Build the deployment artifacts without contacting a Kubernetes cluster."""

import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("environment", ["staging", "prod"])
def test_kustomize_workload_capacity(environment):
    kubectl = shutil.which("kubectl")
    if kubectl is None:
        pytest.skip("kubectl is required to build Kubernetes deployment artifacts")
    overlay = ROOT / "deploy/k8s/overlays" / environment
    values = yaml.safe_load((overlay / "kustomization.yaml").read_text())
    images = {
        entry["name"]: f"{entry['newName']}@{entry['digest']}"
        for entry in values["images"]
    }
    replicas = {entry["name"]: entry["count"] for entry in values["replicas"]}
    assert images["permits"] != images["permits-browser"]
    rendered = subprocess.run(
        [kubectl, "kustomize", str(overlay)],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    resources = list(yaml.safe_load_all(rendered))
    config_maps = [
        resource for resource in resources if resource["kind"] == "ConfigMap"
    ]
    assert len(config_maps) == 1
    registry = config_maps[0]
    registry_name = registry["metadata"]["name"]
    assert re.fullmatch(r"permits-platforms-[a-z0-9]{10}", registry_name)
    assert registry["metadata"]["namespace"] == f"permits-{environment}"
    assert registry["data"] == {
        "platforms.yaml": (ROOT / "config/platforms.yaml").read_text()
    }
    workloads = [resource for resource in resources if resource["kind"] != "ConfigMap"]
    assert len(workloads) == 8
    for workload in workloads:
        assert workload["metadata"]["namespace"] == f"permits-{environment}"
        spec = workload["spec"]
        if workload["kind"] == "CronJob":
            assert spec["concurrencyPolicy"] == "Forbid"
            pod = spec["jobTemplate"]["spec"]["template"]["spec"]
        else:
            pod = spec["template"]["spec"]
            assert {"name": "platforms", "configMap": {"name": registry_name}} in pod[
                "volumes"
            ]
            assert {
                "name": "platforms",
                "mountPath": "/app/config/platforms.yaml",
                "subPath": "platforms.yaml",
                "readOnly": True,
            } in pod["containers"][0]["volumeMounts"]
        assert {"name": "rds-ca", "configMap": {"name": "permits-rds-ca"}} in pod[
            "volumes"
        ]
        for container in pod["containers"]:
            assert {
                "name": "rds-ca",
                "mountPath": "/etc/permits/rds",
                "readOnly": True,
            } in container["volumeMounts"]
            image = container["image"]
            assert re.fullmatch(
                r"\d{12}\.dkr\.ecr\.[a-z0-9-]+\.amazonaws\.com/.+@sha256:[0-9a-f]{64}",
                image,
            )
            browser = workload["metadata"]["name"] == "permits-worker-browser"
            assert image == images["permits-browser" if browser else "permits"]
            for bound in ("requests", "limits"):
                assert {"cpu", "memory", "ephemeral-storage"} <= container["resources"][
                    bound
                ].keys()
        if workload["metadata"]["name"].startswith("permits-worker-"):
            lane = workload["metadata"]["name"].removeprefix("permits-worker-")
            assert spec["replicas"] == replicas[workload["metadata"]["name"]]
            assert spec["strategy"]["type"] == "Recreate"
            assert spec["strategy"].get("rollingUpdate") is None
            assert pod["terminationGracePeriodSeconds"] == 22200
            assert (
                spec["progressDeadlineSeconds"] > pod["terminationGracePeriodSeconds"]
            )
            assert pod["volumes"][0] == {
                "name": "temporary-files",
                "emptyDir": {"sizeLimit": "32Gi" if lane == "http" else "16Gi"},
            }
            container = pod["containers"][0]
            assert {"name": "temporary-files", "mountPath": "/tmp"} in container[
                "volumeMounts"
            ]
            for bound in ("requests", "limits"):
                assert (
                    container["resources"][bound]["ephemeral-storage"]
                    == {"http": "36Gi", "discovery": "18Gi", "browser": "20Gi"}[lane]
                )
