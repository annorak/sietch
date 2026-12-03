from datetime import date
from pathlib import Path

import pytest
from pydantic import ValidationError
from yaml.constructor import ConstructorError

from permits.requests.laws import (
    RecordsLaw,
    add_business_days,
    filing_dates,
    load_laws,
    lookup_law,
)


def reviewed_law(day_type: str, days: int | None) -> RecordsLaw:
    return RecordsLaw.model_validate(
        {
            "statute_name": "Example Records Act",
            "citation": "Example section 1",
            "review_status": "reviewed",
            "response_days": days,
            "response_day_type": day_type,
            "appeal_path": "Example appeal officer",
            "residency_rule": "Example reviewed residency rule",
            "fee_notes": "Example reviewed fee rule",
            "source_url": "https://example.test/statute",
        }
    )


@pytest.fixture
def unreviewed_law(tmp_path: Path) -> RecordsLaw:
    path = tmp_path / "laws.yaml"
    path.write_text("CA: TODO\n")
    return lookup_law("CA", path)


def test_all_states_have_law_entries() -> None:
    states = {
        "AL",
        "AK",
        "AZ",
        "AR",
        "CA",
        "CO",
        "CT",
        "DE",
        "FL",
        "GA",
        "HI",
        "ID",
        "IL",
        "IN",
        "IA",
        "KS",
        "KY",
        "LA",
        "ME",
        "MD",
        "MA",
        "MI",
        "MN",
        "MS",
        "MO",
        "MT",
        "NE",
        "NV",
        "NH",
        "NJ",
        "NM",
        "NY",
        "NC",
        "ND",
        "OH",
        "OK",
        "OR",
        "PA",
        "RI",
        "SC",
        "SD",
        "TN",
        "TX",
        "UT",
        "VT",
        "VA",
        "WA",
        "WV",
        "WI",
        "WY",
    }
    laws = load_laws()
    assert states <= laws.keys()


def test_federal_baseline_and_case_insensitive_lookup() -> None:
    federal = lookup_law("us")
    assert federal.statute_name == "Freedom of Information Act"
    assert federal.citation == "5 U.S.C. 552"
    assert federal.response_days == 20
    assert federal.response_day_type == "business"
    assert "uscode.house.gov" in federal.source_url


def test_unknown_jurisdiction_is_not_federal() -> None:
    with pytest.raises(ValueError, match="No records law configured"):
        lookup_law("tribe")


@pytest.mark.parametrize(
    ("start", "days", "expected"),
    [
        (date(2026, 12, 4), 1, date(2026, 12, 7)),
        (date(2026, 12, 5), 1, date(2026, 12, 7)),
        (date(2026, 12, 4), 2, date(2026, 12, 8)),
        (date(2026, 12, 5), 0, date(2026, 12, 5)),
        (date(2026, 12, 31), 1, date(2027, 1, 1)),
    ],
)
def test_business_days_are_weekdays_only(
    start: date, days: int, expected: date
) -> None:
    assert add_business_days(start, days) == expected


def test_negative_business_days_rejected() -> None:
    with pytest.raises(ValueError, match="nonnegative"):
        add_business_days(date(2026, 12, 4), -1)


def test_business_day_deadline_and_two_business_day_follow_up() -> None:
    assert filing_dates(date(2026, 12, 4), reviewed_law("business", 5)) == (
        date(2026, 12, 11),
        date(2026, 12, 15),
    )


def test_calendar_deadline_preserves_weekend_due_date() -> None:
    assert filing_dates(date(2026, 12, 4), reviewed_law("calendar", 2)) == (
        date(2026, 12, 6),
        date(2026, 12, 8),
    )


def test_reviewed_no_deadline_gets_ten_business_day_follow_up() -> None:
    assert filing_dates(date(2026, 12, 4), reviewed_law("none", None)) == (
        None,
        date(2026, 12, 18),
    )


def test_todo_deadline_cannot_be_treated_as_no_fixed_deadline(
    unreviewed_law: RecordsLaw,
) -> None:
    assert unreviewed_law.response_day_type == "unknown"
    with pytest.raises(ValueError, match="TODO"):
        filing_dates(date(2026, 12, 4), unreviewed_law)


@pytest.mark.parametrize(
    ("day_type", "days"), [("none", 5), ("business", None), ("unknown", None)]
)
def test_inconsistent_reviewed_deadlines_rejected(
    day_type: str, days: int | None
) -> None:
    with pytest.raises(ValidationError):
        reviewed_law(day_type, days)


def test_duplicate_jurisdiction_rejected(tmp_path: Path) -> None:
    path = tmp_path / "laws.yaml"
    path.write_text("CA: {}\nCA: {}\n")
    with pytest.raises(ConstructorError, match="duplicate configuration key"):
        load_laws(path)


def test_reviewed_law_cannot_retain_todo_legal_fields(
    unreviewed_law: RecordsLaw,
) -> None:
    values = unreviewed_law.model_dump()
    values.update(review_status="reviewed", response_day_type="none")
    with pytest.raises(ValidationError, match="TODO legal fields"):
        RecordsLaw.model_validate(values)


def test_federal_due_date_skips_thanksgiving_and_christmas() -> None:
    # 20 weekdays from Nov 25 is Dec 23; Thanksgiving moves it to Dec 24.
    assert filing_dates(date(2026, 11, 25), lookup_law("US")) == (
        date(2026, 12, 24),
        date(2026, 12, 28),
    )


def test_federal_observed_new_year_can_fall_in_previous_year() -> None:
    law = lookup_law("US").model_copy(update={"response_days": 1})
    assert filing_dates(date(2021, 12, 30), law)[0] == date(2022, 1, 3)


def test_federal_observed_juneteenth_excluded() -> None:
    law = lookup_law("US").model_copy(update={"response_days": 1})
    assert filing_dates(date(2027, 6, 17), law)[0] == date(2027, 6, 21)
