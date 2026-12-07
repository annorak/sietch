"""Validate the checked-in registry and exercise config-only production acceptance."""

from pathlib import Path
from uuid import UUID

import pytest
import yaml
from pydantic import ValidationError

from permits.connectors import accela, bulk_file, socrata
from permits.connectors.registry import (
    COLLECTION_CONNECTORS,
    build_registry,
    disabled_platforms,
)
from permits.core.config import load_settings
from permits.core.platforms import VendorAccessReview, VendorPlatform, load_platforms

REGISTRY = Path(__file__).resolve().parents[1] / "config/platforms.yaml"


def test_checked_in_platform_registry_covers_registered_connectors():
    entries = load_platforms(REGISTRY)
    assert {
        name
        for name, entry in entries.items()
        if not isinstance(entry, VendorAccessReview)
    } == {connector.platform for connector in COLLECTION_CONNECTORS}
    for connector in COLLECTION_CONNECTORS:
        entry = entries[connector.platform]
        if isinstance(entry, VendorPlatform):
            for receipt in entry.receipts:
                assert receipt.connector_version == connector.version, (
                    connector.platform
                )


def fresh_receipt(slot, version):
    return {
        "platform": "accela",
        "mode": "fresh_live",
        "fresh_live_acceptance": True,
        "source_id": f"city-{slot}-building",
        "portal_identity": ["accela.com", f"city-{slot}"],
        "connector_version": version,
        "archived_connector_versions": [version],
        "window": {"from": "2026-01-01", "to": "2026-01-02", "module": "Building"},
        "window_task_id": slot,
        "saved_count": 7,
        "expected_count": 7,
        "fetch_ids": [str(UUID(int=slot))],
        "latest_fetch_at": "2026-01-03T00:00:00+00:00",
        "pending_detail_specs": 0,
    }


@pytest.mark.parametrize(
    "terms_status,receipt_count,current_version,accepted",
    [
        ("reviewed", 3, True, True),
        ("reviewed", 2, True, False),
        ("pending_review", 3, True, False),
        (None, 3, True, False),
        ("reviewed", 3, False, False),
    ],
)
def test_production_acceptance_is_per_platform(
    monkeypatch, tmp_path, terms_status, receipt_count, current_version, accepted
):
    settings = load_settings().model_copy(update={"environment": "prod"})
    monkeypatch.setattr("permits.connectors.registry.load_settings", lambda: settings)
    monkeypatch.chdir(tmp_path)
    path = Path("config/platforms.yaml")
    path.parent.mkdir()
    entries = yaml.safe_load(REGISTRY.read_text())
    entry = entries["accela"] = {"kind": "vendor"}
    if terms_status is not None:
        entry["terms"] = {"status": terms_status, "note": "Synthetic terms review"}
    entry["receipts"] = [
        fresh_receipt(slot, accela.version if current_version or slot != 3 else "prior")
        for slot in range(1, receipt_count + 1)
    ]
    # An unlisted connector must stay out of claims as well as dispatch.
    del entries["energov"]
    entries["future_vendor"] = {"kind": "vendor", "receipts": []}
    path.write_text(yaml.safe_dump(entries))
    disabled = disabled_platforms(settings)
    registry = build_registry()
    assert ("accela" in registry) == accepted
    assert ("accela" not in disabled) == accepted
    assert "energov" in disabled
    assert "energov" not in registry
    assert "future_vendor" in disabled
    assert registry["socrata"] is socrata
    assert registry["bulk_file"] is bulk_file


def test_registry_rejects_malformed_receipts_before_activation(tmp_path):
    path = tmp_path / "platforms.yaml"
    receipt = fresh_receipt(1, accela.version)
    receipt["saved_count"] = 6
    path.write_text(
        yaml.safe_dump({"accela": {"kind": "vendor", "receipts": [receipt]}})
    )
    with pytest.raises(ValidationError, match="Saved count"):
        load_platforms(path)


@pytest.mark.parametrize("extra", [{"receipts": []}, {"connector": "accela"}])
def test_vendor_access_review_rejects_activation_fields(extra):
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        VendorAccessReview.model_validate(
            {
                "kind": "vendor_review",
                "terms": {"status": "reviewed", "note": "Public search requires login"},
                **extra,
            }
        )


@pytest.mark.parametrize("status", ["reviewed", "pending_review"])
@pytest.mark.parametrize("environment", ["local", "staging", "prod"])
def test_vendor_access_review_never_enables_a_matching_connector(
    monkeypatch, tmp_path, status, environment
):
    path = tmp_path / "platforms.yaml"
    entries = yaml.safe_load(REGISTRY.read_text())
    entries["accela"] = {
        "kind": "vendor_review",
        "terms": {"status": status, "note": "Pre-implementation public access review"},
    }
    path.write_text(yaml.safe_dump(entries))
    reviewed = load_platforms(path)
    assert isinstance(reviewed["accela"], VendorAccessReview)
    settings = load_settings().model_copy(update={"environment": environment})
    monkeypatch.setattr("permits.connectors.registry.load_settings", lambda: settings)
    monkeypatch.setattr("permits.connectors.registry.load_platforms", lambda: reviewed)
    assert "accela" in disabled_platforms(settings, [accela, bulk_file])
    assert build_registry([accela, bulk_file]) == {"bulk_file": bulk_file}


@pytest.mark.parametrize("environment", ["local", "staging"])
def test_ordinary_unaccepted_vendor_remains_runnable(monkeypatch, environment):
    settings = load_settings().model_copy(update={"environment": environment})
    entries = {"accela": VendorPlatform(kind="vendor")}
    monkeypatch.setattr("permits.connectors.registry.load_settings", lambda: settings)
    monkeypatch.setattr("permits.connectors.registry.load_platforms", lambda: entries)
    assert disabled_platforms(settings, [accela]) == frozenset()
    assert build_registry([accela]) == {"accela": accela}


@pytest.mark.parametrize("environment", ["local", "staging", "prod"])
def test_missing_registry_allowed_only_outside_production(
    monkeypatch, tmp_path, environment
):
    monkeypatch.chdir(tmp_path)
    settings = load_settings().model_copy(update={"environment": environment})
    monkeypatch.setattr("permits.connectors.registry.load_settings", lambda: settings)
    if environment == "prod":
        with pytest.raises(FileNotFoundError):
            build_registry([accela])
    else:
        assert disabled_platforms(settings, [accela]) == frozenset()
        assert build_registry([accela]) == {"accela": accela}


@pytest.mark.parametrize("environment", ["local", "staging", "prod"])
def test_malformed_existing_registry_fails_in_every_environment(
    monkeypatch, tmp_path, environment
):
    monkeypatch.chdir(tmp_path)
    path = Path("config/platforms.yaml")
    path.parent.mkdir()
    path.write_text("accela: {kind: unknown}\n")
    settings = load_settings().model_copy(update={"environment": environment})
    monkeypatch.setattr("permits.connectors.registry.load_settings", lambda: settings)
    with pytest.raises(ValidationError):
        build_registry([accela])
