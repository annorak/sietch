from pathlib import Path
from unittest.mock import Mock

import pytest
import yaml

from permits.core.discovery import evidence_urls
from permits.core.models import Outcome, Task
from permits.core.source_registry import RegistryEntry, load_registry_entries
from permits.discovery.finders.registry import RegistryFinder

ROOT = Path(__file__).resolve().parents[1]


def example():
    return yaml.safe_load(
        (ROOT / "config/sources/states/TEMPLATE.yaml.example").read_bytes()
    )["sources"][0]


def test_registry_reads_only_reviewed_federal_and_state_yaml(tmp_path):
    state = example()
    federal = {
        **state,
        "issuer_id": "agency",
        "cells": [
            {"issuer_id": "agency", "permit_type": "building"},
            *state["cells"],
        ],
    }
    (tmp_path / "states").mkdir()
    (tmp_path / "states/CA.yaml").write_text(yaml.safe_dump({"sources": [state]}))
    (tmp_path / "states/template.yaml.example").write_text("invalid")
    (tmp_path / "federal.yaml").write_text(yaml.safe_dump({"sources": [federal]}))
    entries = load_registry_entries(tmp_path)
    assert [e.issuer_id for e in entries] == ["agency", state["issuer_id"]]
    assert entries[0].candidate().cells == [
        ("agency", "building"),
        (state["issuer_id"], "building"),
    ]
    assert entries[0].candidate().finder == RegistryFinder.platform
    assert [spec.scope for spec in RegistryFinder(entries).plan(Mock())] == [
        "item",
        "item",
    ]


@pytest.mark.parametrize("kind", ["registry_entry", "issuer_search"])
def test_registry_run_preserves_reviewed_service_area_and_configuration(kind):
    entry = RegistryEntry.model_validate(
        {
            **example(),
            "issuer_id": "state-agency",
            "url": "https://state.example/permits?year=2020#reports",
            "cells": [
                {"issuer_id": "town", "permit_type": "building"},
                {"issuer_id": "county", "permit_type": "electrical"},
            ],
        }
    )
    params = (
        entry.model_dump(mode="json")
        if kind == "registry_entry"
        else {"issuer_id": "town"}
    )
    fetch = Mock()
    result = RegistryFinder([entry]).run(
        Mock(spec=Task, kind=kind, params=params), fetch
    )
    assert result.outcome == Outcome.DONE
    assert result.next_tasks == []
    (candidate,) = result.candidates
    assert candidate == entry.candidate()
    assert candidate.issuer_id == "state-agency"
    assert candidate.cells == [("town", "building"), ("county", "electrical")]
    assert candidate.config == entry.config
    assert candidate.confidence == 1.0
    assert candidate.evidence_urls == ["https://state.example/permits"]
    fetch.get.assert_not_called()


@pytest.mark.parametrize(
    "change",
    [
        {"url": "file:///permits.zip"},
        {"url": "https://user:secret@portal.example/"},
        {"cells": []},
        {"cells": [{"issuer_id": "city"}]},
        {"cofig": {}},
        {"config": []},
    ],
)
def test_invalid_source_entry_fails_with_filename(tmp_path, change):
    (tmp_path / "federal.yaml").write_text(
        yaml.safe_dump({"sources": [{**example(), **change}]})
    )
    with pytest.raises(ValueError, match="federal.yaml"):
        load_registry_entries(tmp_path)


def test_checked_in_inventory_uses_existing_taxonomy_seed_ids_and_connector_configs():
    from permits.connectors.registry import LISTING_CONFIGS, parse_listing_config
    from permits.discovery.issuers import parse_research

    entries = load_registry_entries(ROOT / "config/sources")
    assert {
        "us-federal-agency-epa",
        "us-federal-agency-fcc",
        "us-ca-agency-swrcb",
        "us-ca-agency-abc",
        "us-ca-agency-calgem",
    } <= {entry.issuer_id for entry in entries}
    types = {
        permit["code"]
        for family in yaml.safe_load((ROOT / "config/taxonomy.yaml").read_bytes())[
            "families"
        ].values()
        for permit in family["permit_types"]
    }
    researched = {
        issuer.issuer_id for issuer in parse_research(ROOT / "config/agencies")
    }
    for entry in entries:
        assert entry.issuer_id in researched
        assert all(cell.permit_type in types for cell in entry.cells)
        if entry.issuer_id.startswith("us-federal-agency-"):
            assert all(cell.issuer_id in researched for cell in entry.cells)
        if entry.platform == "arcgis":
            assert entry.config["layer_url"] == entry.url
            continue
        if entry.platform in LISTING_CONFIGS:
            assert (
                parse_listing_config(entry.platform, entry.url, entry.config).url
                == entry.url
            )
            continue
        assert entry.platform == "bulk_file"
        assert entry.url == entry.config.get("url", entry.config.get("urls", [None])[0])
        review = entry.config["bulk_review"]
        assert review["publisher"] and review["scope"] and review["evidence_url"]
        (catalog_location,) = evidence_urls(review["evidence_url"])
        assert catalog_location in entry.candidate().evidence_urls
    fcc = next(entry for entry in entries if entry.issuer_id == "us-federal-agency-fcc")
    assert len(fcc.config["urls"]) == 14
    assert len(set(fcc.config["urls"])) == 14
    assert all(
        url.startswith("https://data.fcc.gov/download/pub/uls/complete/l_")
        for url in fcc.config["urls"]
    )
