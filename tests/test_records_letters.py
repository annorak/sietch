from datetime import date

import pytest
from jinja2 import UndefinedError

from permits.requests.laws import lookup_law
from permits.requests.letters import render_letter, render_request_letter


def test_state_draft_has_visible_law_and_coordinator_todos(tmp_path) -> None:
    laws = tmp_path / "laws.yaml"
    laws.write_text("CA: TODO\n")
    letter = render_request_letter(
        template_name="state_request",
        law=lookup_law("CA", laws),
        agency_name="Example City",
        permit_types=["building", "electrical"],
        date_from=date(1990, 1, 1),
        date_to=date(2026, 11, 30),
    )
    assert letter.startswith("DRAFT - TODO:")
    assert "TODO: verify CA public records statute" in letter
    assert "Example City" in letter
    assert "building, electrical" in letter
    assert "1990-01-01 to 2026-11-30" in letter
    assert "$100" in letter
    assert "TODO: requester name" in letter
    assert "itemized estimate before starting" in letter
    assert "{{" not in letter


def test_federal_draft_uses_explicit_template_choice() -> None:
    letter = render_request_letter(
        template_name="federal_request",
        law=lookup_law("US"),
        agency_name="Example Federal Agency",
        permit_types=["environmental"],
        date_from=date(1990, 1, 1),
        date_to=date(2026, 11, 30),
        requester_name="Example Requester",
        organization="Example Company",
        email="requester@example.test",
        phone="555-0100",
        mailing_address="1 Example Road",
        fee_category="commercial use",
    )
    assert "5 U.S.C. 552" in letter
    assert "Fee category: commercial use" in letter
    assert "Example Federal Agency" in letter
    assert "Example Requester" in letter
    assert "electronic, machine-readable form" in letter
    assert "{{" not in letter
    assert "TODO" not in letter


def test_missing_known_context_is_an_error() -> None:
    with pytest.raises(UndefinedError):
        render_letter("state_request", {"DATE_FROM": "1990-01-01"})


def test_follow_up_and_optional_template_suffix() -> None:
    letter = render_letter(
        "follow_up.j2",
        {
            "TRACKING_NUMBER": "EX-1",
            "FILED_DATE": "2026-11-01",
            "SHORT_DESCRIPTION": "building permits",
            "REQUESTER_NAME": "Example Requester",
        },
    )
    assert "tracking number EX-1" in letter
    assert "filed on 2026-11-01" in letter
    assert "building permits" in letter


def test_bulk_export_uses_all_supplied_fields() -> None:
    letter = render_letter(
        "bulk_export",
        {
            "NAME": "Example Custodian",
            "DATE_FROM": "1990-01-01",
            "DATE_TO": "2026-11-30",
            "REQUESTER_NAME": "Example Requester",
            "EMAIL": "requester@example.test",
        },
    )
    assert "Hello Example Custodian" in letter
    assert "1990-01-01 to 2026-11-30" in letter
    assert "requester@example.test" in letter


def test_unknown_template_is_rejected() -> None:
    with pytest.raises(ValueError, match="Unknown letter template"):
        render_letter("../private", {})


def test_reversed_draft_date_range_rejected() -> None:
    with pytest.raises(ValueError, match="date_from"):
        render_request_letter(
            template_name="state_request",
            law=lookup_law("CA"),
            agency_name="Example",
            permit_types=["building"],
            date_from=date(2026, 1, 2),
            date_to=date(2026, 1, 1),
        )
