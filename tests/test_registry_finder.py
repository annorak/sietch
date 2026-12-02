from pathlib import Path

import pytest
import yaml

from permits.core.source_registry import load_registry_entries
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
